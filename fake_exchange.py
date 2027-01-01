"""In-memory stand-in for Kalshi's REST API, used only by the tests.

FakeExchange.request has the signature of requests.Session.request, so the real KalshiClient (signing, hosts,
request bodies, parsing, retries) runs against it unchanged. It enforces what Kalshi's docs promise: signed
headers inside a 30 s window, reads on the read host and writes on the write host, the v2 order schema, YES-leg
side and price semantics (bid buys YES, ask buys NO at 1 - price), post-only crossing, the 1 call per second
balance limit, eventually consistent order reads and subaccounts: balance, order and fill reads that leave the
field out cover every subaccount, orders, cancels and positions default to the primary one (0), and a key locked
to one subaccount (restricted_to) gets a 403 for any other. A request it does not model fails the test.
"""
import base64
import functools
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from email.utils import formatdate
from http import HTTPStatus
from typing import Any, NamedTuple

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from requests.structures import CaseInsensitiveDict

import kalshi_client as kc

D = Decimal
T0 = datetime(2026, 12, 24, 16, 30, 0, tzinfo=timezone.utc).timestamp()   # 11:30 ET, a KXBTC15M market opens
TICKER = "KXBTC15M-26DEC241145-45"                                          # closes T0 + 900
NEXT_TICKER = "KXBTC15M-26DEC241200-00"                                     # closes T0 + 1800
KEY_ID = "test-key-0123456789"
API = "/trade-api/v2"


