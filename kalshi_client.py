"""Kalshi REST client: request signing, order and portfolio calls, clock-skew detection.

Credentials come only from KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY (PEM text) and are never logged.
Reads are retried. Writes are NEVER retried: a timeout or 5xx on a write means the outcome is unknown,
and the caller must read the order back (by client_order_id) instead of resending.
"""
import base64
import email.utils
import json
import logging
import os
import re
import time
from datetime import timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

import requests
from settings_env import Environment
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

SERIES = "KXBTC15M"
HOSTS = {
    "prod": {"read": "https://external-api-read.kalshi.com/trade-api/v2",
             "write": "https://external-api.kalshi.com/trade-api/v2"},
    "demo": {"read": "https://external-api-read.demo.kalshi.co/trade-api/v2",
             "write": "https://external-api.demo.kalshi.co/trade-api/v2"},
}
USER_AGENT = "btc15-bot/1.0"
CLIENT_ORDER_ID_RE = re.compile(r"[A-Za-z0-9_:+=/-]{1,64}")
CLOCK_RECHECK_S = 300
LOG = logging.getLogger("btc15.kalshi")


class KalshiError(Exception):
    """Base class for every error raised by this module."""


class KalshiConfigError(KalshiError):
    """Missing or malformed credentials or settings."""


class ClockSkewError(KalshiError):
    """The local clock is too far from Kalshi's for signed requests to be accepted."""

    def __init__(self, skew_s=None, message=None):
        self.skew_s = skew_s
        super().__init__(message or skew_message(skew_s))


class KalshiAPIError(KalshiError):
    """Kalshi answered with an HTTP error status."""

    def __init__(self, status, code=None, message=None, details=None, method="", path=""):
        self.status, self.code, self.message, self.details = status, code, message, details
        self.method, self.path = method, path
        tail = " (%s)" % details if details else ""
        super().__init__("%s %s -> HTTP %s %s: %s%s" % (method, path, status, code or "?", message or "", tail))


class KalshiNetworkError(KalshiError):
    """A read could not be completed: timeout, connection error or unusable body."""


class KalshiOutcomeUnknown(KalshiError):
    """A write may or may not have reached Kalshi. Never resend; read the order back instead."""


def skew_message(skew_s):
    if skew_s is None:
        return "clock skew is too large for Kalshi to accept signed requests"
    side = "behind" if skew_s < 0 else "ahead of"
    return ("this machine's clock is about %.0f s %s Kalshi's, and Kalshi rejects signed requests more than 30 s "
            "off. Sync the clock (Windows, as Administrator: w32tm /resync) or run from Railway, whose clock is fine."
            % (abs(skew_s), side))


# ---- numbers -------------------------------------------------------------------------------------------

def dec(value):
    """Decimal from an API string or number; None and '' are 0."""
    if value is None or value == "":
        return Decimal(0)
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise ValueError("not a number: %r" % (value,)) from None


def to_cents(value):
    """Dollar string -> whole cents. Raises ValueError for a sub-cent amount."""
    cents = dec(value) * 100
    if cents != cents.to_integral_value():
        raise ValueError("not a whole number of cents: %r" % (value,))
    return int(cents)


def to_hundredths(value):
    """Fixed-point contract count ('1.00') -> integer hundredths of a contract (100)."""
    hundredths = dec(value) * 100
    if hundredths != hundredths.to_integral_value():
        raise ValueError("count finer than 0.01 contracts: %r" % (value,))
    return int(hundredths)


def dollars(cents):
    """Whole cents 1..99 -> Kalshi dollar string with four decimals: 1 -> '0.0100'."""
    return "%d.%02d00" % divmod(_check_cents(cents), 100)


def _check_cents(cents):
    if isinstance(cents, bool) or not isinstance(cents, int) or not 1 <= cents <= 99:
        raise ValueError("price must be a whole number of cents from 1 to 99, got %r" % (cents,))
    return cents


