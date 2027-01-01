"""Public, read-only data sources: Coinbase spot price and 1-minute candles, Kalshi KXBTC15M markets and order books.

No API keys and no orders. Every network or format problem is raised as FeedError; its `code` is a short, stable
reason that the bot logs and stores when it skips a market.
"""
import logging
import re
import threading
import time
from email.utils import parsedate_to_datetime
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests

import capture_config as cfg

LOG = logging.getLogger("btc15.feeds")
SERIES = cfg.SERIES
HEADERS = {"User-Agent": cfg.USER_AGENT}
ONE = Decimal(1)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_TIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$")


class FeedError(Exception):
    """A data source failed or returned something unusable. `code` is the stable skip reason."""

    def __init__(self, code, detail=""):
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


class NotFound(FeedError):
    """Kalshi answered 404: the market does not exist (yet)."""


def parse_time(value):
    """ISO 8601 -> aware UTC datetime. Accepts 'Z', offsets and any number of fractional digits
    (Kalshi sends 5, Coinbase sends 9), which datetime.fromisoformat rejects before Python 3.11."""
    m = _TIME.match(str(value).strip())
    if not m:
        raise ValueError("unrecognised time %r" % (value,))
    year, month, day, hour, minute, second = (int(g) for g in m.groups()[:6])
    micro = int((m.group(7) or "0")[:6].ljust(6, "0"))
    out = datetime(year, month, day, hour, minute, second, micro, tzinfo=timezone.utc)
    zone = m.group(8)
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        out -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return out


def to_decimal(value):
    """Finite Decimal or None. Kalshi sends prices and counts as strings ('0.5500', '12.00')."""
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value))
    except InvalidOperation:
        return None
    return out if out.is_finite() else None


