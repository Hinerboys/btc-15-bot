import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime

import requests

import feeds

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com"
READ_TIMEOUT = 2.5
DEFAULT_SERIES = ("KXETH15M", "KXSOL15M", "KXXRP15M")
PRODUCTS: dict[str, str | None] = {
    "KXETH15M": "ETH-USD", "KXSOL15M": "SOL-USD", "KXXRP15M": "XRP-USD",
    "KXDOGE15M": "DOGE-USD", "KXADA15M": "ADA-USD", "KXBCH15M": "BCH-USD",
    "KXZEC15M": "ZEC-USD", "KXBNB15M": "BNB-USD", "KXHYPE15M": "HYPE-USD",
    "KXTON15M": "TON-USD", "KXNEAR15M": "NEAR-USD",
}
FINAL = {"finalized", "settled"}


class ReadBudget:
    def __init__(self, base, gap, session, monotonic=time.monotonic, wall=time.time):
        self.base, self.gap, self.session = base, gap, session
        self.monotonic, self.wall = monotonic, wall
        self.next_at = self.cooldown_until = 0.0
        self.throttles = self.failure_streak = 0

    def ready(self):
        return self.monotonic() >= max(self.next_at, self.cooldown_until)

    def get(self, path, params=None):
        if not self.ready():
            raise RuntimeError("request attempted outside read budget")
        self.next_at = self.monotonic() + self.gap
        try:
            response = self.session.get(self.base + path, params=params, timeout=READ_TIMEOUT, allow_redirects=False)
            if response.status_code == 429:
                delay = retry_after(response.headers.get("Retry-After"), self.wall())
                backoff = min(900, 60 * 2 ** min(self.failure_streak, 4))
                self.cooldown_until = self.monotonic() + max(backoff, delay)
                self.failure_streak += 1
                self.throttles += 1
                raise feeds.FeedError("rate_limited", self.base)
            if response.status_code == 404:
                raise feeds.FeedError("not_found", path)
            if response.status_code != 200:
                raise feeds.FeedError("http_error", f"HTTP {response.status_code}")
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise feeds.FeedError("read_error", type(exc).__name__) from exc
        if not isinstance(data, dict):
            raise feeds.FeedError("read_format", "expected a JSON object")
        self.failure_streak = 0
        return data


def retry_after(value, now):
    if not value:
        return 0
    try:
        delay = float(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
            delay = stamp.timestamp() - now if stamp.tzinfo is not None else 0
        except (ValueError, TypeError, OverflowError, OSError):
            return 0
    return max(0, delay) if math.isfinite(delay) else 0


@dataclass(frozen=True)
class Market:
    series: str
    ticker: str
    opened: datetime
    closed: datetime
    strike: Decimal | None
    status: str | None
    result: str | None
    expiration: Decimal | None
    rules_primary: str | None
    rules_secondary: str | None
    seen: datetime

    @property
    def graded(self):
        return self.status in FINAL and self.result in {"yes", "no", "void", "scalar"}


def parse_market(raw, series, seen):
    try:
        ticker = raw["ticker"]
        opened, closed = feeds.parse_time(raw["open_time"]), feeds.parse_time(raw["close_time"])
        if not ticker.startswith(series + "-") or closed <= opened:
            raise ValueError("unexpected series or market times")
        return Market(series, ticker, opened, closed, feeds.to_decimal(raw.get("floor_strike")),
                      raw.get("status"), raw.get("result") or None, feeds.to_decimal(raw.get("expiration_value")),
                      raw.get("rules_primary") or None, raw.get("rules_secondary") or None, seen)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise feeds.FeedError("market_format", str(exc)) from exc


def discover(reader, series, now):
    ts = int(now.timestamp())
    data = reader.get("/markets", {"series_ticker": series, "min_close_ts": ts,
                                   "max_close_ts": ts + 1020, "limit": 20})
    rows = data.get("markets")
    if not isinstance(rows, list) or data.get("cursor"):
        raise feeds.FeedError("market_format", "expected a single page of nearby markets")
    return [parse_market(row, series, now) for row in rows]


def market_detail(reader, series, ticker, clock):
    row = parse_market(reader.get(f"/markets/{ticker}").get("market"), series, clock.now())
    if row.ticker != ticker:
        raise feeds.FeedError("market_format", "ticker mismatch")
    return row


def book_at(reader, ticker, clock, monotonic=time.monotonic):
    sent, started = clock.epoch(), monotonic()
    payload = reader.get(f"/markets/{ticker}/orderbook", {"depth": 5})
    elapsed = monotonic() - started
    midpoint = datetime.fromtimestamp(sent + elapsed / 2, timezone.utc)
    return feeds.parse_orderbook(payload, ticker, midpoint, elapsed * 1000)


def coinbase_epoch(reader):
    if not reader.ready():
        raise feeds.FeedError("clock_unavailable", "Coinbase on cooldown")
    try:
        epoch = float(reader.get("/time")["epoch"])
        if not math.isfinite(epoch) or epoch <= 0:
            raise ValueError("invalid epoch")
        return epoch
    except (KeyError, TypeError, ValueError) as exc:
        raise feeds.FeedError("clock_unavailable", "invalid /time payload") from exc


def spot_at(reader, product):
    data = reader.get(f"/products/{product}/ticker")
    try:
        price = feeds.to_decimal(data["price"])
        if price is None or price <= 0:
            raise ValueError("invalid spot price")
        return price, feeds.parse_time(data["time"])
    except (KeyError, TypeError, ValueError) as exc:
        raise feeds.FeedError("spot_format", "invalid Coinbase ticker") from exc