def check_subaccount(value):
    """None (leave the field out) or a subaccount number, 0 (the primary account) to 63. Raises ValueError."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 63:
        raise ValueError("subaccount must be a whole number from 0 to 63 (or unset), got %r" % (value,))
    return value


# ---- order mapping -------------------------------------------------------------------------------------

def order_leg(outcome, price_cents):
    """(side, yes_price_cents) for buying `outcome` ('yes' or 'no') at price_cents of that contract.

    The v2 order API always quotes the YES price: bid = buy YES at p; ask = sell YES at p, which is the
    same trade as buying NO at 100 - p.
    """
    _check_cents(price_cents)
    if outcome == "yes":
        return "bid", price_cents
    if outcome == "no":
        return "ask", 100 - price_cents
    raise ValueError("outcome must be 'yes' or 'no', got %r" % (outcome,))


def order_body(ticker, outcome, price_cents, count, client_order_id, *, exchange_index=2,
               expiration_ts=None, post_only=True, subaccount=None):
    """JSON body for POST /portfolio/events/orders: a resting good-till-canceled limit order that is
    rejected rather than crossing the book (post_only). subaccount None leaves the field out, which Kalshi
    reads as the primary account (or the one a restricted key is locked to)."""
    side, yes_cents = order_leg(outcome, price_cents)
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("count must be a whole number of contracts >= 1, got %r" % (count,))
    if not ticker or not isinstance(ticker, str):
        raise ValueError("ticker is required")
    if not isinstance(client_order_id, str) or not CLIENT_ORDER_ID_RE.fullmatch(client_order_id):
        raise ValueError("client_order_id must be 1-64 characters from letters, digits and _ - : + = /")
    body = {
        "ticker": ticker,
        "client_order_id": client_order_id,
        "side": side,
        "count": "%d.00" % count,
        "price": dollars(yes_cents),
        "time_in_force": "good_till_canceled",
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": bool(post_only),
        "exchange_index": exchange_index,
    }
    if expiration_ts is not None:
        body["expiration_time"] = int(expiration_ts)
    if check_subaccount(subaccount) is not None:
        body["subaccount"] = subaccount
    return body


def order_problem(order, ticker, outcome, price_cents, count):
    """None when an order read back from Kalshi is exactly the one intended, else the first difference.

    outcome_side and book_side carry the same bit (bid = YES, ask = NO) and the prices are the YES price
    and its complement, so a NO order for 1 cent reads back as ask, yes 0.99, no 0.01.
    """
    side, yes_cents = order_leg(outcome, price_cents)
    if not isinstance(order, dict):
        return "no order data"

    def field(name):
        value = order.get(name)
        if value in (None, ""):
            raise ValueError("%s is missing" % name)
        return value

    try:
        if order.get("ticker") != ticker:
            return "ticker is %r, expected %r" % (order.get("ticker"), ticker)
        if field("outcome_side") != outcome:
            return "outcome_side is %r, expected %r" % (order["outcome_side"], outcome)
        if field("book_side") != side:
            return "book_side is %r, expected %r" % (order["book_side"], side)
        if to_cents(field("yes_price_dollars")) != yes_cents:
            return "yes price is %s, expected %s" % (order["yes_price_dollars"], dollars(yes_cents))
        if to_cents(field("no_price_dollars")) != 100 - yes_cents:
            return "no price is %s, expected %s" % (order["no_price_dollars"], dollars(100 - yes_cents))
        if to_hundredths(field("initial_count_fp")) != count * 100:
            return "size is %s, expected %d" % (order["initial_count_fp"], count)
    except ValueError as exc:
        return "unreadable order: %s" % exc
    return None


def best_quotes(orderbook):
    """(best YES bid, best YES ask) in whole cents from an orderbook_fp dict; None for an empty side.

    Bids are floored and asks ceiled, so a quote is never more generous than the book. The YES ask is
    one minus the best NO bid. Levels are [price, size] strings; the best level is found by value rather
    than by position.
    """
    book = orderbook.get("orderbook_fp", orderbook) if isinstance(orderbook, dict) else {}

    def prices(side):
        out = []
        for level in book.get(side) or []:
            if len(level) >= 2 and dec(level[1]) > 0:
                out.append(dec(level[0]))
        return out

    yes, no = prices("yes_dollars"), prices("no_dollars")
    bid = int((max(yes) * 100).to_integral_value(ROUND_FLOOR)) if yes else None
    ask = int(((1 - max(no)) * 100).to_integral_value(ROUND_CEILING)) if no else None
    return bid, ask


# ---- keys and signing ----------------------------------------------------------------------------------

_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", re.S)


def _normalize_pem(text):
    """Tolerate quotes, escaped newline sequences, CRLF and whitespace-flattened bodies."""
    t = (text or "").strip().strip("'\"").strip()
    for old in ("\\r\\n", "\\n", "\\r"):
        t = t.replace(old, "\n")
    block = _PEM_BLOCK.search(t)
    if not block:
        raise KalshiConfigError("KALSHI_PRIVATE_KEY has no '-----BEGIN ... KEY-----' block; "
                                "set it to the PEM text itself, not a file path")
    label, body = block.group(1), block.group(2)
    if "ENCRYPTED" in label or "ENCRYPTED" in body.upper():
        raise KalshiConfigError("KALSHI_PRIVATE_KEY is passphrase-protected; use an unencrypted key")
    b64 = re.sub(r"\s+", "", body)
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN %s-----\n%s\n-----END %s-----\n" % (label, "\n".join(lines), label)


def load_private_key(pem):
    """Ed25519 or RSA private key from PEM text. Error messages never contain key material."""
    normalized = _normalize_pem(pem)
    key, problem = None, None
    try:
        key = serialization.load_pem_private_key(normalized.encode("ascii"), password=None)
    except TypeError:
        problem = "KALSHI_PRIVATE_KEY is passphrase-protected; use an unencrypted key"
    except Exception:
        problem = "KALSHI_PRIVATE_KEY could not be parsed as a PEM private key"
    if problem:
        raise KalshiConfigError(problem)
    if not isinstance(key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
        raise KalshiConfigError("unsupported private key type %s; Kalshi accepts Ed25519 and RSA" % type(key).__name__)
    return key


def key_type(key):
    return "ed25519" if isinstance(key, ed25519.Ed25519PrivateKey) else "rsa"


def sign(key, message):
    """Base64 signature of the message: Ed25519, or RSA-PSS with SHA-256 and digest-length salt."""
    data = message.encode("utf-8")
    if isinstance(key, ed25519.Ed25519PrivateKey):
        signature = key.sign(data)
    else:
        pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
        signature = key.sign(data, pss, hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def auth_headers(key_id, key, method, signed_path, now_ms):
    """Signed headers. The signed text is timestamp + METHOD + full path from /trade-api/v2, no query."""
    ts = str(int(now_ms))
    return {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": sign(key, ts + method.upper() + signed_path)}


def mask_key_id(key_id):
    s = str(key_id or "")
    n = min(4, len(s) // 4)
    return s[:n] + "..." + s[-n:] if n else "***"


# ---- HTTP plumbing -------------------------------------------------------------------------------------

def _clip(value, n=300):
    return None if value is None else str(value)[:n]


def _api_error(resp, method, endpoint):
    code = message = details = None
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        err = payload["error"] if isinstance(payload.get("error"), dict) else payload
        code, message, details = err.get("code"), err.get("message"), err.get("details")
    if message is None:
        message = getattr(resp, "reason", None) or "no error message"
    return KalshiAPIError(resp.status_code, _clip(code), _clip(message), _clip(details), method, endpoint)


def _server_time(headers):
    """Kalshi's clock (unix seconds) from the Date header, plus Age when a cache served the response."""
    raw = headers.get("Date")
    if not raw:
        return None
    try:
        moment = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = moment.timestamp()
    try:
        seconds += float(headers.get("Age") or 0)
    except ValueError:
        pass
    return seconds


