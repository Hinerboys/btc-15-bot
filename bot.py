"""BTC 15 Bot main loop. Paper only: records one Mastermind prediction per Kalshi 15-minute market and grades it."""
import logging
import time
from datetime import datetime, timedelta, timezone

import feeds
import scoring
import store

LOG = logging.getLogger("btc15")
DECIDE_AFTER_OPEN = timedelta(minutes=1)  # predict this long after a market opens
POLL_SECONDS = 20


def due(market, now):
    """A market is ready for its prediction between open+1min and close."""
    return market["open_time"] + DECIDE_AFTER_OPEN <= now < market["close_time"]


def predict(market, closes, results, now):
    changes, rng = feeds.price_changes(closes, now)
    d300, d600, d900, d1800, d3600 = changes
    if d300 is None:
        return None
    return scoring.decide(d300, d600, d900, d1800, d3600, results, None, rng, now)


def cycle(conn, now=None):
    now = now or datetime.now(timezone.utc)
    markets = [feeds.normalize(m) for m in feeds.kalshi_markets("open") + feeds.kalshi_markets("settled")]
    for m in markets:
        store.upsert_market(conn, m)
    graded = store.grade(conn)
    closes = feeds.minute_closes()
    results = store.recent_results(conn)
    made = 0
    for m in markets:
        if m["status"] in ("active", "open") and due(m, now):
            out = predict(m, closes, results, now)
            if out:
                store.save_prediction(conn, m["ticker"], out[0], out[1], now)
                made += 1
    wins, graded_total, stays = store.record(conn)
    LOG.info("cycle | predictions checked %d | newly graded %d | record %d/%d | stays %d",
             made, graded, wins, graded_total, stays)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    conn = store.connect()
    store.init(conn)
    while True:
        try:
            cycle(conn)
        except Exception as exc:  # keep running through network or API hiccups
            LOG.warning("cycle failed | %s: %s", type(exc).__name__, exc)
            try:
                conn.rollback()
            except Exception:
                conn = store.connect()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
