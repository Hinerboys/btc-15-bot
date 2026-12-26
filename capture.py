"""Open-time snapshots: for every Kalshi KXBTC15M market, record the order-book top, Coinbase spot and the distance to
the strike about once a second, from a few seconds before the open to two minutes after it.

This runs in its own thread, apart from the 20-second predict/grade cycle in bot.py, with its own HTTP sessions and its
own database connection. Nothing here places orders.
"""
import logging
import math
import threading
from collections import deque
from datetime import datetime, timezone

import capture_config as cfg
import feeds
import store

LOG = logging.getLogger("btc15.capture")


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


def window_for(now, pre=cfg.CAPTURE_PRE_OPEN_S, post=cfg.CAPTURE_POST_OPEN_S):
    """(opened, start, end) in epoch seconds for the first snapshot window that has not finished at `now`.
    Markets open on the 15-minute UTC grid; the window runs from `pre` before the open to `post` after it."""
    step = cfg.MARKET_MINUTES * 60
    opened = (math.floor((now - post) / step) + 1) * step
    return opened, opened - pre, opened + post


def interval_after(seconds_from_open):
    """Gap before the next poll: fast around the open, where the book and the price move most, then once a second."""
    if cfg.CAPTURE_BURST_START_S <= seconds_from_open < cfg.CAPTURE_BURST_END_S:
        return cfg.CAPTURE_BURST_INTERVAL_S
    return cfg.CAPTURE_INTERVAL_S


def snapshot_row(ticker, kind, opened, captured_at, book=None, spot=None, strike=None, error=None):
    """One row for the snapshots table. `opened` and `captured_at` are datetimes; `strike` is a Decimal or None.
    Spot age and strike distance are measured at `captured_at` (when the book existed), so every row stands alone.
    A missing book or spot leaves its columns NULL; strike_known says whether the strike was visible at that moment."""
    row = {"ticker": ticker, "kind": kind, "captured_at": captured_at,
           "seconds_from_open": round((captured_at - opened).total_seconds(), 3),
           "strike": strike, "strike_known": strike is not None, "error": error}
    if book is not None:
        row.update(yes_bid=book.yes_bid, yes_bid_size=book.yes_bid_size, yes_ask=book.yes_ask,
                   yes_ask_size=book.yes_ask_size, spread=book.spread, depth=book.depth(),
                   book_ms=round(book.latency_ms, 1) if book.latency_ms is not None else None)
    if spot is not None:
        row.update(spot=spot.price, spot_time=spot.time, spot_age_s=round(spot.age_at(captured_at), 3),
                   strike_distance=None if strike is None else spot.price - strike)
    return row


class _Window:
    """What the loop knows about the market it is currently capturing (all times are epoch seconds)."""

    def __init__(self, ticker, opened, start, end, strike):
        self.ticker, self.opened, self.start, self.end, self.strike = ticker, opened, start, end, strike
        self.spot = None
        self.next_spot = 0.0
        self.next_strike = 0.0
        self.rows = 0
        self.book_errors = 0
        self.first_book_s = None
        self.strike_seen_s = None