class KalshiClient:
    """subaccount: None sends no subaccount field anywhere (what a key restricted to one subaccount needs, and
    the primary account otherwise for orders, cancels and positions). A number sends it on balance, order list,
    fills and positions reads, on new orders and on cancels, so money, orders and fills are all in that one
    subaccount. Reading a single order by id takes no subaccount."""

    def __init__(self, key_id, private_key, env="prod", *, exchange_index=2, subaccount=None, session=None,
                 clock=time.time, sleep=time.sleep, timeout=(5, 15), max_skew_s=10.0, read_retries=2,
                 balance_gap_s=1.1, balance_ttl_s=5.0):
        if env not in HOSTS:
            raise KalshiConfigError("KALSHI_ENV must be 'prod' or 'demo', got %r" % (env,))
        self.env = env
        self.exchange_index = exchange_index
        try:
            self.subaccount = check_subaccount(subaccount)
        except ValueError as exc:
            raise KalshiConfigError(str(exc)) from None
        if key_id is None and private_key is None:
            self._key_id, self._key = "", None   # public-only: clock, markets and order books need no key
        else:
            if not key_id or not str(key_id).strip():
                raise KalshiConfigError("KALSHI_API_KEY_ID is empty")
            self._key_id = str(key_id).strip()
            keys = (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)
            self._key = private_key if isinstance(private_key, keys) else load_private_key(private_key)
        self._session = session or requests.Session()
        self._clock, self._sleep, self._timeout = clock, sleep, timeout
        self._max_skew, self._read_retries = max_skew_s, read_retries
        self._skew, self._clock_ok_until = None, 0.0
        self._balance_gap, self._balance_ttl = balance_gap_s, balance_ttl_s
        self._balance_cache, self._balance_last = {}, None

    @classmethod
    def from_env(cls, env=None, *, require_key=True, **kw):
        """Client from KALSHI_API_KEY_ID, KALSHI_PRIVATE_KEY and KALSHI_ENV. With require_key=False, a
        process with neither key variable set gets a public-only client (it can read the clock and market data)."""
        key_id = os.getenv("KALSHI_API_KEY_ID", "").strip()
        pem = os.getenv("KALSHI_PRIVATE_KEY", "")
        env = env or Environment().get("KALSHI_ENV", "prod").strip().lower() or "prod"
        missing = [n for n, v in (("KALSHI_API_KEY_ID", key_id), ("KALSHI_PRIVATE_KEY", pem.strip())) if not v]
        if len(missing) == 2 and not require_key:
            return cls(None, None, env=env, **kw)
        if missing:
            raise KalshiConfigError("missing environment variable(s): " + ", ".join(missing))
        return cls(key_id, pem, env=env, **kw)

    def __repr__(self):
        return "KalshiClient(env=%r, key_type=%r, exchange_index=%r, subaccount=%r)" % (
            self.env, self.key_type, self.exchange_index, self.subaccount)

    @property
    def has_key(self):
        return self._key is not None

    @property
    def key_id_masked(self):
        return mask_key_id(self._key_id) if self._key_id else "(not set)"

    @property
    def key_type(self):
        return key_type(self._key) if self._key is not None else None

    @property
    def skew_s(self):
        """Last measured local-minus-server clock offset in seconds, or None."""
        return self._skew

    def url_for(self, method, endpoint):
        return HOSTS[self.env]["write" if method != "GET" else "read"] + endpoint

    # ---- clock

    def measure_clock(self):
        """Local-minus-server clock offset in seconds from the Date header (negative = local clock is behind)."""
        sent = self._clock()
        resp = self._send("GET", "/exchange/status", auth=False)
        server = _server_time(resp.headers)
        if server is None:
            raise KalshiNetworkError("Kalshi's response had no usable Date header, so clock skew cannot be measured")
        self._note_skew(sent, server)
        return self._skew

    def check_clock(self):
        """Measure the skew and raise ClockSkewError when it is too large to sign requests safely."""
        skew = self.measure_clock()
        if abs(skew) > self._max_skew:
            raise ClockSkewError(skew)
        return skew

    def _note_skew(self, sent, server):
        received = self._clock()
        self._skew = (sent + received) / 2 - server
        self._clock_ok_until = received + CLOCK_RECHECK_S if abs(self._skew) <= self._max_skew else 0.0

    # ---- transport

    def _send(self, method, endpoint, *, params=None, body=None, auth=True, before_send=None):
        if auth and self._key is None:
            raise KalshiConfigError("KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY are not set, so %s %s cannot be signed"
                                    % (method, endpoint))
        write = method != "GET"
        base = HOSTS[self.env]["write" if write else "read"]
        url, signed_path = base + endpoint, urlsplit(base).path + endpoint
        params = {k: v for k, v in (params or {}).items() if v is not None} or None
        payload = None if body is None else json.dumps(body, separators=(",", ":"))
        if auth and self._clock() >= self._clock_ok_until:
            self.check_clock()
        attempts = 1 if write else 1 + self._read_retries
        last = None
        for attempt in range(attempts):
            headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            sent = self._clock()
            if auth:
                headers.update(auth_headers(self._key_id, self._key, method, signed_path, sent * 1000))
            if before_send is not None:
                before_send()
            try:
                resp = self._session.request(method, url, params=params, data=payload, headers=headers,
                                             timeout=self._timeout, allow_redirects=False)
            except requests.RequestException as exc:
                if write:
                    raise KalshiOutcomeUnknown("%s %s: no response (%s); the request may have been processed"
                                               % (method, endpoint, type(exc).__name__)) from None
                last = KalshiNetworkError("%s %s: %s" % (method, endpoint, type(exc).__name__))
                self._pause(attempt, attempts)
                continue
            LOG.debug("kalshi | %s %s | status %s", method, endpoint, resp.status_code)
            if auth:
                server = _server_time(resp.headers)
                if server is not None:
                    self._note_skew(sent, server)
            status = resp.status_code
            if status < 300:
                return resp
            if status < 400:
                # following a redirect would replay the signed request and its credentials somewhere else
                message = "%s %s: unexpected redirect (HTTP %s); not followed" % (method, endpoint, status)
                if write:
                    raise KalshiOutcomeUnknown(message)
                raise KalshiNetworkError(message)
            error = _api_error(resp, method, endpoint)
            if status == 401 and error.code == "header_timestamp_expired":
                self._clock_ok_until = 0.0
                raise ClockSkewError(self._skew, "Kalshi rejected the request timestamp (header_timestamp_expired). "
                                     + skew_message(self._skew))
            if write:
                if status == 408 or status >= 500:
                    raise KalshiOutcomeUnknown(str(error))
                raise error
            if status == 429 or status >= 500:
                last = error
                self._pause(attempt, attempts, resp if status == 429 else None)
                continue
            raise error
        raise last

    def _pause(self, attempt, attempts, resp=None):
        if attempt + 1 >= attempts:
            return
        delay = 0.5 * (2 ** attempt)
        if resp is not None:
            try:
                delay = min(max(float(resp.headers.get("Retry-After")), 0.0), 10.0)
            except (TypeError, ValueError):
                pass
        self._sleep(delay)

    def _request(self, method, endpoint, *, params=None, body=None, auth=True, before_send=None):
        resp = self._send(method, endpoint, params=params, body=body, auth=auth, before_send=before_send)
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        if method != "GET":
            raise KalshiOutcomeUnknown("%s %s: accepted, but the reply was not a JSON object" % (method, endpoint))
        raise KalshiNetworkError("%s %s: the reply was not a JSON object" % (method, endpoint))

    def _paged(self, endpoint, key, params, max_pages=10, limit=1000):
        items, cursor = [], None
        for _ in range(max_pages):
            data = self._request("GET", endpoint, params=dict(params, limit=limit, cursor=cursor))
            page = data.get(key, False)
            if page is None:
                page = []         # an empty Go slice can arrive as null
            if not isinstance(page, list):
                raise KalshiNetworkError("%s: the reply has no %r list, so it is not trusted as empty" % (endpoint, key))
            items.extend(page)
            cursor = data.get("cursor")
            if not cursor:
                return items
        raise KalshiError("%s: more than %d pages; refusing to return a truncated list" % (endpoint, max_pages))

    # ---- public market data (no credentials)

    def exchange_status(self):
        return self._request("GET", "/exchange/status", auth=False)

    def list_markets(self, status=None, series=SERIES, limit=100):
        data = self._request("GET", "/markets", params={"series_ticker": series, "status": status, "limit": limit},
                             auth=False)
        return data.get("markets") or []

    def markets_closing_between(self, min_close_ts, max_close_ts, series=SERIES, limit=10):
        """Markets (any status) closing in the window, earliest close first.

        The status=unopened listing is newest-created first and reaches weeks ahead, so the next market is
        found by close time instead.
        """
        data = self._request("GET", "/markets", params={"series_ticker": series, "min_close_ts": int(min_close_ts),
                                                        "max_close_ts": int(max_close_ts), "limit": limit}, auth=False)
        return sorted(data.get("markets") or [], key=lambda m: m.get("close_time") or "")

    def get_market(self, ticker):
        data = self._request("GET", "/markets/%s" % quote(ticker, safe=""), auth=False)
        return data.get("market") or data

    def get_orderbook(self, ticker):
        """The orderbook_fp dict ({yes_dollars, no_dollars}); uncached, unlike get_market."""
        data = self._request("GET", "/markets/%s/orderbook" % quote(ticker, safe=""), auth=False)
        return data.get("orderbook_fp") or {}

    # ---- authenticated reads

    def get_balance(self, exchange_index=None, *, force=False, subaccount=None):
        """Available balance. Kalshi allows 1 call/s, so results are cached briefly and calls are spaced.

        Returns {'dollars': Decimal, 'cents': int, 'breakdown': {exchange_index: Decimal dollars}, ...}.
        With exchange_index the figure is that shard's balance; without it, all shards combined.
        """
        cache_key = exchange_index if subaccount is None else (exchange_index, check_subaccount(subaccount))
        now = self._clock()
        cached = self._balance_cache.get(cache_key)
        if cached is not None and not force and now - cached[0] < self._balance_ttl:
            return cached[1]
        if self._balance_last is not None:
            wait = self._balance_gap - (now - self._balance_last)
            if wait > 0:
                self._sleep(wait)
        data = self._request("GET", "/portfolio/balance",
                             params={"exchange_index": exchange_index,
                                     "subaccount": self.subaccount if subaccount is None else subaccount})
        self._balance_last = self._clock()
        if data.get("balance_dollars") not in (None, ""):
            amount = dec(data["balance_dollars"])
        elif isinstance(data.get("balance"), int) and not isinstance(data.get("balance"), bool):
            amount = Decimal(data["balance"]) / 100
        else:
            raise KalshiError("unexpected /portfolio/balance reply: no balance field")
        breakdown = {int(e["exchange_index"]): dec(e["balance"]) for e in data.get("balance_breakdown") or []}
        result = {"dollars": amount, "cents": int((amount * 100).to_integral_value(ROUND_FLOOR)),
                  "breakdown": breakdown, "updated_ts": data.get("updated_ts"), "exchange_index": exchange_index}
        self._balance_cache[cache_key] = (self._balance_last, result)
        return result

    def subaccount_balances(self):
        data = self._request("GET", "/portfolio/subaccounts/balances")
        try:
            rows = data["subaccount_balances"]
            if not isinstance(rows, list):
                raise TypeError
            balances = {}
            for row in rows:
                sub, shard, raw = row["subaccount_number"], row["exchange_index"], row["balance"]
                if type(sub) is not int or type(shard) is not int or shard < 0 or not isinstance(raw, str) or not raw:
                    raise ValueError
                check_subaccount(sub)
                balance = Decimal(raw)
                if not balance.is_finite() or balance < 0 or (sub, shard) in balances:
                    raise ValueError
                balances[(sub, shard)] = balance
            return balances
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise KalshiError("unexpected /portfolio/subaccounts/balances reply") from None

    def transfer_subaccounts(self, source, destination, cents, transfer_id, exchange_index):
        """One authenticated write; the caller must persist the id before attempting it."""
        check_subaccount(source)
        check_subaccount(destination)
        if source is None or destination is None or source == destination or type(cents) is not int or cents <= 0:
            raise ValueError("transfer requires distinct subaccounts and positive whole cents")
        return self._request("POST", "/portfolio/subaccounts/transfer", body={
            "from_subaccount": source, "to_subaccount": destination, "amount_cents": cents,
            "client_transfer_id": transfer_id, "exchange_index": exchange_index,
        })

    def get_order(self, order_id):
        """One order. Reads are eventually consistent, so a brand-new order can briefly 404."""
        data = self._request("GET", "/portfolio/orders/%s" % quote(order_id, safe=""))
        return data.get("order") or data

    def list_orders(self, *, ticker=None, status=None, min_ts=None):
        return self._paged("/portfolio/orders", "orders", {"ticker": ticker, "status": status, "min_ts": min_ts,
                                                           "subaccount": self.subaccount})

    def find_order(self, ticker, client_order_id):
        """The order with this client_order_id on the market, or None."""
        for order in self.list_orders(ticker=ticker):
            if order.get("client_order_id") == client_order_id:
                return order
        return None

    def list_fills(self, *, ticker=None, order_id=None, min_ts=None):
        return self._paged("/portfolio/fills", "fills", {"ticker": ticker, "order_id": order_id, "min_ts": min_ts,
                                                         "subaccount": self.subaccount})

    def list_positions(self, *, ticker=None):
        return self._paged("/portfolio/positions", "market_positions",
                           {"ticker": ticker, "count_filter": "position", "subaccount": self.subaccount})

    # ---- writes (never retried)

    def create_order(self, ticker, outcome, price_cents, count, client_order_id, *, expiration_ts=None,
                     post_only=True, before_send=None):
        """Place a resting limit order. 201 means accepted, not resting: check remaining_count."""
        body = order_body(ticker, outcome, price_cents, count, client_order_id,
                          exchange_index=self.exchange_index, expiration_ts=expiration_ts, post_only=post_only,
                          subaccount=self.subaccount)
        return self._request("POST", "/portfolio/events/orders", body=body, before_send=before_send)

    def cancel_order(self, order_id, ticker):
        """Cancel a resting order. market_ticker lets Kalshi route the cancel to the right shard."""
        return self._request("DELETE", "/portfolio/events/orders/%s" % quote(order_id, safe=""),
                             params={"market_ticker": ticker, "subaccount": self.subaccount})
