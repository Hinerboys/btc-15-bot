"""Open-time snapshots: for every Kalshi KXBTC15M market, record the order-book top, Coinbase spot and the distance to
the strike about once a second, from a few seconds before the open to two minutes after it.

This runs in its own thread, apart from the 20-second predict/grade cycle in bot.py, with its own HTTP sessions and its
own database connection. Optional scan mode uses these observations to trigger the existing trading hook.
"""
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from datetime import datetime, timezone

import capture_config as cfg
import entry_filter
import feeds
import late_entry
import live_hook
import store
from settings_env import Environment

LOG = logging.getLogger("btc15.capture")


def late_interval():
    text = Environment().get("CAPTURE_LATE_INTERVAL_S", "").strip()
    if not text or text == "0":
        return None
    try:
        interval = int(text)
        if not 5 <= interval <= 900:
            raise ValueError
    except ValueError:
        LOG.error("capture | invalid BTC_CAPTURE_LATE_INTERVAL_S=%r; late capture disabled (use 0 or 5..900)", text)
        return None
    return interval


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


def window_for(now, pre=cfg.CAPTURE_PRE_OPEN_S, post=cfg.CAPTURE_POST_OPEN_S):
    """(opened, start, end) in epoch seconds for the first snapshot window that has not finished at `now`.
    Markets open on the 15-minute UTC grid; the window runs from `pre` before the open to `post` after it."""
    step = cfg.MARKET_MINUTES * 60
    opened = (math.floor((now - post) / step) + 1) * step
    return opened, opened - pre, opened + post


def _flag_check(opened, inputs):
    """The live Early skip filter's parts for one side at one captured snapshot (Late 80 flagged-side gate)."""
    rules = entry_filter.settings()

    def check(direction, row):
        if rules.mode == "invalid":
            return (), ("invalid_skip_filter_settings",)
        fired, missing, *_ = entry_filter.evaluate(direction, rules, inputs, utc(opened), row.get("captured_at"),
                                                   feeds.to_decimal(row.get("spot")))
        return fired, missing
    return check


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
        self.late_rows = 0
        self.book_errors = 0
        self.first_book_s = None
        self.strike_seen_s = None
        self.scan = None
        self.filter_inputs = None
        self.late_evaluator = None
        self.late_dispatch = None