class Capture:
    """Polls one market after another. Every dependency is injectable so tests can drive it with a fake clock."""

    def __init__(self, clock=feeds.CLOCK, sleep=None, resolve=feeds.resolve_market, fetch_book=feeds.fetch_orderbook,
                 fetch_spot=feeds.fetch_spot, fetch_market=feeds.kalshi_market, db=store, path=False):
        self.clock = clock
        self.path = path  # also poll slowly from the end of the open window to just before the close
        self._stop = threading.Event()
        self.sleep = sleep or self._stop.wait
        self.resolve, self.fetch_book, self.fetch_spot, self.fetch_market, self.db = (
            resolve, fetch_book, fetch_spot, fetch_market, db)
        self._conn = None
        self._buffer = deque(maxlen=cfg.CAPTURE_BUFFER_MAX)
        self._path_buffer = deque(maxlen=cfg.CAPTURE_BUFFER_MAX)
        self._last_flush = 0.0
        self._retry_at = 0.0

    def stop(self):
        self._stop.set()

    def run_forever(self):
        floor = 0.0
        while not self._stop.is_set():
            try:
                self.clock.sync_if_due()
                opened, _, end = window_for(max(self.clock.epoch(), floor))
                floor = end
                self.run_window(opened)
            except Exception:  # never let the thread die: the next market is 15 minutes away
                LOG.exception("capture window failed")
                self._wait_until(self.clock.epoch() + 1.0)

    def run_window(self, opened):
        """Capture one market. `opened` is its open time in epoch seconds."""
        start, end = opened - cfg.CAPTURE_PRE_OPEN_S, opened + cfg.CAPTURE_POST_OPEN_S
        if not self._wait_until(start - cfg.CAPTURE_RESOLVE_LEAD_S):
            return
        market = self._resolve(opened, end)
        if market is None:
            return
        st = _Window(market["ticker"], opened, start, end, feeds.to_decimal(market.get("floor_strike")))
        try:
            self._db_call(lambda conn: None)  # connect now, not in the middle of the burst around the open
        except Exception as exc:
            self._drop_conn()
            LOG.warning("capture database not reachable yet | %s: %s", type(exc).__name__, exc)
        try:
            self._tick_loop(st)
            if self.path:
                self._tick_loop(st, st.end, st.opened + cfg.CAPTURE_PATH_END_S, "path")
        finally:
            self._finish(st)

    def _resolve(self, opened, end):
        """The market that opens at `opened`, verified to exist. Retries until the window is over, then logs a skip."""
        detail = "no market opens at %s" % utc(opened).isoformat()
        while self.clock.epoch() < end:
            try:
                market = self.resolve(utc(opened))
                if market is not None:
                    return market
            except feeds.FeedError as exc:
                detail = str(exc)
            if not self._wait_until(self.clock.epoch() + 2.0):
                return None
        try:
            ticker = feeds.market_ticker(utc(opened))
        except Exception:
            ticker = "%s@%s" % (cfg.SERIES, utc(opened).strftime("%Y%m%dT%H%MZ"))
        LOG.warning("capture skipped | %s | snapshot_unresolved | %s", ticker, detail)
        try:
            self._db_call(self.db.log_skip, ticker, "snapshot_unresolved", detail, utc(self.clock.epoch()))
        except Exception as exc:
            self._drop_conn()
            LOG.warning("skip log write failed | %s: %s", type(exc).__name__, exc)
        return None

    def _tick_loop(self, st, start=None, end=None, kind="open"):
        def gap(t):
            return cfg.CAPTURE_PATH_INTERVAL_S if kind == "path" else interval_after(t - st.opened)

        start = st.start if start is None else start
        end = st.end if end is None else end
        t, now = start, self.clock.epoch()
        while t < now:  # joined late: skip the slots that are already gone
            t += gap(t)
        while t < end:
            if not self._wait_until(t):
                return
            try:
                self._tick(st, kind)
            except Exception:
                LOG.exception("capture tick failed | %s", st.ticker)
            now = self.clock.epoch()
            t += gap(t)
            while t <= now:  # a slow poll skips slots rather than catching up with a burst
                t += gap(t)

    def _tick(self, st, kind="open"):
        began = self.clock.epoch()
        problems = []
        if began >= st.next_spot:  # Coinbase's ticker is cached for about a second, so poll it at most that often
            try:
                st.spot = self.fetch_spot(timeout=cfg.CAPTURE_HTTP_TIMEOUT_S)
                st.next_spot = began + cfg.CAPTURE_SPOT_EVERY_S
            except feeds.FeedError as exc:
                problems.append("spot: %s" % exc)
                st.next_spot = began + 5.0  # keep the last spot (its age keeps growing in the rows)
        book = None
        try:
            book = self.fetch_book(st.ticker, timeout=cfg.CAPTURE_HTTP_TIMEOUT_S)
        except feeds.FeedError as exc:
            problems.append("book: %s" % exc)
            st.book_errors += 1
        if st.strike is None and began - st.opened >= cfg.CAPTURE_STRIKE_START_S and began >= st.next_strike:
            self._poll_strike(st, began)
        captured = book.captured_at if book is not None else utc(self.clock.epoch())
        if st.first_book_s is None and book is not None and (book.yes_bids or book.no_bids):
            st.first_book_s = captured.timestamp() - st.opened
        row = snapshot_row(st.ticker, kind, utc(st.opened), captured, book, st.spot, st.strike,
                           "; ".join(problems)[:500] or None)
        if kind == "path":
            self._path_buffer.append(row)
        else:
            self._buffer.append(row)
            st.rows += 1
        self._flush()

    def _poll_strike(self, st, now):
        """The strike is set about 0.6 s after the open but shows up in Kalshi's cached market object 4-5 s later."""
        st.next_strike = now + cfg.CAPTURE_STRIKE_EVERY_S
        try:
            market = self.fetch_market(st.ticker, timeout=cfg.CAPTURE_HTTP_TIMEOUT_S)
        except feeds.FeedError:
            return
        strike = feeds.to_decimal(market.get("floor_strike"))
        if strike is not None:
            st.strike = strike
            st.strike_seen_s = self.clock.epoch() - st.opened

    def _flush(self, force=False):
        """Write buffered rows in small batches. Returns True when nothing is left unsaved."""
        if not self._buffer and not self._path_buffer:
            return True
        now = self.clock.epoch()
        if not force and (now < self._retry_at or (len(self._buffer) + len(self._path_buffer) < cfg.CAPTURE_FLUSH_ROWS
                                                    and now - self._last_flush < cfg.CAPTURE_FLUSH_S)):
            return False
        for buffer, save in ((self._buffer, self.db.save_snapshots), (self._path_buffer, self._save_path)):
            rows = list(buffer)
            if not rows:
                continue
            try:
                self._db_call(save, rows)
            except Exception as exc:  # keep the rows and try again later; polling must never wait on the database
                self._drop_conn()
                self._retry_at = now + cfg.CAPTURE_DB_RETRY_S
                LOG.warning("snapshot write failed, %d rows kept | %s: %s", len(rows), type(exc).__name__, exc)
                return False
            for _ in rows:
                buffer.popleft()
        self._last_flush = now
        return True

    def _save_path(self, conn, rows):
        return self.db.save_path_snapshots(conn, rows)

    def _finish(self, st):
        saved = self._flush(force=True)
        if saved and st.strike is not None:
            try:
                self._db_call(self.db.backfill_snapshot_strike, st.ticker, st.strike)
            except Exception as exc:
                self._drop_conn()
                LOG.warning("strike backfill failed | %s | %s: %s", st.ticker, type(exc).__name__, exc)
        unsaved = len(self._buffer) + len(self._path_buffer)
        self._drop_conn()  # one connection per window: nothing sits idle for the 13 minutes in between
        LOG.info("capture | %s | rows %d | book errors %d | first book %s | strike seen %s | unsaved %d",
                 st.ticker, st.rows, st.book_errors,
                 "never" if st.first_book_s is None else "%+.1fs" % st.first_book_s,
                 "never" if st.strike_seen_s is None else "%+.1fs" % st.strike_seen_s, unsaved)

    def _db_call(self, fn, *args):
        if self._conn is None:
            self._conn = self.db.connect(connect_timeout=3, statement_timeout_ms=5000)
        return fn(self._conn, *args)

    def _drop_conn(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _wait_until(self, ts):
        """Sleep until clock time `ts`. False if stop() was called meanwhile."""
        while not self._stop.is_set():
            remaining = ts - self.clock.epoch()
            if remaining <= 0:
                return True
            self.sleep(min(remaining, 5.0))
        return False


def start(**kwargs):
    """Run the capture loop in a daemon thread. Returns (capture, thread); capture.stop() ends it."""
    kwargs.setdefault("path", cfg.CAPTURE_PATH_ENABLED)
    capture = Capture(**kwargs)
    thread = threading.Thread(target=capture.run_forever, name="capture", daemon=True)
    thread.start()
    return capture, thread
