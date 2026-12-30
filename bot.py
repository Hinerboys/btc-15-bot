"""BTC 15 Bot main loop. Records one Mastermind prediction per Kalshi 15-minute market and grades it. Paper only unless
an entry path and live trading are both enabled (see the README's Trading section).

Each prediction is stored with what is needed to measure edge later: the Kalshi order book at decision time, Coinbase
spot and its age, the distance to the strike and the model version (see store.py). A market that gets no prediction is
logged with the reason. The open-time order-book snapshots are taken by capture.py in its own thread, apart from this
20-second cycle.
"""
import hashlib
import json
import logging
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone

import capture
import capture_config as cfg
import entry_filter
import feeds
import live_hook
import scoring
import store
from log_config import configure_logging
from settings_env import Environment

LOG = logging.getLogger("btc15")
DECIDE_AFTER_OPEN = timedelta(seconds=entry_filter.SINGLE_MARK_S)
POLL_SECONDS = 20
MODEL_LABEL = "mastermind-v1"
BOOK_TIMEOUT_S = 5.0
SETTLEMENT_RETRY_S = 60
SETTLEMENT_OPEN_DELAY_S = 20


def model_params():
    """Everything that determines a decision: the scoring constants, when it is made and where the prices come from."""
    params = {name: value for name, value in vars(scoring).items()
              if name.isupper() and isinstance(value, (int, float, str, dict, list, tuple))}
    params["DECIDE_AFTER_OPEN_S"] = DECIDE_AFTER_OPEN.total_seconds()
    params["PRICE_SOURCE"] = "coinbase ticker + 1m candles with explicit start/end"
    return params


def model_version(params=None):
    """Label plus a short hash of the parameters: retuning anything above gives new rows a new version."""
    params = model_params() if params is None else params
    digest = hashlib.sha1(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:8]
    return "%s-%s" % (MODEL_LABEL, digest)


MODEL_VERSION = model_version()


def due(market, now):
    """A market is ready for its prediction between open+1min and close."""
    return market["open_time"] + DECIDE_AFTER_OPEN <= now < market["close_time"]


def predict(market, closes, results, now, spot=None):
    """(decision, reason, features) from the price changes ending at `now`, or None without a 5-minute change.
    `spot` (a feeds.Spot) is the latest price; without it the newest candle close is used. `features` are the model
    inputs that are stored beside the decision."""
    changes, rng = feeds.price_changes(closes, now, None if spot is None else spot.price)
    d300, d600, d900, d1800, d3600 = changes
    if d300 is None:
        return None
    args = (d300, d600, d900, d1800, d3600, results, None, rng, now)
    decision, reason = scoring.decide(*args)
    total, _ = scoring.score(*args)
    return decision, reason, {"score_total": total, "d300": d300, "d600": d600, "d900": d900, "d1800": d1800,
                              "d3600": d3600, "range_pct": rng}


def hand_to_trader(decision):
    """TRADER HOOK - hands the decision to live_hook.on_decision. With TRADE_SIGNAL unset (off) that does nothing: this
    bot then places no orders. live_hook picks the direction, applies its timing guard and calls trader.py, whose
    guards alone decide whether an order is paper or real.

    Called once for every newly saved prediction (UP, DOWN or STAY), after the prediction and its decision snapshot
    are stored, with a dict holding:
      ticker, decision, reason, model_version, decided_at, open_time, close_time, seconds_since_open
      yes_bid, yes_ask, yes_bid_size, yes_ask_size, spread, book_at
          the Kalshi top of book at decision time: prices in dollars (0-1), sizes in contracts, all Decimal; None when
          the book could not be read or a side is empty (yes ask = 1 - best NO bid)
      spot, spot_time, spot_age_s, strike, strike_distance, score_total
          Coinbase BTC-USD last trade (Decimal), when it traded, its age in seconds at decision time, the market's
          strike and spot - strike (None while the strike is unknown), and the Mastermind total
      d300, d600, d900, d1800, d3600, range_pct, volume, open_interest
          the price changes (5/10/15/30/60 minutes, in dollars) and 60-minute range (%) behind the decision, and
          Kalshi's traded volume and open interest for the market
    It runs synchronously inside the 20-second cycle, so it must return quickly. Exceptions are logged and swallowed.
    """
    return live_hook.on_decision(decision)


def skip(conn, markets, code, detail, at):
    """Say why these markets get no prediction this cycle, in the log and in skip_log. Returns how many."""
    for m in markets:
        LOG.warning("skip | %s | %s | %s", m["ticker"], code, detail)
        try:
            store.log_skip(conn, m["ticker"], code, detail, at)
        except Exception as exc:  # the log must not take the cycle down with it
            LOG.warning("skip log write failed | %s | %s: %s", m["ticker"], type(exc).__name__, exc)
    return len(markets)