class Capture:
    """Polls one market after another. Every dependency is injectable so tests can drive it with a fake clock."""

    def __init__(self, clock=feeds.CLOCK, sleep=None, resolve=feeds.resolve_market, fetch_book=feeds.fetch_orderbook,
                 fetch_spot=feeds.fetch_spot, fetch_market=feeds.kalshi_market, db=store):
        self.clock = clock
        self._stop = threading.Event()
        self.sleep = sleep or self._stop.wait
        self.resolve, self.fetch_book, self.fetch_spot, self.fetch_market, self.db = (
            resolve, fetch_book, fetch_spot, fetch_market, db)
        self._conn = None
        self._buffer = deque(maxlen=cfg.CAPTURE_BUFFER_MAX)
        self._last_flush = 0.0
        self._retry_at = 0.0
        self.late_interval = late_interval()
        try:
            self.late_settings = late_entry.Settings.from_env()
        except ValueError as exc:
            LOG.error("capture | %s; late entry disabled", exc)
            self.late_settings = late_entry.Settings.from_env({})
        self._late_tasks = None
        if self.late_settings.mode != "off" and not self.late_interval:
            LOG.error("capture | late entry requires BTC_CAPTURE_LATE_INTERVAL_S; late entry inactive")
        self._late_worker = None
        self._late_lock = threading.Lock()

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
        mode = live_hook.entry_mode()
        scan_settings = live_hook.scan_config() if mode == "scan" else None
        if scan_settings is not None:
            end = max(end, opened + max(scan_settings[1], max(scan_settings[3])) + 1.0)
        if not self._wait_until(start - cfg.CAPTURE_RESOLVE_LEAD_S):
            return
        filter_inputs = None
        flag_gate = self.late_interval and self.late_settings.mode != "off" and self.late_settings.skip_flagged_side
        early = (mode == "single" or scan_settings is not None) and live_hook.settings()[0] != "off"
        if early or flag_gate:
            first_mark = (min(scan_settings[3]) if scan_settings is not None else entry_filter.SINGLE_MARK_S
                          ) if early else late_entry.FLAG_AT_S
            filter_inputs = entry_filter.prepare(utc(opened), first_mark, entry_filter.settings(), self.clock,
                                                 force=bool(flag_gate))
        market = self._resolve(opened, end)
        if market is None:
            return
        st = _Window(market["ticker"], opened, start, end, feeds.to_decimal(market.get("floor_strike")))
        st.filter_inputs = filter_inputs
        st.scan = live_hook.new_scan(st.ticker, opened, self.clock, scan_settings)
        if self.late_interval and self.late_settings.mode != "off":
            st.late_evaluator = late_entry.Evaluator(self.late_settings, cfg.MARKET_MINUTES * 60,
                                                     flag_check=_flag_check(opened, filter_inputs))
            st.late_dispatch = self._dispatch_late
        try:
            self._db_call(lambda conn: None)  # connect now, not in the middle of the burst around the open
        except Exception as exc:
            self._drop_conn()
            LOG.warning("capture database not reachable yet | %s: %s", type(exc).__name__, exc)
        try:
            self._tick_loop(st)
        finally:
            self._finish(st)
        if self.late_interval and not self._stop.is_set() and self.clock.epoch() < opened + cfg.MARKET_MINUTES * 60:
            threading.Thread(target=self._late_window, args=(st,), name="capture-late", daemon=True).start()

    def _late_window(self, early):
        """Use an independent worker so late polling cannot hold up the next pre-open window."""
        if not self._late_lock.acquire(blocking=False):
            LOG.warning("capture | %s | late window skipped: previous late worker still active", early.ticker)
            return
        try:
            if self._late_worker is None:
                self._late_worker = Capture(clock=self.clock, sleep=self.sleep, resolve=self.resolve,
                                            fetch_book=lambda ticker, timeout: feeds.fetch_orderbook(
                                                ticker, timeout=timeout, skip_throttled=True),
                                            fetch_spot=self.fetch_spot,
                                            fetch_market=lambda ticker, timeout: feeds.kalshi_market(
                                                ticker, timeout=timeout, skip_throttled=True), db=self.db)
                self._late_worker._stop = self._stop
            worker = self._late_worker
            late = _Window(early.ticker, early.opened, early.end, early.opened + cfg.MARKET_MINUTES * 60, early.strike)
            late.late_evaluator, late.late_dispatch = early.late_evaluator, early.late_dispatch
            try:
                t = late.start
                now = self.clock.epoch()
                if t < now:
                    t += math.ceil((now - t) / self.late_interval) * self.late_interval
                while t < late.end and worker._wait_until(t):
                    try:
                        worker._tick(late)
                        late.late_rows += 1
                    except Exception:
                        LOG.exception("late capture tick failed | %s", late.ticker)
                    now = self.clock.epoch()
                    t += self.late_interval
                    if t <= now:
                        t += (math.floor((now - t) / self.late_interval) + 1) * self.late_interval
            finally:
                if late.late_evaluator is not None and not self._stop.is_set():
                    self._dispatch_late(late, late.late_evaluator.advance(late.late_evaluator.duration))
                worker._finish(late)
        finally:
            self._late_lock.release()

    def _dispatch_late(self, window, verdicts):
        if verdicts:
            if self._late_tasks is None:
                self._late_tasks = ThreadPoolExecutor(max_workers=1, thread_name_prefix="late-entry")
            close = utc(window.opened + cfg.MARKET_MINUTES * 60)
            self._late_tasks.submit(late_entry.record, window.ticker, close, self.late_settings, verdicts)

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

    def _tick_loop(self, st):
        def gap(t):
            return interval_after(t - st.opened)

        t, now = st.start, self.clock.epoch()
        while t < now:  # joined late: skip the slots that are already gone
            t += gap(t)
        while t < st.end:
            if not self._wait_until(t):
                return
            try:
                self._tick(st)
            except Exception:
                LOG.exception("capture tick failed | %s", st.ticker)
            now = self.clock.epoch()
            t += gap(t)
            while t <= now:  # a slow poll skips slots rather than catching up with a burst
                t += gap(t)

    def _tick(self, st):
        began = self.clock.epoch()
        problems = []
        if began >= st.next_spot:  # Coinbase's ticker is cached for about a second, so poll it at most that often
            try:
                st.spot = self.fetch_spot(timeout=cfg.CAPTURE_HTTP_TIMEOUT_S)
                st.next_spot = began + cfg.CAPTURE_SPOT_EVERY_S
            except feeds.FeedError as exc:
                problems.append("spot: %s" % exc)
                st.next_spot = began + 5.0  # keep the last spot (its age keeps growing in the rows)
        if st.filter_inputs is not None:
            st.filter_inputs.observe_close(st.spot, utc(st.opened))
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
        row = snapshot_row(st.ticker, "open", utc(st.opened), captured, book, st.spot, st.strike,
                           "; ".join(problems)[:500] or None)
        self._buffer.append(row)
        st.rows += 1
        if st.late_evaluator is not None:
            st.late_dispatch(st, st.late_evaluator.observe(row))
        if st.scan is not None:
            st.scan.observe(row, began)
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
        if not self._buffer:
            return True
        now = self.clock.epoch()
        if not force and (now < self._retry_at or (len(self._buffer) < cfg.CAPTURE_FLUSH_ROWS
                                                    and now - self._last_flush < cfg.CAPTURE_FLUSH_S)):
            return False
        rows = list(self._buffer)
        try:
            self._db_call(self.db.save_snapshots, rows)
        except Exception as exc:  # keep the rows and try again later; polling must never wait on the database
            self._drop_conn()
            self._retry_at = now + cfg.CAPTURE_DB_RETRY_S
            LOG.warning("snapshot write failed, %d rows kept | %s: %s", len(rows), type(exc).__name__, exc)
            return False
        for _ in rows:
            self._buffer.popleft()
        self._last_flush = now
        return not self._buffer

    def _finish(self, st):
        if st.scan is not None:
            st.scan.finish()
        saved = self._flush(force=True)
        if saved and st.strike is not None:
            try:
                self._db_call(self.db.backfill_snapshot_strike, st.ticker, st.strike)
            except Exception as exc:
                self._drop_conn()
                LOG.warning("strike backfill failed | %s | %s: %s", st.ticker, type(exc).__name__, exc)
        unsaved = len(self._buffer)
        self._drop_conn()  # one connection per window: nothing sits idle for the 13 minutes in between
        LOG.info("capture | %s | rows %d | late rows %d | book errors %d | first book %s | strike seen %s | unsaved %d",
                 st.ticker, st.rows, st.late_rows, st.book_errors,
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
    capture = Capture(**kwargs)
    thread = threading.Thread(target=capture.run_forever, name="capture", daemon=True)
    thread.start()
    return capture, thread