def zulu(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unix(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def money(value, places=4):
    return format(D(value).quantize(D(1).scaleb(-places)), "f")


@functools.lru_cache(maxsize=None)
def ed_key():
    return ed25519.Ed25519PrivateKey.generate()


@functools.lru_cache(maxsize=None)
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pem(key, traditional=False):
    fmt = serialization.PrivateFormat.TraditionalOpenSSL if traditional else serialization.PrivateFormat.PKCS8
    return key.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption()).decode()


class Req(NamedTuple):
    method: str
    endpoint: str          # path after /trade-api/v2
    params: dict
    data: Any              # the exact request body text
    body: Any              # the body parsed as JSON
    headers: dict
    url: str


class NoNetwork:
    """A session that fails the test on any request."""

    def request(self, *args, **kwargs):
        raise AssertionError("unexpected network call: %r %r" % (args, kwargs))


class Probe:
    """Sits between the client and the fake exchange so a test can act just before or after a request:
    before(method, endpoint) runs first, after(method, endpoint, response) sees the reply and may change it."""

    def __init__(self, ex):
        self.ex, self.before, self.after = ex, None, None

    def request(self, method, url, **kw):
        endpoint = url.split(API, 1)[1]
        if self.before:
            self.before(method, endpoint)
        resp = self.ex.request(method, url, **kw)
        if self.after:
            self.after(method, endpoint, resp)
        return resp


class FakeExchange:
    FIELDS = {"ticker", "client_order_id", "side", "count", "price", "expiration_time", "time_in_force",
              "post_only", "self_trade_prevention_type", "cancel_order_on_pause", "reduce_only", "subaccount",
              "order_group_id", "exchange_index"}

    def __init__(self, env="prod", key=None, key_id=KEY_ID, now=T0 + 100):
        self.env, self.key_id = env, key_id
        self.public_key = key.public_key() if key is not None else None
        self.now = float(now)            # the server clock, unix seconds
        self.local_offset = 0.0          # local clock minus server clock
        self.balances = {0: D(0), 2: D(20)}   # the primary subaccount (0), dollars by exchange_index
        self.sub_balances = {}           # every other subaccount: {number: {exchange_index: dollars}}, see wallet()
        self.restricted_to = None        # a key locked to one subaccount: it may omit the field or name that one
        self.markets, self.books = {}, {}
        self.orders, self.fills, self.positions = {}, [], {}
        self.transfers = set()
        self.sub_positions = {}          # contracts held by other subaccounts: {number: {ticker: {yes, no}}}
        self.log, self.faults = [], []
        self.accept_preopen = False      # take orders on a market that is still 'initialized'
        self.new_order_404_reads = 0     # a new order 404s for this many reads (eventual consistency)
        self.cancel_lag_reads = 0        # a cancelled order still reads as resting for this many reads
        self.balance_style = "both"      # 'cents' leaves balance_dollars out of the balance reply
        self.honor_expiration = True     # the exchange cancels a resting order at its expiration_time
        self.page_size = 1000
        self.exchange_active = True
        self._last_balance_call = None
        self._seq = 0
        self.add_market(TICKER, T0, T0 + 900)

    # ---- time

    def clock(self):
        return self.now + self.local_offset

    def sleep(self, seconds):
        self.now += max(float(seconds), 0.0)

    # ---- world setup

    def wallet(self, sub=0):
        """One subaccount's dollars by exchange_index. Subaccount 0 is the primary account (self.balances);
        every other subaccount starts empty."""
        return self.balances if sub == 0 else self.sub_balances.setdefault(sub, {0: D(0), 2: D(0)})

    def holdings(self, sub=0):
        """One subaccount's contracts by ticker (self.positions for the primary account)."""
        return self.positions if sub == 0 else self.sub_positions.setdefault(sub, {})

    def add_market(self, ticker, open_ts, close_ts, *, status=None, exchange_index=2, yes=None, no=None):
        status = status or ("initialized" if self.now < open_ts else "active")
        self.markets[ticker] = {
            "ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": status, "result": "",
            "exchange_index": exchange_index, "open_time": zulu(open_ts), "close_time": zulu(close_ts),
            "floor_strike": 87000.5, "strike_type": "greater_or_equal", "settlement_timer_seconds": 1,
            "price_level_structure": "tapered_deci_cent", "_open": open_ts, "_close": close_ts,
        }
        default_yes = [("0.4500", "300.00"), ("0.4600", "200.00"), ("0.4700", "150.00")]
        default_no = [("0.5000", "120.00"), ("0.5100", "80.00")]
        self.set_book(ticker, default_yes if yes is None else yes, default_no if no is None else no)

    def set_book(self, ticker, yes, no):
        """yes / no: lists of (price string, size string), the best bid last."""
        self.books[ticker] = {"yes_dollars": [list(x) for x in yes], "no_dollars": [list(x) for x in no]}

    def best(self, ticker):
        """(best YES bid, best NO bid) as Decimal dollars; None for an empty side."""
        book = self.books[ticker]
        yes = [D(p) for p, _ in book["yes_dollars"]]
        no = [D(p) for p, _ in book["no_dollars"]]
        return (max(yes) if yes else None), (max(no) if no else None)

    def inject(self, method, endpoint, kind, *, status=500, code="internal_error", message="injected", times=1):
        """Make the next `times` matching requests fail. kind: 'status' (error reply, request not processed),
        'timeout' (no reply, not processed), 'timeout_after' (processed, reply lost), 'status_after'
        (processed, error reply)."""
        self.faults.append({"method": method, "endpoint": endpoint, "kind": kind, "status": status,
                            "code": code, "message": message, "times": times})

    # ---- test helpers

    def calls(self, method=None, endpoint=None):
        return [r for r in self.log if (method is None or r.method == method)
                and (endpoint is None or r.endpoint.startswith(endpoint))]

    @property
    def writes(self):
        return [r for r in self.log if r.method != "GET"]

    def creates(self):
        return self.calls("POST", "/portfolio/events/orders")

    def resting(self):
        return [o for o in self.orders.values() if o["status"] == "resting"]

    def fill(self, order_id, count=None, *, taker=False, fee="0"):
        """Fill `count` contracts (default: all that remain) of a resting order."""
        order = self.orders[order_id]
        assert order["status"] == "resting", "can only fill a resting order, this one is %s" % order["status"]
        remaining = D(order["remaining_count_fp"])
        n = remaining if count is None else D(str(count))
        assert 0 < n <= remaining
        fee = D(str(fee))
        sub = order["_sub"]
        order["fill_count_fp"] = money(D(order["fill_count_fp"]) + n, 2)
        order["remaining_count_fp"] = money(remaining - n, 2)
        if remaining == n:
            order["status"] = "executed"
        self.wallet(sub)[order["exchange_index"]] -= fee
        self._seq += 1
        fill = {"fill_id": "fill-%d" % self._seq, "order_id": order_id, "ticker": order["ticker"],
                "outcome_side": order["outcome_side"], "book_side": order["book_side"], "count_fp": money(n, 2),
                "yes_price_dollars": order["yes_price_dollars"], "no_price_dollars": order["no_price_dollars"],
                "is_taker": taker, "created_time": zulu(self.now), "fee_cost": money(fee),
                "subaccount_number": sub}
        self.fills.append(fill)
        pos = self.holdings(sub).setdefault(order["ticker"], {"yes": D(0), "no": D(0)})
        pos[order["outcome_side"]] += n
        return fill

    def close_market(self, ticker):
        self.markets[ticker]["status"] = "closed"
        self._cancel_resting(ticker)

    def determine(self, ticker, result):
        """The market has a result but positions have not been paid out yet."""
        if self.markets[ticker]["status"] == "active":
            self.close_market(ticker)
        self.markets[ticker].update(status="determined", result=result)

    def finalize(self, ticker):
        """Pay $1 per winning contract, into the subaccount that holds it, and mark the market finalized."""
        market = self.markets[ticker]
        assert market["result"] in ("yes", "no"), "determine() first"
        market["status"] = "finalized"
        for sub in [0, *self.sub_positions]:
            won = self.holdings(sub).get(ticker, {}).get(market["result"], D(0))
            self.wallet(sub)[market["exchange_index"]] += won

    def settle(self, ticker, result):
        self.determine(ticker, result)
        self.finalize(ticker)

    def _cancel_resting(self, ticker):
        for order in list(self.orders.values()):
            if order["ticker"] == ticker and order["status"] == "resting":
                self._cancel(order)

    def _cancel(self, order):
        remaining = D(order["remaining_count_fp"])
        side_price = D(order["yes_price_dollars"]) if order["book_side"] == "bid" else D(order["no_price_dollars"])
        self.wallet(order["_sub"])[order["exchange_index"]] += side_price * remaining
        order["status"] = "canceled"
        order["remaining_count_fp"] = "0.00"
        order["_stale"] = self.cancel_lag_reads
        order["_stale_remaining"] = money(remaining, 2)

    def _tick(self):
        for market in self.markets.values():
            if market["status"] == "initialized" and self.now >= market["_open"]:
                market["status"] = "active"
            if market["status"] == "active" and self.now >= market["_close"]:
                self.close_market(market["ticker"])
        for order in list(self.orders.values()):
            if self.honor_expiration and order["status"] == "resting" and order["_exp"] is not None \
                    and self.now >= order["_exp"]:
                self._cancel(order)

    # ---- HTTP entry point

    def request(self, method, url, params=None, data=None, headers=None, timeout=None, allow_redirects=True):
        assert allow_redirects is False, "a signed request must never follow a redirect"
        headers = dict(headers or {})
        base = kc.HOSTS[self.env]["write" if method != "GET" else "read"]
        assert url.startswith(base), "%s %s must go to %s" % (method, url, base)
        endpoint = url[len(base):]
        assert "?" not in endpoint, "query parameters must be passed as params, not in the URL"
        if data is not None:
            assert isinstance(data, str) and headers.get("Content-Type") == "application/json"
        self.log.append(Req(method, endpoint, dict(params or {}), data, json.loads(data) if data else None,
                            headers, url))
        fault = self._take_fault(method, endpoint)
        if fault and fault["kind"] == "timeout":
            raise requests.exceptions.ReadTimeout("injected timeout")
        if fault and fault["kind"] == "status":
            return self._error(fault["status"], fault["code"], fault["message"])
        self._tick()
        resp = self._route(method, endpoint, dict(params or {}), json.loads(data) if data else None, headers)
        if fault and fault["kind"] == "timeout_after":
            raise requests.exceptions.ReadTimeout("injected timeout after the request was processed")
        if fault and fault["kind"] == "status_after":
            return self._error(fault["status"], fault["code"], fault["message"])
        return resp

    def _take_fault(self, method, endpoint):
        for fault in self.faults:
            if fault["method"] == method and endpoint.startswith(fault["endpoint"]):
                fault["times"] -= 1
                if fault["times"] <= 0:
                    self.faults.remove(fault)
                return fault
        return None

    def _resp(self, status, payload):
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(payload).encode()
        resp._content_consumed = True
        resp.reason = HTTPStatus(status).phrase
        resp.headers = CaseInsensitiveDict({"Date": formatdate(self.now, usegmt=True),
                                            "Content-Type": "application/json"})
        return resp

    def _error(self, status, code, message="", details=None):
        err = {"code": code, "message": message}
        if details:
            err["details"] = details
        return self._resp(status, {"error": err})

    def _auth_error(self, method, endpoint, headers):
        key, stamp, sig = (headers.get(h) for h in
                           ("KALSHI-ACCESS-KEY", "KALSHI-ACCESS-TIMESTAMP", "KALSHI-ACCESS-SIGNATURE"))
        if not (key and stamp and sig):
            return self._error(401, "authentication_error", "missing authentication headers", "INVALID_PARAMETER")
        if key != self.key_id:
            return self._error(401, "authentication_error", "unknown key", "NOT_FOUND")
        try:
            millis = int(stamp)
        except ValueError:
            return self._error(401, "authentication_error", "bad timestamp", "INVALID_PARAMETER")
        if abs(millis / 1000.0 - self.now) > 30:
            return self._error(401, "header_timestamp_expired", "timestamp outside the allowed window")
        message = (stamp + method + API + endpoint).encode()
        try:
            raw = base64.b64decode(sig, validate=True)
            if isinstance(self.public_key, ed25519.Ed25519PublicKey):
                self.public_key.verify(raw, message)
            else:
                pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
                self.public_key.verify(raw, message, pss, hashes.SHA256())
        except (InvalidSignature, ValueError):
            return self._error(401, "authentication_error", "bad signature", "INCORRECT_API_KEY_SIGNATURE")
        return None

    # ---- routing

    def _route(self, method, endpoint, params, body, headers):
        public = endpoint.startswith(("/exchange/", "/markets"))
        if not public:
            bad = self._auth_error(method, endpoint, headers)
            if bad is not None:
                return bad
        parts = endpoint.strip("/").split("/")
        if method == "GET":
            if endpoint == "/exchange/status":
                return self._exchange_status()
            if endpoint == "/markets":
                return self._list_markets(params)
            if parts[0] == "markets" and len(parts) == 2:
                return self._get_market(parts[1])
            if parts[0] == "markets" and len(parts) == 3 and parts[2] == "orderbook":
                return self._get_book(parts[1])
            if endpoint == "/portfolio/balance":
                return self._balance(params)
            if endpoint == "/portfolio/subaccounts/balances":
                subs = [0, *self.sub_balances] if self.restricted_to is None else [self.restricted_to]
                return self._resp(200, {"subaccount_balances": [
                    {"subaccount_number": sub, "exchange_index": shard, "balance": money(amount),
                     "updated_ts": int(self.now)}
                    for sub in subs for shard, amount in self.wallet(sub).items()
                ]})
            if endpoint == "/portfolio/orders":
                return self._list_orders(params)
            if parts[:2] == ["portfolio", "orders"] and len(parts) == 3:
                return self._get_order(parts[2])
            if endpoint == "/portfolio/fills":
                return self._list_fills(params)
            if endpoint == "/portfolio/positions":
                return self._list_positions(params)
        if method == "POST" and endpoint == "/portfolio/events/orders":
            return self._create(body)
        if method == "POST" and endpoint == "/portfolio/subaccounts/transfer":
            cid, index = body["client_transfer_id"], body["exchange_index"]
            source, dest = body["from_subaccount"], body["to_subaccount"]
            amount = D(body["amount_cents"]) / 100
            assert source != dest and index >= 0 and amount > 0
            if cid not in self.transfers:
                if self.wallet(source)[index] < amount:
                    return self._error(400, "insufficient_balance")
                self.wallet(source)[index] -= amount
                self.wallet(dest)[index] += amount
                self.transfers.add(cid)
            return self._resp(200, {})
        if method == "DELETE" and parts[:3] == ["portfolio", "events", "orders"] and len(parts) == 4:
            return self._cancel_route(parts[3], params)
        raise AssertionError("the fake exchange does not model %s %s" % (method, endpoint))

    def _page(self, items, key, params):
        offset = int(params.get("cursor") or 0)
        size = min(int(params.get("limit") or 1000), self.page_size)
        chunk = items[offset:offset + size]
        more = offset + size < len(items)
        return self._resp(200, {key: chunk, "cursor": str(offset + size) if more else ""})

    @staticmethod
    def _view(item):
        return {k: v for k, v in item.items() if not k.startswith("_")}

    def _exchange_status(self):
        shard = {"exchange_active": self.exchange_active, "trading_active": self.exchange_active}
        return self._resp(200, dict(shard, exchange_index_statuses=[
            dict(shard, exchange_index=0, description="Everything else"),
            dict(shard, exchange_index=2, description="Crypto & Commodities")]))

    def _list_markets(self, params):
        wanted = {"open": {"active"}, "unopened": {"initialized"}, "closed": {"closed"},
                  "settled": {"determined", "finalized"}}.get(params.get("status"))
        items = [m for m in self.markets.values()
                 if (not params.get("series_ticker") or m["ticker"].startswith(params["series_ticker"] + "-"))
                 and (wanted is None or m["status"] in wanted)
                 and (params.get("min_close_ts") is None or m["_close"] >= int(params["min_close_ts"]))
                 and (params.get("max_close_ts") is None or m["_close"] <= int(params["max_close_ts"]))]
        return self._page([self._view(m) for m in items], "markets", params)

    def _get_market(self, ticker):
        if ticker not in self.markets:
            return self._error(404, "not_found", "market not found")
        return self._resp(200, {"market": self._view(self.markets[ticker])})

    def _get_book(self, ticker):
        if ticker not in self.markets:
            return self._error(404, "not_found", "market not found")
        return self._resp(200, {"orderbook_fp": self.books[ticker]})

    def _subaccount(self, source, default):
        """(subaccount, error reply): the subaccount a request acts on. `default` is what Kalshi assumes when the
        field is left out: 0 for orders, cancels and positions, None (every subaccount) for balance, order and
        fill lists. A key locked to one subaccount acts on that one when the field is left out and gets a 403
        when it names another."""
        named = source.get("subaccount")
        if named is None:
            return (default if self.restricted_to is None else self.restricted_to), None
        if isinstance(named, bool) or not re.fullmatch(r"\d{1,2}", str(named)) or int(named) > 63:
            return None, self._error(400, "invalid_parameters", "subaccount must be a whole number from 0 to 63")
        named = int(named)
        if self.restricted_to is not None and named != self.restricted_to:
            return None, self._error(403, "subaccount_is_restricted_by_API_key",
                                     "this API key is restricted to subaccount %d" % self.restricted_to)
        return named, None

    def _balance(self, params):
        if self._last_balance_call is not None and self.now - self._last_balance_call < 1.0:
            return self._error(429, "too_many_requests", "balance is limited to 1 call per second")
        self._last_balance_call = self.now
        sub, bad = self._subaccount(params, None)
        if bad is not None:
            return bad
        subs = [0, *self.sub_balances] if sub is None else [sub]
        books = [self.wallet(s) for s in subs]
        shard = params.get("exchange_index")
        total = sum(b[int(shard)] for b in books) if shard is not None else sum(sum(b.values()) for b in books)
        by_shard = {i: sum(b.get(i, D(0)) for b in books) for i in sorted({i for b in books for i in b})}
        reply = {"balance": int(total * 100), "balance_dollars": money(total), "portfolio_value": 0,
                 "updated_ts": int(self.now),
                 "balance_breakdown": [{"exchange_index": i, "balance": money(v)} for i, v in by_shard.items()]}
        if self.balance_style == "cents":
            del reply["balance_dollars"]
        return self._resp(200, reply)

    def _list_orders(self, params):
        sub, bad = self._subaccount(params, None)
        if bad is not None:
            return bad
        items = [self._view(o) for o in self.orders.values()
                 if (not params.get("ticker") or o["ticker"] == params["ticker"])
                 and (not params.get("status") or o["status"] == params["status"])
                 and (sub is None or o["_sub"] == sub)]
        return self._page(items, "orders", params)

    def _get_order(self, order_id):
        order = self.orders.get(order_id)
        if order is None:
            return self._error(404, "not_found", "order not found")
        if order["_lag"] > 0:
            order["_lag"] -= 1
            return self._error(404, "not_found", "order not found yet")
        view = self._view(order)
        if order["_stale"] > 0:
            order["_stale"] -= 1
            view.update(status="resting", remaining_count_fp=order["_stale_remaining"])
        return self._resp(200, {"order": view})

    def _list_fills(self, params):
        sub, bad = self._subaccount(params, None)
        if bad is not None:
            return bad
        since = params.get("min_ts")
        items = [f for f in self.fills
                 if (not params.get("ticker") or f["ticker"] == params["ticker"])
                 and (not params.get("order_id") or f["order_id"] == params["order_id"])
                 and (since is None or _unix(f["created_time"]) >= int(since))
                 and (sub is None or f.get("subaccount_number", 0) == sub)]
        return self._page(items, "fills", params)

    def _list_positions(self, params):
        sub, bad = self._subaccount(params, 0)
        if bad is not None:
            return bad
        items = [{"ticker": t, "position_fp": money(p["yes"] - p["no"], 2)} for t, p in self.holdings(sub).items()
                 if (not params.get("ticker") or t == params["ticker"]) and (p["yes"] or p["no"])]
        return self._page(items, "market_positions", params)

    # ---- orders

    def _create(self, body):
        def bad(message, status=400, code="invalid_parameters"):
            return self._error(status, code, message)

        if not isinstance(body, dict):
            return bad("body must be a JSON object")
        unknown = set(body) - self.FIELDS
        if unknown:
            return bad("unknown field(s): %s" % ", ".join(sorted(unknown)))
        for field in ("ticker", "side", "count", "price", "time_in_force", "self_trade_prevention_type"):
            if not body.get(field):
                return bad("%s is required" % field)
        if body["side"] not in ("bid", "ask"):
            return bad("side must be bid or ask")
        if body["time_in_force"] not in ("fill_or_kill", "good_till_canceled", "immediate_or_cancel"):
            return bad("invalid time_in_force")
        if body["self_trade_prevention_type"] not in ("taker_at_cross", "maker"):
            return bad("invalid self_trade_prevention_type")
        cid = body.get("client_order_id", "")
        if cid and not (isinstance(cid, str) and re.fullmatch(r"[A-Za-z0-9_:+=/-]{1,64}", cid)):
            return bad("invalid client_order_id")
        if not isinstance(body["count"], str) or not re.fullmatch(r"\d+(\.\d{1,2})?", body["count"]) \
                or D(body["count"]) <= 0:
            return bad("count must be a positive string such as '1.00'", code="invalid_order_size")
        if not isinstance(body["price"], str) or not re.fullmatch(r"\d\.\d{2,4}", body["price"]):
            return bad("price must be a dollar string such as '0.4800'", code="invalid_price")
        yes_price = D(body["price"])
        if not D("0.01") <= yes_price <= D("0.99") or yes_price * 100 != (yes_price * 100).to_integral_value():
            return bad("price must be a whole cent from 0.01 to 0.99", code="invalid_price")
        if "post_only" in body and not isinstance(body["post_only"], bool):
            return bad("post_only must be a boolean")
        if body.get("post_only") and body["time_in_force"] != "good_till_canceled":
            return bad("post_only needs good_till_canceled", code="invalid_order")
        expiry = None
        if "expiration_time" in body:
            expiry = body["expiration_time"]
            if isinstance(expiry, bool) or not isinstance(expiry, int):
                return bad("expiration_time must be an integer Unix timestamp in seconds")
            if body["time_in_force"] != "good_till_canceled":
                return bad("expiration_time needs good_till_canceled", code="invalid_order")
            if expiry <= self.now:
                return bad("expiration_time is in the past", code="invalid_order")
        if "exchange_index" in body and (isinstance(body["exchange_index"], bool)
                                         or not isinstance(body["exchange_index"], int)):
            return bad("exchange_index must be an integer")
        if "subaccount" in body and (isinstance(body["subaccount"], bool) or not isinstance(body["subaccount"], int)):
            return bad("subaccount must be an integer")
        sub, denied = self._subaccount(body, 0)
        if denied is not None:
            return denied
        market = self.markets.get(body["ticker"])
        if market is None:
            return self._error(404, "market_not_found", "no such market")
        if body.get("exchange_index", market["exchange_index"]) != market["exchange_index"]:
            return bad("exchange_index does not match the market's shard")
        status = market["status"]
        if status != "active" and not (status == "initialized" and self.accept_preopen):
            return self._error(409, "market_inactive", "the market is %s" % status)
        if cid and any(o["client_order_id"] == cid and o["status"] == "resting" for o in self.orders.values()):
            return self._error(409, "order_already_exists", "client_order_id is already in use")

        count = D(body["count"])
        bid = body["side"] == "bid"
        cost = (yes_price if bid else 1 - yes_price) * count
        shard = market["exchange_index"]
        funds = self.wallet(sub)
        if funds[shard] < cost:
            if sum(funds.values()) >= cost:
                return self._error(404, "insufficient_shard_balance", "move funds to this exchange shard")
            return self._error(400, "insufficient_balance", "not enough balance")
        best_yes, best_no = self.best(body["ticker"])
        if bid and best_no is not None and yes_price >= 1 - best_no:
            crosses = True
        elif not bid and best_yes is not None and yes_price <= best_yes:
            crosses = True
        else:
            crosses = False
        if crosses and body.get("post_only"):
            return self._error(400, "invalid_order", "invalid order", "post only cross")

        crossed = D(0)
        fee = D(0)
        if crosses:
            opposite = "no_dollars" if bid else "yes_dollars"
            best_price = best_no if bid else best_yes
            available = sum((D(size) for price, size in self.books[body["ticker"]][opposite]
                             if D(price) == best_price), D(0))
            crossed = min(count, available)
            side_price = yes_price if bid else 1 - yes_price
            fee = (D("0.07") * crossed * side_price * (1 - side_price)).quantize(D("0.01"),
                                                                                rounding=ROUND_CEILING)
            if funds[shard] < cost + fee:
                return self._error(400, "insufficient_balance", "not enough balance for cost and fee")
        self._seq += 1
        order_id = "order-%d" % self._seq
        funds[shard] -= cost
        self.orders[order_id] = {
            "order_id": order_id, "client_order_id": cid, "ticker": body["ticker"], "status": "resting",
            "outcome_side": "yes" if bid else "no", "book_side": body["side"],
            "yes_price_dollars": money(yes_price), "no_price_dollars": money(1 - yes_price),
            "initial_count_fp": money(count, 2), "fill_count_fp": "0.00", "remaining_count_fp": money(count, 2),
            "taker_fees_dollars": "0.0000", "maker_fees_dollars": "0.0000",
            "expiration_time": zulu(expiry) if expiry else None, "created_time": zulu(self.now),
            "last_update_time": zulu(self.now), "exchange_index": shard,
            "_sub": sub, "_exp": expiry, "_lag": self.new_order_404_reads, "_stale": 0, "_stale_remaining": "0.00",
        }
        if crossed:
            self.fill(order_id, crossed, taker=True, fee=fee)
        order = self.orders[order_id]
        return self._resp(201, {"order_id": order_id, "client_order_id": cid, "fill_count": order["fill_count_fp"],
                                "remaining_count": order["remaining_count_fp"], "ts_ms": int(self.now * 1000)})

    def _cancel_route(self, order_id, params):
        sub, denied = self._subaccount(params, 0)
        if denied is not None:
            return denied
        order = self.orders.get(order_id)
        if order is None or order["status"] != "resting" or params.get("market_ticker") != order["ticker"] \
                or order["_sub"] != sub:
            return self._error(404, "not_found", "order not found or no longer resting")
        remaining = order["remaining_count_fp"]
        self._cancel(order)
        return self._resp(200, {"order_id": order_id, "client_order_id": order["client_order_id"],
                                "reduced_by": remaining, "ts_ms": int(self.now * 1000)})


def make_client(ex, key=None, **kw):
    """A real KalshiClient wired to the fake exchange and its clock."""
    key = key if key is not None else ed_key()
    return kc.KalshiClient(KEY_ID, key, env=ex.env, session=ex, clock=ex.clock, sleep=ex.sleep, **kw)


def make_exchange(env="prod", key=None, *, now=T0 + 100, **client_kw):
    key = key if key is not None else ed_key()
    ex = FakeExchange(env=env, key=key, now=now)
    return ex, make_client(ex, key, **client_kw)
