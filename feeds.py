"""Public, read-only data sources: Coinbase 1-minute candles and Kalshi KXBTC15M markets. No API keys, no orders."""
from datetime import datetime, timezone

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"
COINBASE = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
SERIES = "KXBTC15M"
HEADERS = {"User-Agent": "btc-15-bot"}


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def minute_closes(timeout=15):
    """{minute_start_utc: close_price} for the last ~300 one-minute candles."""
    r = requests.get(COINBASE, params={"granularity": 60}, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return {datetime.fromtimestamp(c[0], timezone.utc): float(c[4]) for c in r.json()}


def kalshi_markets(status, limit=100, timeout=15):
    r = requests.get(KALSHI, params={"series_ticker": SERIES, "status": status, "limit": limit},
                     headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json().get("markets", [])


def normalize(m):
    """Kalshi market dict -> row for the markets table. result is 'yes'/'no'/None."""
    return {"ticker": m["ticker"], "open_time": parse_time(m["open_time"]), "close_time": parse_time(m["close_time"]),
            "target_price": m.get("floor_strike"), "result": m.get("result") or None, "status": m.get("status")}


def price_changes(closes, at):
    """Dollar change over 5/10/15/30/60 minutes ending at `at`, plus the 60-minute range as % of price.
    Missing candles give None for that change."""
    now_minute = at.replace(second=0, microsecond=0)
    last = closes.get(now_minute) or closes.get(now_minute - _m(1))
    out = []
    for n in (5, 10, 15, 30, 60):
        past = closes.get(now_minute - _m(n))
        out.append(None if last is None or past is None else last - past)
    window = [v for k, v in closes.items() if now_minute - _m(60) <= k <= now_minute]
    rng = None if last is None or len(window) < 30 else (max(window) - min(window)) / last * 100
    return out, rng


def _m(n):
    from datetime import timedelta
    return timedelta(minutes=n)
