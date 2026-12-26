"""Resumable, unauthenticated public history collector (Python standard library)."""
import argparse
import hashlib
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

KALSHI = "https://external-api-read.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com"
SERIES = "KXBTC15M"
# Kalshi quote candles are saved for the first five minutes after each open.
QUOTE_WINDOW_SECONDS = 300


def timestamp(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS markets(
          ticker TEXT PRIMARY KEY, open_ts INTEGER NOT NULL, close_ts INTEGER NOT NULL,
          strike REAL, expiration_value REAL, result TEXT NOT NULL,
          settlement_ts INTEGER, source TEXT NOT NULL, raw TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS candles(
          ts INTEGER PRIMARY KEY, low REAL, high REAL, open REAL, close REAL, volume REAL);
        CREATE TABLE IF NOT EXISTS quotes(
          ticker TEXT, end_ts INTEGER, yes_bid REAL, yes_ask REAL, raw TEXT,
          PRIMARY KEY(ticker,end_ts));
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    return db


class PublicClient:
    def __init__(self, cache, delay=2.0, retries=5, before=30, after=210, store=None):
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.delay = delay
        self.retries = retries
        self.last_request = 0.0
        if delay < .5 or before < 0 or after < 0 or before + after >= 900:
            raise ValueError("Unsafe throttle or invalid market-open blackout")
        self.before = before
        self.after = after
        self.store = store

    def wait_for_safe_request(self):
        time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
        while True:
            phase = time.time() % 900
            if phase < self.after:
                wait = self.after - phase
            elif self.before and phase >= 900 - self.before:
                wait = 900 - phase + self.after
            else:
                break
            logging.info("Pausing public requests around market open for %.1fs", wait)
            time.sleep(wait)
        self.last_request = time.monotonic()

    def get(self, base, path, params=None, refresh=False):
        url = base + path + ("?" + urlencode(sorted(params.items())) if params else "")
        key = hashlib.sha256(url.encode()).hexdigest()
        file = self.cache / (key + ".json")
        if file.exists() and not refresh:
            return json.loads(file.read_text())["payload"]
        if self.store and not refresh:
            cached = self.store.get_response(key)
            if cached is not None:
                return cached
        for attempt in range(self.retries):
            self.wait_for_safe_request()
            try:
                with urlopen(Request(url, headers={"User-Agent": "btc15-public-research/1"}),
                             timeout=40) as response:
                    payload = json.load(response)
                temporary = file.with_suffix(".tmp")
                temporary.write_text(json.dumps({"url": url, "fetched_at": iso(time.time()),
                                                 "payload": payload}))
                temporary.replace(file)
                if self.store:
                    self.store.put_response(key, url, payload)
                return payload
            except HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504):
                    raise
                logging.warning("HTTP %s: %s (attempt %s)", exc.code, url, attempt + 1)
                retry_after = exc.headers.get("Retry-After", "")
                pause = 2 ** attempt
                if retry_after.isdigit():
                    pause = max(pause, float(retry_after))
                elif retry_after:
                    pause = max(pause, parsedate_to_datetime(retry_after).timestamp()-time.time())
            except (URLError, TimeoutError) as exc:
                logging.warning("Network error: %s (%s; attempt %s)", exc, url, attempt + 1)
                pause = 2 ** attempt
            if attempt + 1 == self.retries:
                raise RuntimeError(f"Public endpoint failed after retries: {url}")
            time.sleep(pause)
        raise RuntimeError("No request attempts configured")


def state(db, key):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(db, key, value):
    db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, value))


def publish_rows(client, table, rows):
    store = getattr(client, "store", None)
    if store and rows:
        store.save_history_rows(table, rows)


