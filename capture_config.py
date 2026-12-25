"""Endpoints and tunables for the data-capture side. Everything here is public and read-only; no credentials.

Kalshi order placement uses a different host (https://external-api.kalshi.com/trade-api/v2) and belongs to the trading module.
"""
import os


def _bases(name, default):
    items = tuple(p.strip().rstrip("/") for p in os.getenv(name, "").split(",") if p.strip())
    return items or default


def _flag(name, default=True):
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


SERIES = "KXBTC15M"
MARKET_MINUTES = 15
USER_AGENT = "btc-15-bot"

# Kalshi market-data reads. The first base is preferred; the others are fallbacks tried in order.
# Override with KALSHI_READ_BASES (comma separated) without a code change.
KALSHI_READ_BASES = _bases("KALSHI_READ_BASES", (
    "https://external-api-read.kalshi.com/trade-api/v2",
    "https://api.elections.kalshi.com/trade-api/v2",  # legacy read host, still served
))
HOST_COOLOFF_S = 60.0  # a host that just failed is tried last for this long

COINBASE_BASE = "https://api.exchange.coinbase.com"
PRODUCT = "BTC-USD"

# Price freshness. The decision price must be at most SPOT_MAX_AGE_S old or the market is skipped (and logged).
SPOT_MAX_AGE_S = 15.0
SPOT_FUTURE_TOLERANCE_S = 5.0  # a spot stamped this far ahead of our clock means a clock or feed problem
CANDLE_MINUTES = 70  # 1-minute candles requested per call: 60-minute windows plus slack
CANDLES_MAX_AGE_S = 180.0  # newest candle (start time) must be at least this recent
CLOCK_RESYNC_S = 300.0

# Order-book levels kept per side (best first).
BOOK_DEPTH = 5

# Open-time snapshots (capture.py). Seconds are relative to the market open.
CAPTURE_ENABLED = _flag("CAPTURE_ENABLED")
CAPTURE_PRE_OPEN_S = 5.0
CAPTURE_POST_OPEN_S = 120.0
CAPTURE_INTERVAL_S = 1.0
CAPTURE_BURST_INTERVAL_S = 0.25  # faster polling right around the open, where the price moves most
CAPTURE_BURST_START_S = -1.0
CAPTURE_BURST_END_S = 3.0
# Path snapshots: after the open window, a slower poll until just before the close (table path_snapshots), so entry
# times later than the first two minutes can be judged on real data. 0 or off turns it off (CAPTURE_PATH_ENABLED).
CAPTURE_PATH_ENABLED = _flag("CAPTURE_PATH_ENABLED")
CAPTURE_PATH_END_S = 885.0
CAPTURE_PATH_INTERVAL_S = 15.0
CAPTURE_RESOLVE_LEAD_S = 30.0  # verify the next market exists this long before its window starts
CAPTURE_SPOT_EVERY_S = 1.0
CAPTURE_STRIKE_START_S = 0.5  # start polling the market object for the strike this long after the open
CAPTURE_STRIKE_EVERY_S = 2.0  # market-object polls (CDN cached) until the strike shows
CAPTURE_HTTP_TIMEOUT_S = 2.5
CAPTURE_FLUSH_ROWS = 5  # rows are written in small batches so a slow database never delays a poll for long
CAPTURE_FLUSH_S = 3.0
CAPTURE_BUFFER_MAX = 3000  # rows kept in memory while the database is unreachable (about 20 windows)
CAPTURE_DB_RETRY_S = 10.0