def save(conn, market, out, spot, book, book_error, at):
    """Store one prediction with its inputs, then its decision snapshot, then call the trader hook.
    False (and nothing else happens) when the market already had a prediction."""
    decision, reason, features = out
    strike = feeds.to_decimal(market["target_price"])
    quote = dict.fromkeys(("yes_bid", "yes_ask", "yes_bid_size", "yes_ask_size", "spread", "book_at"))
    if book is not None:
        quote.update(yes_bid=book.yes_bid, yes_ask=book.yes_ask, yes_bid_size=book.yes_bid_size,
                     yes_ask_size=book.yes_ask_size, spread=book.spread, book_at=book.captured_at)
    extra = dict(features, **quote)
    extra.update(model_version=MODEL_VERSION, seconds_since_open=round((at - market["open_time"]).total_seconds(), 3),
                 spot=spot.price, spot_time=spot.time, spot_age_s=round(spot.age_at(at), 3), strike=strike,
                 strike_distance=None if strike is None else spot.price - strike, volume=market["volume"],
                 open_interest=market["open_interest"])
    if not store.save_prediction(conn, market["ticker"], decision, reason, at, extra):
        return False
    LOG.debug("prediction | ticker=%s | decision=%s | score_total=%s | reason=%s | seconds_since_open=%s",
             market["ticker"], decision, features["score_total"],
             str(reason).replace("\n", " ").replace("|", "/"), extra["seconds_since_open"])
    try:
        snapshot = capture.snapshot_row(market["ticker"], "decision", market["open_time"],
                                        at if book is None else book.captured_at, book, spot, strike, book_error)
        store.save_snapshots(conn, [snapshot])
    except Exception as exc:  # the prediction is saved; only its snapshot is lost
        LOG.warning("decision snapshot failed | %s | %s: %s", market["ticker"], type(exc).__name__, exc)
    try:
        hand_to_trader(dict(extra, ticker=market["ticker"], decision=decision, reason=reason, decided_at=at,
                            open_time=market["open_time"], close_time=market["close_time"]))
    except Exception:
        LOG.exception("trader hook failed | %s", market["ticker"])
    return True


def decide(conn, pending, results, clock):
    """Predict every pending market. Returns (made, skipped)."""
    try:
        closes = feeds.minute_closes()
        spot = feeds.fetch_spot()
    except feeds.FeedError as exc:
        return 0, skip(conn, pending, exc.code, exc.detail or str(exc), clock())
    made = skipped = 0
    for m in pending:
        book = book_error = None
        try:
            book = feeds.fetch_orderbook(m["ticker"], timeout=BOOK_TIMEOUT_S)
        except feeds.FeedError as exc:  # the prediction does not need the book; its quote columns stay empty
            book_error = "book: %s" % exc
            LOG.warning("order book unavailable | %s | %s", m["ticker"], exc)
        at = clock()
        problem = feeds.check_spot(spot, at)
        if problem:
            skipped += skip(conn, [m], problem[0], problem[1], at)
            continue
        out = predict(m, closes, results, at, spot)
        if out is None:
            skipped += skip(conn, [m], "no_price_history", "no 5-minute price change: candles missing", at)
            continue
        if save(conn, m, out, spot, book, book_error, at):
            made += 1
    return made, skipped