def market_history(db, client, base, archive=False, refresh=False):
    path = "/historical/markets" if archive else "/markets"
    key = "markets:" + path
    cursor = state(db, key)
    if refresh and cursor == "DONE":
        cursor = None
    elif cursor == "DONE":
        return
    while True:
        params = {"series_ticker": SERIES, "limit": 1000}
        if not archive:
            params["status"] = "settled"
        if cursor:
            params["cursor"] = cursor
        payload = client.get(base, path, params, refresh=refresh)
        markets = payload["markets"]
        with db:
            tickers = []
            for m in markets:
                if m.get("result") not in ("yes", "no"):
                    continue
                if not m["ticker"].startswith(SERIES + "-"):
                    raise ValueError("Endpoint returned a different market series")
                db.execute("INSERT OR REPLACE INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
                           (m["ticker"], timestamp(m["open_time"]), timestamp(m["close_time"]),
                            m.get("floor_strike"), m.get("expiration_value"), m["result"],
                            timestamp(m.get("settlement_ts") or m.get("settlement_time")),
                            path, json.dumps(m)))
                tickers.append(m["ticker"])
            publish_rows(client, "markets", [
                dict(db.execute("SELECT * FROM markets WHERE ticker=?", (ticker,)).fetchone())
                for ticker in tickers])
            next_cursor = payload.get("cursor")
            if next_cursor and next_cursor == cursor:
                raise ValueError("Market pagination cursor did not advance")
            set_state(db, key, next_cursor or "DONE")
        logging.debug("%s: %s rows, next=%s", path, len(markets), bool(next_cursor))
        if not next_cursor:
            break
        cursor = next_cursor