def iso_z(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- HTTP -------------------------------------------------------------------------------------------------------

_local = threading.local()


def _session():
    """One keep-alive session per thread (the main loop and the capture thread both fetch)."""
    s = getattr(_local, "session", None)
    if s is None:
        s = _local.session = requests.Session()
        s.headers.update(HEADERS)
    return s


def coinbase_get(path, params=None, timeout=15, code="coinbase_unavailable"):
    try:
        r = _session().get(cfg.COINBASE_BASE + path, params=params, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        raise FeedError(code, "%s: %s" % (type(exc).__name__, exc)) from exc


class HostRotation:
    """Preferred-first list of Kalshi read hosts. A host that just failed is tried last for `cooloff` seconds."""

    def __init__(self, bases, cooloff, clock=time.monotonic):
        self.bases = tuple(bases)
        self.cooloff = cooloff
        self._clock = clock
        self._bad_until = {}
        self._rate_until = {}
        self._rate_delay = {}
        self._lock = threading.Lock()

    def order(self, *, skip_throttled=False):
        now = self._clock()
        with self._lock:
            available = [b for b in self.bases if self._rate_until.get(b, 0) <= now]
            good = [b for b in available if self._bad_until.get(b, 0) <= now]
            bad = [b for b in available if b not in good]
            throttled = sorted((b for b in self.bases if b not in available),
                               key=lambda b: self._rate_until[b])
        return good + bad + ([] if skip_throttled else throttled)

    def fail(self, base):
        with self._lock:
            self._bad_until[base] = self._clock() + self.cooloff

    def rate_limit(self, base, retry_after=None):
        """Try throttled hosts last without sleeping; cap backoff and Retry-After at 300 seconds."""
        delay = None
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    delay = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    pass
        with self._lock:
            backoff = min(120, max(self.cooloff, 1) * 2 ** min(self._rate_delay.get(base, 0), 1))
            self._rate_delay[base] = self._rate_delay.get(base, 0) + 1
            self._rate_until[base] = self._clock() + min(300, max(backoff, delay or 0))

    def success(self, base):
        with self._lock:
            self._rate_delay.pop(base, None)
            self._rate_until.pop(base, None)


HOSTS = HostRotation(cfg.KALSHI_READ_BASES, cfg.HOST_COOLOFF_S)
RATE_SUMMARY_S = 3600.0   # recovered 429s are counted and summarized at most this often


class _RateNotes:
    """Counts reads that hit HTTP 429 and then succeeded on another host, for a quiet periodic summary."""

    def __init__(self, clock=time.monotonic):
        self._clock, self._lock = clock, threading.Lock()
        self.count, self._since = 0, None

    def recovered(self):
        with self._lock:
            now = self._clock()
            if self._since is None:
                self._since = now
            self.count += 1
            if now - self._since < RATE_SUMMARY_S:
                return
            count, minutes = self.count, (now - self._since) / 60
            self.count, self._since = 0, now
        LOG.info("kalshi reads | %d rate-limited reads recovered on another host in the last %d min", count, minutes)


RATE_NOTES = _RateNotes()


def kalshi_get(path, params=None, timeout=15, *, skip_throttled=False):
    """GET a Kalshi market-data path and return the parsed JSON object.
    Network errors, any non-200 answer (429, 5xx, a CDN refusing this address, ...) and unparsable bodies fall through
    to the next read host; 404 is final and raises NotFound."""
    problems, throttled = [], []   # 429 lines are held until the outcome is known

    def report_throttled():
        for host in throttled:
            LOG.warning("kalshi host failed | %s | HTTP 429 | %s", host, path)
        throttled.clear()

    for base in HOSTS.order(skip_throttled=True) if skip_throttled else HOSTS.order():
        host = urlparse(base).netloc
        try:
            r = _session().get(base + path, params=params, timeout=timeout)
        except requests.RequestException as exc:
            problems.append("%s %s" % (host, type(exc).__name__))
            HOSTS.fail(base)
            LOG.warning("kalshi host failed | %s | %s: %s", host, type(exc).__name__, exc)
            continue
        if r.status_code == 404:
            report_throttled()
            raise NotFound("kalshi_not_found", path)
        if r.status_code != 200:
            problems.append("%s HTTP %d" % (host, r.status_code))
            if r.status_code == 429:
                HOSTS.rate_limit(base, getattr(r, "headers", {}).get("Retry-After"))
                throttled.append(host)
            else:
                HOSTS.fail(base)
                LOG.warning("kalshi host failed | %s | HTTP %d | %s", host, r.status_code, path)
            continue
        try:
            payload = r.json()
        except ValueError:
            problems.append("%s invalid JSON" % host)
            HOSTS.fail(base)
            LOG.warning("kalshi host failed | %s | invalid JSON | %s", host, path)
            continue
        if not isinstance(payload, dict):
            report_throttled()
            raise FeedError("kalshi_format", "%s did not return a JSON object" % path)
        HOSTS.success(base)
        if throttled:
            # rate limits another host answered are routine, so they and the recovery stay out of the normal log;
            # any other failure on this read was already logged as a warning when it happened
            for earlier in throttled:
                LOG.debug("kalshi host failed | %s | HTTP 429 | %s", earlier, path)
            LOG.debug("kalshi host recovered | via=%s | path=%s", host, path)
            RATE_NOTES.recovered()
        elif problems:
            LOG.info("kalshi host recovered | via=%s | path=%s", host, path)
        return payload
    report_throttled()
    if path == "/markets" or path.startswith("/markets/"):
        LOG.warning("kalshi market read failed | path=%s | all hosts failed", path)
    raise FeedError("kalshi_unavailable", "; ".join(problems) or "all read hosts are rate-limited")


# --- Clock ------------------------------------------------------------------------------------------------------

def _coinbase_epoch(timeout):
    data = coinbase_get("/time", timeout=timeout, code="clock_unavailable")
    try:
        return float(data["epoch"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError("clock_unavailable", "unexpected /time payload") from exc


class Clock:
    """UTC now corrected by the measured offset to Coinbase's server clock. The host clock can be off by tens of
    seconds (the dev PC was 44 s slow) and every age and 'seconds since open' below is compared against exchange time."""

    RETRY_AFTER_FAILURE_S = 30.0

    def __init__(self, fetch_epoch=_coinbase_epoch, time_fn=time.time, mono_fn=time.monotonic,
                 resync_s=cfg.CLOCK_RESYNC_S):
        self.offset = 0.0
        self.rtt = None
        self._fetch_epoch = fetch_epoch
        self._time = time_fn
        self._mono = mono_fn
        self._resync_s = resync_s
        self._next_sync = 0.0
        self._lock = threading.Lock()

    def epoch(self):
        return self._time() + self.offset

    def now(self):
        return datetime.fromtimestamp(self.epoch(), timezone.utc)

    def sync(self, samples=3, timeout=3.0):
        """Offset to Coinbase from the lowest-latency of `samples` requests. False if none succeeded."""
        best = None
        for _ in range(samples):
            t0 = self._time()
            try:
                server = self._fetch_epoch(timeout)
            except FeedError:
                break  # a dead endpoint will not answer the next sample either
            t1 = self._time()
            if best is None or t1 - t0 < best[0]:
                best = (t1 - t0, server - (t0 + t1) / 2)
        if best is None:
            self._next_sync = self._mono() + self.RETRY_AFTER_FAILURE_S
            return False
        self.rtt, self.offset = best
        self._next_sync = self._mono() + self._resync_s
        return True

    def sync_if_due(self):
        if self._mono() < self._next_sync or not self._lock.acquire(blocking=False):
            return False
        try:
            return self.sync()
        finally:
            self._lock.release()


CLOCK = Clock()


# --- Coinbase ---------------------------------------------------------------------------------------------------

@dataclass
class Spot:
    """Coinbase BTC-USD last trade. `time` is when that trade happened, so age measures real staleness."""
    price: Decimal
    time: datetime
    fetched_at: datetime
    bid: Decimal = None
    ask: Decimal = None
    latency_ms: float = None

    def age_at(self, when):
        return (when - self.time).total_seconds()


def fetch_spot(timeout=5.0, *, product=cfg.PRODUCT):
    """Latest BTC-USD trade from Coinbase's REST ticker (CDN-cached for about 1 s)."""
    started = time.perf_counter()
    data = coinbase_get("/products/%s/ticker" % product, timeout=timeout, code="spot_unavailable")
    latency = (time.perf_counter() - started) * 1000
    received = CLOCK.now()
    try:
        price = to_decimal(data["price"])
        traded = parse_time(data["time"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError("spot_unavailable", "unexpected ticker payload") from exc
    if price is None or price <= 0:
        raise FeedError("spot_unavailable", "unusable price %r" % (data.get("price"),))
    return Spot(price, traded, received, to_decimal(data.get("bid")), to_decimal(data.get("ask")), latency)


def check_spot(spot, at, max_age=cfg.SPOT_MAX_AGE_S):
    """None when `spot` is fresh enough to trade on at time `at`, else (skip_code, detail)."""
    age = spot.age_at(at)
    if age > max_age:
        return "spot_stale", "last trade %.1fs old (limit %.0fs)" % (age, max_age)
    if age < -cfg.SPOT_FUTURE_TOLERANCE_S:
        return "clock_skew", "last trade stamped %.1fs in the future" % -age
    return None


def _minute_buckets(start, end, timeout):
    params = {"granularity": 60, "start": iso_z(start), "end": iso_z(end)}
    data = coinbase_get("/products/%s/candles" % cfg.PRODUCT, params, timeout, code="candles_unavailable")
    if not isinstance(data, list):
        raise FeedError("candles_unavailable", "unexpected candles payload")
    return data


@dataclass(frozen=True)
class Candle:
    low: Decimal
    high: Decimal
    close: Decimal


def minute_candles(now, minutes, timeout):
    """Fetch at most 300 BTC-USD candles, preserving intraminute highs and lows."""
    minute = now.replace(second=0, microsecond=0)
    start = minute - timedelta(minutes=minutes)
    candles = {}
    for row in _minute_buckets(start, now, timeout):
        try:
            at = datetime.fromtimestamp(row[0], timezone.utc)
            low, high, close = (to_decimal(row[i]) for i in (1, 2, 4))
        except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if (start <= at <= minute and at.second == at.microsecond == 0
                and None not in (low, high, close) and 0 < low <= close <= high):
            candles[at] = Candle(low, high, close)
    if not candles:
        raise FeedError("candles_unavailable", "no usable candle buckets")
    return candles


def minute_closes(timeout=15, now=None, minutes=cfg.CANDLE_MINUTES):
    """{minute_start_utc: close_price} for the last `minutes` one-minute candles, including the one in progress.
    The explicit start/end window matters: without it Coinbase serves a cached response that is 5+ minutes old."""
    now = now or CLOCK.now()
    start = now.replace(second=0, microsecond=0) - timedelta(minutes=minutes)
    end = now + timedelta(minutes=1)
    data = _minute_buckets(start, end, timeout)
    closes = {}
    for c in data:
        try:
            closes[datetime.fromtimestamp(c[0], timezone.utc)] = float(c[4])
        except (IndexError, TypeError, ValueError):
            continue
    if not closes:
        raise FeedError("candles_unavailable", "no candles between %s and %s" % (iso_z(start), iso_z(end)))
    age = (now - max(closes)).total_seconds()
    if age > cfg.CANDLES_MAX_AGE_S:
        raise FeedError("candles_stale", "newest candle starts %.0fs ago (limit %.0fs)" % (age, cfg.CANDLES_MAX_AGE_S))
    return closes


def price_changes(closes, at, spot=None):
    """Dollar change over 5/10/15/30/60 minutes ending at `at`, plus the 60-minute range as % of price.
    `spot` (a number) is the latest price when given; otherwise the newest candle close is used.
    Missing candles give None for that change."""
    now_minute = at.replace(second=0, microsecond=0)
    last = float(spot) if spot is not None else (closes.get(now_minute) or closes.get(now_minute - _m(1)))
    out = []
    for n in (5, 10, 15, 30, 60):
        past = closes.get(now_minute - _m(n))
        out.append(None if last is None or past is None else last - past)
    window = [v for k, v in closes.items() if now_minute - _m(60) <= k <= now_minute]
    rng = None if last is None or len(window) < 30 else (max(window) - min(window)) / last * 100
    return out, rng


def _m(n):
    return timedelta(minutes=n)


# --- Kalshi -----------------------------------------------------------------------------------------------------

def kalshi_markets_page(params, timeout=15):
    """One page of /markets: (markets, next_cursor or None)."""
    data = kalshi_get("/markets", params, timeout)
    return data.get("markets") or [], data.get("cursor") or None


def kalshi_markets(status, limit=100, timeout=15):
    return kalshi_markets_page({"series_ticker": SERIES, "status": status, "limit": limit}, timeout)[0]


def kalshi_market(ticker, timeout=15, *, skip_throttled=False):
    """One market by ticker. Works before it opens (status 'initialized', no strike yet); raises NotFound if unknown."""
    if skip_throttled:
        market = kalshi_get("/markets/%s" % ticker, timeout=timeout, skip_throttled=True).get("market")
    else:
        market = kalshi_get("/markets/%s" % ticker, timeout=timeout).get("market")
    if not isinstance(market, dict):
        raise FeedError("kalshi_format", "no market in /markets/%s response" % ticker)
    return market


def settled_markets(since=None, limit=100, max_pages=15, timeout=15):
    """Settled markets, newest first, paging until a market that closed at or before `since` is reached.
    `since` is the close time of the newest settled market already stored, so a long outage is backfilled instead of
    leaving a permanent gap beyond the newest `limit` markets. Without `since` one page is enough."""
    out, cursor = [], None
    for _ in range(max_pages):
        params = {"series_ticker": SERIES, "status": "settled", "limit": limit}
        if cursor:
            params["cursor"] = cursor
        page, cursor = kalshi_markets_page(params, timeout)
        out.extend(page)
        if not page or not cursor or since is None:
            break
        if min(parse_time(m["close_time"]) for m in page) <= since:
            break
    else:
        LOG.warning("settled markets paging stopped at %d pages; older results are not fetched", max_pages)
    return out


def normalize(m):
    """Kalshi market dict -> row for the markets table. result is 'yes'/'no'/None."""
    return {"ticker": m["ticker"], "open_time": parse_time(m["open_time"]), "close_time": parse_time(m["close_time"]),
            "target_price": m.get("floor_strike"), "result": m.get("result") or None, "status": m.get("status"),
            "expiration_value": to_decimal(m.get("expiration_value")),
            "volume": to_decimal(m.get("volume_fp")), "open_interest": to_decimal(m.get("open_interest_fp"))}


def market_ticker(open_time, *, series=SERIES):
    """Ticker of the market that opens at `open_time`. The event is named for the CLOSE time in US Eastern, e.g.
    KXBTC15M-26DEC241045-45 closes 10:45 ET on Dec 24 2026. Markets exist about 18 h before they open, so the next
    one can be looked up by ticker instead of discovered through the cached market list."""
    from zoneinfo import ZoneInfo
    close = (open_time + timedelta(minutes=cfg.MARKET_MINUTES)).astimezone(ZoneInfo("America/New_York"))
    return "%s-%02d%s%02d%02d%02d-%02d" % (series, close.year % 100, _MONTHS[close.month - 1], close.day,
                                           close.hour, close.minute, close.minute)


def resolve_market(open_time, timeout=5.0, *, series=SERIES):
    """The Kalshi market object that opens at `open_time`, or None. The computed ticker is always verified against the
    market's open_time: /orderbook answers 200 with an empty book even for a ticker that does not exist."""
    def opens_then(market):
        return abs((parse_time(market["open_time"]) - open_time).total_seconds()) < 2

    try:
        ticker = market_ticker(open_time) if series == SERIES else market_ticker(open_time, series=series)
    except Exception as exc:  # e.g. no tz database installed: use the close-time lookup below
        LOG.warning("ticker computation failed | %s: %s", type(exc).__name__, exc)
        ticker = None
    if ticker:
        try:
            market = kalshi_market(ticker, timeout)
            if opens_then(market):
                return market
        except NotFound:
            pass
    close_ts = int((open_time + timedelta(minutes=cfg.MARKET_MINUTES)).timestamp())
    page, _ = kalshi_markets_page({"series_ticker": series, "min_close_ts": close_ts, "max_close_ts": close_ts,
                                   "limit": 5}, timeout)
    return next((m for m in page if opens_then(m)), None)


@dataclass
class Book:
    """Top of a Kalshi order book. Both sides list BIDS: a bid for NO at price p is an offer to sell YES at 1 - p.
    `yes_bids` / `no_bids` are (price, size) pairs in dollars, best (highest) first."""
    ticker: str
    captured_at: datetime  # midpoint of the request on the corrected clock: when the book state existed
    latency_ms: float
    yes_bids: list
    no_bids: list

    @property
    def yes_bid(self):
        return self.yes_bids[0][0] if self.yes_bids else None

    @property
    def yes_bid_size(self):
        return self.yes_bids[0][1] if self.yes_bids else None

    @property
    def yes_ask(self):
        return ONE - self.no_bids[0][0] if self.no_bids else None

    @property
    def yes_ask_size(self):
        return self.no_bids[0][1] if self.no_bids else None

    @property
    def spread(self):
        return None if self.yes_bid is None or self.yes_ask is None else self.yes_ask - self.yes_bid

    def depth(self, n=cfg.BOOK_DEPTH):
        """Top `n` levels per side as plain JSON: {"yes_bids": [[price, size], ...], "no_bids": [...]}."""
        return {"yes_bids": [[float(p), float(s)] for p, s in self.yes_bids[:n]],
                "no_bids": [[float(p), float(s)] for p, s in self.no_bids[:n]]}


def _levels(raw, side):
    levels = []
    for row in raw or []:
        try:
            price, size = to_decimal(row[0]), to_decimal(row[1])
        except (IndexError, TypeError, KeyError):
            price = size = None
        if price is None or size is None:
            raise FeedError("book_format", "bad %s level %r" % (side, row))
        if size > 0:
            levels.append((price, size))
    levels.sort(key=lambda level: level[0], reverse=True)  # the API lists ascending; do not rely on it
    return levels


def parse_orderbook(payload, ticker=None, captured_at=None, latency_ms=None):
    """Kalshi /markets/{ticker}/orderbook payload -> Book. Prices are ascending in the response with the best bid
    last, and yes ask = 1 - best no bid. An empty book (before the open) is valid and has no bid or ask."""
    book = payload.get("orderbook_fp") if isinstance(payload, dict) else None
    if not isinstance(book, dict):
        raise FeedError("book_format", "no orderbook_fp in response")
    return Book(ticker, captured_at or CLOCK.now(), latency_ms,
                _levels(book.get("yes_dollars"), "yes"), _levels(book.get("no_dollars"), "no"))


def fetch_orderbook(ticker, timeout=cfg.CAPTURE_HTTP_TIMEOUT_S, *, skip_throttled=False):
    """Uncached order book (the market object and list are CDN-cached for 5-15 s; the order book is not)."""
    sent = CLOCK.epoch()
    started = time.perf_counter()
    if skip_throttled:
        payload = kalshi_get("/markets/%s/orderbook" % ticker, timeout=timeout, skip_throttled=True)
    else:
        payload = kalshi_get("/markets/%s/orderbook" % ticker, timeout=timeout)
    latency = time.perf_counter() - started
    return parse_orderbook(payload, ticker, datetime.fromtimestamp(sent + latency / 2, timezone.utc), latency * 1000)