class SettlementRefresh:
    """Keep settled-list reads out of idle cycles and the startup/open capture burst."""

    def __init__(self, defer_first=True):
        self.first = defer_first
        self.next_attempt = None
        self.future = None

    def due(self, now, latest, pending):
        seconds = cfg.MARKET_MINUTES * 60
        boundary = datetime.fromtimestamp(int(now.timestamp()) // seconds * seconds, timezone.utc)
        first, self.first = self.first, False
        if latest is not None and latest >= boundary:
            return False
        # Never put a settled-list request in front of a pending decision.
        if pending:
            return False
        if first or now < boundary + timedelta(seconds=SETTLEMENT_OPEN_DELAY_S):
            return False
        return self.next_attempt is None or now >= self.next_attempt

    def attempted(self, now):
        self.next_attempt = now + timedelta(seconds=SETTLEMENT_RETRY_S)

    def collect(self):
        if self.future is None or not self.future.done():
            return None
        future, self.future = self.future, None
        return future.result()

    def start(self, since, now):
        self.attempted(now)
        self.future = _submit_settled(since)


def _submit_settled(since):
    """Fetch without holding the prediction/housekeeping thread or sharing its database connection."""
    future = Future()

    def fetch():
        try:
            future.set_result(feeds.settled_markets(since=since))
        except Exception as exc:
            future.set_exception(exc)

    threading.Thread(target=fetch, name="settled-markets", daemon=True).start()
    return future


_SETTLEMENT = SettlementRefresh()


def cycle(conn, now=None, settlement=None):
    """One pass of the bot, then the trader's housekeeping, which runs even when the pass fails: orders already on
    Kalshi must still be cancelled and reconciled whatever TRADE_SIGNAL says and however the predictions are doing."""
    try:
        predict_and_grade(conn, now, settlement)
    finally:
        live_hook.manage()


def predict_and_grade(conn, now=None, settlement=None):
    if now is None:
        feeds.CLOCK.sync_if_due()
        clock = feeds.CLOCK.now
        now = clock()
    else:  # a fixed time, for tests
        def clock():
            return now
    markets = [feeds.normalize(m) for m in feeds.kalshi_markets("open")]
    rules = entry_filter.settings()
    if rules.mode in ("on", "shadow") and live_hook.entry_mode() == "single" and live_hook.settings()[0] != "off":
        for market in markets:
            if market["status"] in ("active", "open") and market["open_time"] <= now < market["close_time"]:
                entry_filter.prepare(market["open_time"], entry_filter.SINGLE_MARK_S, rules)
    due_markets = [m for m in markets if m["status"] in ("active", "open") and due(m, now)]
    done = store.predicted_tickers(conn, [m["ticker"] for m in due_markets])
    pending = [m for m in due_markets if m["ticker"] not in done]
    settlement = settlement or _SETTLEMENT
    try:
        settled = settlement.collect()
        if settled is not None:
            markets += [feeds.normalize(m) for m in settled]
    except Exception as exc:  # grading can wait for the next cycle; a prediction cannot
        LOG.warning("settled markets unavailable, grading postponed | %s: %s", type(exc).__name__, exc)
    store.upsert_markets(conn, markets, now)
    try:
        since = store.latest_settled_close(conn)
        if settlement.future is None and settlement.due(now, since, pending):
            settlement.start(since, now)
    except Exception as exc:
        LOG.warning("settled markets unavailable, grading postponed | %s: %s", type(exc).__name__, exc)
    graded = store.grade(conn)
    results = store.recent_results(conn)
    made, skipped = decide(conn, pending, results, clock) if pending else (0, 0)
    wins, graded_total, stays = store.record(conn)
    conn.commit()  # leave no transaction open while sleeping: an idle one would hold locks and block schema changes
    window = timedelta(seconds=15)
    in_window = any(m["status"] in ("active", "open") and m["open_time"] <= now < m["close_time"] and
                    m["open_time"] + DECIDE_AFTER_OPEN - window <= now <= m["open_time"] + DECIDE_AFTER_OPEN + window
                    for m in markets)
    LOG.log(logging.INFO if in_window or made or skipped or graded else logging.DEBUG,
            "cycle | predictions made %d | skipped %d | newly graded %d", made, skipped, graded)
    LOG.debug("cycle | predictions made %d | skipped %d | newly graded %d | record %d/%d | stays %d",
             made, skipped, graded, wins, graded_total, stays)


def _recover(conn):
    """After a failed cycle: a usable connection, or None so the next cycle reconnects (inside its own try)."""
    if conn is not None:
        try:
            conn.rollback()
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
    return None


def main():
    configure_logging()
    Environment().validate(LOG)
    conn = store.connect()
    store.init(conn)
    store.register_model_version(conn, MODEL_VERSION, MODEL_LABEL, model_params())
    if feeds.CLOCK.sync():
        LOG.info("clock | offset to Coinbase %+.2fs (round trip %.0f ms) | model %s",
                 feeds.CLOCK.offset, feeds.CLOCK.rtt * 1000, MODEL_VERSION)
    else:
        LOG.warning("clock | Coinbase /time unreachable, using the host clock | model %s", MODEL_VERSION)
    if cfg.CAPTURE_ENABLED:
        try:
            capture.start()
        except Exception:
            LOG.exception("snapshot capture could not start; predictions continue without it")
    elif live_hook.entry_mode() == "scan":
        LOG.error("trade hook | BTC_ENTRY_MODE=scan requires BTC_CAPTURE_ENABLED; opening entry disabled")
    if not cfg.CAPTURE_ENABLED and Environment().get("BTC_LATE_MODE", "off").strip().lower() in ("shadow", "on"):
        LOG.error("capture | late entry requires BTC_CAPTURE_ENABLED; late entry inactive")
    live_hook.startup()
    settlement = SettlementRefresh()
    while True:
        try:
            if conn is None:
                conn = store.connect()
            cycle(conn, settlement=settlement)
        except Exception as exc:  # keep running through network or API hiccups
            LOG.warning("cycle failed | %s: %s", type(exc).__name__, exc)
            conn = _recover(conn)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