def coinbase_history(db, client):
    span = db.execute("SELECT MIN(open_ts),MAX(close_ts) FROM markets").fetchone()
    if span[0] is None:
        raise ValueError("No settled markets collected; cannot infer Coinbase span")
    # Include warmup for 24h extrema and momentum; request at most 299 minutes per chunk.
    start = (span[0] - 86400) // 60 * 60
    end = (span[1] // 60 + 1) * 60
    for left in range(start, end, 299 * 60):
        right = min(left + 299 * 60, end)
        key = f"coinbase:{left}:{right}"
        if state(db, key) == "DONE":
            continue
        rows = client.get(COINBASE, "/products/BTC-USD/candles",
                          {"granularity": 60, "start": iso(left), "end": iso(right)})
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"Empty/invalid Coinbase candles for {iso(left)}; retry later")
        in_range = [row for row in rows if len(row) == 6 and left <= row[0] < right]
        if not in_range:
            raise ValueError(f"No Coinbase candles inside requested interval {iso(left)}")
        if len(in_range) != (right-left)//60:
            logging.warning("Coinbase gap in %s: %s/%s minutes", iso(left),
                            len(in_range), (right-left)//60)
        with db:
            for row in rows:
                if len(row) != 6:
                    raise ValueError("Unexpected Coinbase candle shape")
                if left <= row[0] < right:
                    db.execute("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?)", row)
            publish_rows(client, "candles", [
                dict(row) for row in db.execute("SELECT * FROM candles WHERE ts>=? AND ts<?",
                                                (left, right))])
            set_state(db, key, "DONE")
        logging.debug("Coinbase through %s", iso(right))


def quote_price(values):
    """Closing price in dollars. Kalshi sends close_dollars, a decimal dollar string such as
    "0.4000" in close, or legacy integer cents in close."""
    values = values or {}
    if values.get("close_dollars") is not None:
        return float(values["close_dollars"])
    value = values.get("close")
    if value is None:
        return None
    if isinstance(value, str):
        return float(value) if "." in value else float(value) / 100
    if isinstance(value, float) and not value.is_integer():
        return value
    return float(value) / 100


def quote_prices(candle):
    """(yes_bid, yes_ask) in dollars from one raw Kalshi candlestick (dict or JSON string)."""
    if isinstance(candle, str):
        candle = json.loads(candle) if candle else {}
    candle = candle or {}
    return quote_price(candle.get("yes_bid")), quote_price(candle.get("yes_ask"))


def repair_quotes(db):
    """Rewrite stored quote prices from their raw candles; returns rows changed. No HTTP."""
    changed = []
    for ticker, end_ts, bid, ask, raw in db.execute(
            "SELECT ticker, end_ts, yes_bid, yes_ask, raw FROM quotes"):
        new_bid, new_ask = quote_prices(raw)
        if new_bid is not None and new_ask is not None and (new_bid, new_ask) != (bid, ask):
            changed.append((new_bid, new_ask, ticker, end_ts))
    if changed:
        with db:
            db.executemany("UPDATE quotes SET yes_bid=?, yes_ask=? WHERE ticker=? AND end_ts=?",
                           changed)
        logging.warning("QUOTES REPAIRED: %s stored prices re-derived from raw candles", len(changed))
    return len(changed)


def quotes_history(db, client, base, retry_missing=False):
    markets = db.execute("SELECT * FROM markets ORDER BY open_ts").fetchall()
    logging.info("QUOTES START: markets=%s window=+%ss (cached responses are not re-requested)",
                 len(markets), QUOTE_WINDOW_SECONDS)
    unavailable = 0
    for index, m in enumerate(markets):
        if index % 500 == 0:
            logging.info("QUOTES PROGRESS: %s/%s markets", index, len(markets))
        # Versioned key: markets finished with the old 180-second window are fetched again.
        key = f"quote{QUOTE_WINDOW_SECONDS}:" + m["ticker"]
        previous = state(db, key)
        if previous is None and state(db, "quote:" + m["ticker"]) == "UNAVAILABLE":
            previous = "UNAVAILABLE"
        if previous == "DONE" or (previous == "UNAVAILABLE" and not retry_missing):
            continue
        path = (f"/historical/markets/{m['ticker']}/candlesticks"
                if m["source"].startswith("/historical")
                else f"/series/{SERIES}/markets/{m['ticker']}/candlesticks")
        try:
            payload = client.get(base, path, {"start_ts": m["open_ts"],
                                            "end_ts": m["open_ts"] + QUOTE_WINDOW_SECONDS,
                                            "period_interval": 1})
        except HTTPError as exc:
            if exc.code not in (404, 410):
                raise
            logging.warning("Opening candles unavailable for %s: HTTP %s", m["ticker"], exc.code)
            unavailable += 1
            with db:
                set_state(db, key, "UNAVAILABLE")
            continue
        candles = payload["candlesticks"]
        with db:
            for c in candles:
                bid, ask = quote_prices(c)
                db.execute("INSERT OR REPLACE INTO quotes VALUES (?,?,?,?,?)",
                           (m["ticker"], c["end_period_ts"], bid, ask, json.dumps(c)))
            publish_rows(client, "quotes", [dict(row) for row in db.execute(
                "SELECT * FROM quotes WHERE ticker=?", (m["ticker"],))])
            set_state(db, key, "DONE" if candles else "UNAVAILABLE")
    if unavailable:
        logging.warning("Opening candles unavailable (HTTP 404/410) for %s markets this pass",
                        unavailable)
    logging.info("QUOTES COMPLETE: %s markets", len(markets))


def collect(db, client, base=KALSHI, refresh=False, skip_quotes=False, retry_missing=False):
    market_history(db, client, base, refresh=refresh)
    # Archive API is separate from the rolling live API. Missing archive is explicit, not success.
    try:
        market_history(db, client, base, archive=True, refresh=refresh)
    except HTTPError as exc:
        if exc.code not in (404, 410):
            raise
        logging.warning("Historical markets API unavailable (HTTP %s); live history only", exc.code)
        with db:
            set_state(db, "archive_availability", f"HTTP {exc.code}")
    coinbase_history(db, client)
    if not skip_quotes:
        quotes_history(db, client, base, retry_missing)
    return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("markets", "candles", "quotes")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("research/data"))
    parser.add_argument("--kalshi-base", choices=[KALSHI, "https://api.elections.kalshi.com/trade-api/v2"],
                        default=KALSHI)
    parser.add_argument("--delay", type=float, default=float(os.getenv("RESEARCH_MIN_REQUEST_SECONDS", "2")))
    parser.add_argument("--refresh-markets", action="store_true")
    parser.add_argument("--skip-quotes", action="store_true")
    parser.add_argument("--retry-missing-quotes", action="store_true")
    args = parser.parse_args()
    if args.delay < 0.5:
        parser.error("Use a request delay of at least 0.5 seconds")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    db = connect(args.data / "history.sqlite")
    client = PublicClient(args.data / "cache", args.delay,
                          before=int(os.getenv("RESEARCH_PAUSE_BEFORE_SECONDS", "30")),
                          after=int(os.getenv("RESEARCH_PAUSE_AFTER_SECONDS", "210")))
    counts = collect(db, client, args.kalshi_base, args.refresh_markets,
                     args.skip_quotes, args.retry_missing_quotes)
    logging.info("Stored %s", counts)
    db.close()


if __name__ == "__main__":
    main()
