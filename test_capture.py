"""capture.py driven by a fake clock, so a whole 125-second window runs instantly and deterministically."""
from datetime import datetime, timezone
from decimal import Decimal
import threading

import pytest

import capture
import capture_config as cfg
import feeds
import live_hook

OPEN = datetime(2026, 12, 24, 16, 30, tzinfo=timezone.utc).timestamp()
TICKER = "KXBTC15M-26DEC241145-45"
STRIKE_VISIBLE_AT = OPEN + 4.5  # Kalshi's cached market object shows the strike 4-5 s after the open


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


def book_payload(yes=(("0.5400", "10.00"), ("0.5500", "25.00")), no=(("0.4300", "5.00"), ("0.4400", "30.00"))):
    return {"orderbook_fp": {"yes_dollars": [list(x) for x in yes], "no_dollars": [list(x) for x in no]}}


class FakeClock:
    def __init__(self, epoch):
        self.t = epoch

    def epoch(self):
        return self.t

    def now(self):
        return utc(self.t)

    def sync_if_due(self):
        return False

    def sleep(self, seconds):
        self.t += seconds


class FakeConn:
    closed = False

    def close(self):
        self.closed = True


class FakeDb:
    def __init__(self):
        self.rows, self.skips, self.backfills, self.writes = [], [], [], 0
        self.connects = 0
        self.down = False
        self.conns = []

    def connect(self, connect_timeout=None, statement_timeout_ms=None):
        if self.down:
            raise RuntimeError("database down")
        self.connects += 1
        self.conns.append(FakeConn())
        return self.conns[-1]

    def save_snapshots(self, conn, rows):
        if self.down:
            raise RuntimeError("database down")
        self.writes += 1
        self.rows.extend(rows)

    def log_skip(self, conn, ticker, reason, detail, at):
        self.skips.append((ticker, reason, detail))

    def backfill_snapshot_strike(self, conn, ticker, strike):
        self.backfills.append((ticker, strike))


class World:
    """Fake exchanges behind a Capture. Each request advances the clock by a little latency."""

    def __init__(self, start, latency=0.02):
        self.clock = FakeClock(start)
        self.db = FakeDb()
        self.latency = latency
        self.calls = {"book": 0, "spot": 0, "market": 0, "resolve": 0}
        self.book_fails = lambda t: False
        self.spot_fails = lambda t: False
        self.resolves = lambda n: {"ticker": TICKER, "floor_strike": None}
        self.capture = capture.Capture(clock=self.clock, sleep=self.clock.sleep, resolve=self.resolve,
                                       fetch_book=self.fetch_book, fetch_spot=self.fetch_spot,
                                       fetch_market=self.fetch_market, db=self.db)

    def resolve(self, when):
        self.calls["resolve"] += 1
        out = self.resolves(self.calls["resolve"])
        if isinstance(out, Exception):
            raise out
        return out

    def fetch_book(self, ticker, timeout=None):
        self.calls["book"] += 1
        self.clock.t += self.latency
        if self.book_fails(self.clock.t):
            raise feeds.FeedError("kalshi_unavailable", "boom")
        return feeds.parse_orderbook(book_payload(), ticker, self.clock.now(), self.latency * 1000)

    def fetch_spot(self, timeout=None):
        self.calls["spot"] += 1
        self.clock.t += self.latency
        if self.spot_fails(self.clock.t):
            raise feeds.FeedError("spot_unavailable", "boom")
        return feeds.Spot(Decimal("50000.00"), utc(self.clock.t - 0.8), self.clock.now(), None, None,
                          self.latency * 1000)

    def fetch_market(self, ticker, timeout=None):
        self.calls["market"] += 1
        self.clock.t += self.latency
        return {"ticker": ticker, "floor_strike": 49900.0 if self.clock.t >= STRIKE_VISIBLE_AT else None}


def test_window_for_picks_the_first_window_that_is_not_over():
    assert capture.window_for(OPEN - 60) == (OPEN, OPEN - 5, OPEN + 120)
    assert capture.window_for(OPEN + 119.9)[0] == OPEN
    assert capture.window_for(OPEN + 120)[0] == OPEN + 900  # over: the next market's window
    assert capture.window_for(OPEN + 899)[0] == OPEN + 900
    assert capture.window_for(OPEN - 0.5)[0] == OPEN


def test_interval_is_fast_around_the_open_and_once_a_second_elsewhere():
    assert [capture.interval_after(s) for s in (-5, -1.01, -1, 0, 2.99, 3, 60)] == [1.0, 1.0, 0.25, 0.25, 0.25, 1.0, 1.0]


def test_snapshot_row_measures_age_and_distance_at_capture_time():
    captured = utc(OPEN + 2)
    book = feeds.parse_orderbook(book_payload(), TICKER, captured, 40.0)
    spot = feeds.Spot(Decimal("50000"), utc(OPEN + 0.5), captured, None, None, 50.0)
    row = capture.snapshot_row(TICKER, "open", utc(OPEN), captured, book, spot, Decimal("49900.5"))
    assert row["seconds_from_open"] == 2.0
    assert (row["yes_bid"], row["yes_ask"], row["spread"]) == (Decimal("0.5500"), Decimal("0.5600"), Decimal("0.0100"))
    assert (row["yes_bid_size"], row["yes_ask_size"]) == (Decimal("25.00"), Decimal("30.00"))
    assert row["spot_age_s"] == 1.5 and row["strike_distance"] == Decimal("99.5") and row["strike_known"] is True
    assert row["depth"]["yes_bids"][0] == [0.55, 25.0] and row["depth"]["no_bids"][0] == [0.44, 30.0]
    assert row["book_ms"] == 40.0 and row["error"] is None


def test_snapshot_row_with_missing_pieces_leaves_their_columns_out():
    row = capture.snapshot_row(TICKER, "open", utc(OPEN), utc(OPEN - 3), error="book: down")
    assert row["strike_known"] is False and row["error"] == "book: down" and row["seconds_from_open"] == -3.0
    assert not {"yes_bid", "spot", "strike_distance", "depth"} & set(row)
    spot = feeds.Spot(Decimal("50000"), utc(OPEN - 4), utc(OPEN - 3), None, None, 1.0)
    row = capture.snapshot_row(TICKER, "open", utc(OPEN), utc(OPEN - 3), None, spot, None)
    assert row["spot_age_s"] == 1.0 and row["strike_distance"] is None


def test_a_whole_window_is_captured_at_the_planned_pace():
    w = World(OPEN - 60)
    w.capture.run_window(OPEN)
    rows = w.db.rows
    seconds = [r["seconds_from_open"] for r in rows]
    assert -5.1 < seconds[0] < -4.8 and seconds[-1] < 120
    assert 130 <= len(rows) <= 140  # 4 + 16 at 4 Hz + 117
    gaps = [b - a for a, b in zip(seconds, seconds[1:])]
    assert max(gaps) < 1.1 and min(gaps) > 0.2
    burst = [s for s in seconds if -1 <= s < 3]
    assert 15 <= len(burst) <= 17
    assert len(w.db.conns) == 1 and w.db.conns[0].closed  # one connection per window, closed at its end
    assert w.db.writes >= 25 and not w.capture._buffer  # small batches, nothing left unsaved
    assert len({r["captured_at"] for r in rows}) == len(rows)  # (ticker, kind, captured_at) must be unique
    assert all(r["ticker"] == TICKER and r["kind"] == "open" for r in rows)
    assert all(0 <= r["spot_age_s"] < 2 for r in rows)  # ticker polled about once a second, trade is 0.8 s old
    assert w.calls["spot"] < len(rows) * 0.95  # the 4 Hz burst reuses the spot
    assert w.calls["book"] == len(rows)


def test_scan_uses_capture_observations_without_extra_book_reads(monkeypatch):
    monkeypatch.setenv("ENTRY_MODE", "scan")
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    submitted = []
    monkeypatch.setattr(live_hook.Scan, "_submit", lambda self, decision, mark: submitted.append((decision, mark)))
    w = World(OPEN - 60)
    w.capture.run_window(OPEN)
    assert [mark for _, mark in submitted] == [60]
    assert w.calls["book"] == len(w.db.rows)
    assert w.db.rows[-1]["seconds_from_open"] < 120


def test_scan_window_longer_than_capture_reaches_final_mark(monkeypatch):
    monkeypatch.setenv("ENTRY_MODE", "scan")
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("SPOT_STRIKE_MIN_DISTANCE", "1000")
    monkeypatch.setenv("LOCKOUT_END_S", "180")
    monkeypatch.setenv("BUY_MARKS_S", "180")
    w = World(OPEN - 60)
    w.capture.run_window(OPEN)
    assert w.db.rows[-1]["seconds_from_open"] >= 180
    assert w.calls["book"] == len(w.db.rows)


def test_late_capture_preserves_extended_scan_window_before_starting(monkeypatch):
    monkeypatch.setenv("CAPTURE_LATE_INTERVAL_S", "5")
    monkeypatch.setenv("ENTRY_MODE", "scan")
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("SPOT_STRIKE_MIN_DISTANCE", "1000")
    monkeypatch.setenv("LOCKOUT_END_S", "180")
    monkeypatch.setenv("BUY_MARKS_S", "180")
    started = []

    class Thread:
        def __init__(self, *, target, args, name, daemon):
            self.args = args

        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(capture.threading, "Thread", Thread)
    w = World(OPEN - 60)
    w.capture.run_window(OPEN)
    assert 180 <= w.db.rows[-1]["seconds_from_open"] < 181
    assert len(started) == 1 and started[0].end == OPEN + 181


@pytest.mark.parametrize("value,expected", [("", None), ("0", None), ("5", 5), ("60", 60),
                                             ("1", None), ("bad", None), ("901", None)])
def test_late_interval_is_off_by_default_and_validated(monkeypatch, value, expected):
    monkeypatch.setenv("CAPTURE_LATE_INTERVAL_S", value)
    assert capture.late_interval() == expected


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_late_window_reuses_the_saved_snapshots_without_extra_polling(monkeypatch, caplog, mode):
    monkeypatch.setenv("BTC_CAPTURE_LATE_INTERVAL_S", "5")
    monkeypatch.setenv("BTC_LATE_MODE", mode)
    w = World(OPEN + 120)
    monkeypatch.setattr(feeds, "fetch_orderbook",
                        lambda ticker, timeout, skip_throttled: w.fetch_book(ticker, timeout))
    early = capture._Window(TICKER, OPEN, OPEN - 5, OPEN + 120, Decimal("49990"))
    verdicts = []
    if mode == "shadow":
        early.late_evaluator = capture.late_entry.Evaluator(w.capture.late_settings)
        early.late_dispatch = lambda window, results: verdicts.extend(results)
        monkeypatch.setattr(w.capture, "_dispatch_late", early.late_dispatch)
    with caplog.at_level("INFO", logger="btc15.capture"):
        w.capture._late_window(early)
    seconds = [r["seconds_from_open"] for r in w.db.rows]
    assert len(seconds) == 156
    assert 120 <= seconds[0] < 121 and 895 <= seconds[-1] < 896
    assert all(4.9 <= b - a <= 5.1 for a, b in zip(seconds, seconds[1:]))
    assert all(r["kind"] == "open" and r["strike"] == Decimal("49990") for r in w.db.rows)
    assert w.calls == {"book": 156, "spot": 156, "market": 0, "resolve": 0}
    if mode == "shadow":
        assert [(v.rule, v.reason) for v in verdicts] == [("leader", "no_trigger"), ("sniper", "trigger")]
        assert verdicts[1].row in w.db.rows
    else:
        assert verdicts == []
    assert "late rows 156" in caplog.text


def test_late_capture_skips_missed_slots_without_bursting(monkeypatch):
    monkeypatch.setenv("CAPTURE_LATE_INTERVAL_S", "5")
    w = World(OPEN + 120, latency=3)
    monkeypatch.setattr(feeds, "fetch_orderbook",
                        lambda ticker, timeout, skip_throttled: w.fetch_book(ticker, timeout))
    early = capture._Window(TICKER, OPEN, OPEN - 5, OPEN + 120, Decimal("49900"))
    w.capture._late_window(early)
    seconds = [r["seconds_from_open"] for r in w.db.rows]
    assert all(b - a >= 5 for a, b in zip(seconds, seconds[1:]))


def test_slow_late_read_does_not_block_the_next_preopen_resolution(monkeypatch):
    monkeypatch.setenv("CAPTURE_LATE_INTERVAL_S", "5")
    w = World(OPEN + 120)
    entered, release = threading.Event(), threading.Event()

    def blocked_book(ticker, timeout, skip_throttled):
        entered.set()
        assert release.wait(5)
        return w.fetch_book(ticker, timeout)

    monkeypatch.setattr(feeds, "fetch_orderbook", blocked_book)
    early = capture._Window(TICKER, OPEN, OPEN - 5, OPEN + 120, Decimal("49900"))
    thread = threading.Thread(target=w.capture._late_window, args=(early,))
    thread.start()
    try:
        assert entered.wait(5)
        assert w.capture._wait_until(OPEN + 865)
        assert w.capture._resolve(OPEN + 900, OPEN + 1020)["ticker"] == TICKER
    finally:
        w.capture.stop()
        release.set()
        thread.join(5)
    assert not thread.is_alive()


def test_strike_is_polled_until_it_shows_then_filled_into_earlier_rows():
    w = World(OPEN - 60)
    w.capture.run_window(OPEN)
    unknown = [r for r in w.db.rows if not r["strike_known"]]
    known = [r for r in w.db.rows if r["strike_known"]]
    assert unknown and known
    assert max(r["seconds_from_open"] for r in unknown) < 4.6 < min(r["seconds_from_open"] for r in known) + 0.6
    assert all(r["strike"] is None and r["strike_distance"] is None for r in unknown)
    assert all(r["strike"] == Decimal("49900.0") and r["strike_distance"] == Decimal("100.0") for r in known)
    assert 3 <= w.calls["market"] <= 4  # +0.5 s, +2.5 s, +4.5 s: stops at the first hit
    assert w.db.backfills == [(TICKER, Decimal("49900.0"))]


def test_book_errors_make_rows_without_a_quote_and_polling_goes_on():
    w = World(OPEN - 60)
    w.book_fails = lambda t: OPEN + 10 <= t < OPEN + 20
    w.capture.run_window(OPEN)
    bad = [r for r in w.db.rows if r["error"]]
    assert 9 <= len(bad) <= 11 and all("book:" in r["error"] and "yes_bid" not in r for r in bad)
    assert all("yes_bid" in r for r in w.db.rows if not r["error"])
    assert w.db.rows[-1]["seconds_from_open"] > 110


def test_spot_errors_keep_the_last_spot_so_its_age_shows_the_outage():
    w = World(OPEN - 60)
    w.spot_fails = lambda t: t >= OPEN + 30
    w.capture.run_window(OPEN)
    late = [r for r in w.db.rows if r["seconds_from_open"] > 40]
    assert late and all("spot:" in r["error"] for r in late[:1])
    assert late[-1]["spot_age_s"] > 80  # stale and honestly labelled, not silently refreshed
    assert not any("spot" in (r["error"] or "") for r in w.db.rows if r["seconds_from_open"] < 29)


def test_unwritable_database_never_stops_polling_and_rows_are_saved_after_it_returns():
    w = World(OPEN - 60)
    w.db.down = True
    original_sleep = w.clock.sleep

    def sleep(seconds):
        original_sleep(seconds)
        if w.clock.t >= OPEN + 40:
            w.db.down = False

    w.capture.sleep = sleep
    w.capture.run_window(OPEN)
    assert len(w.db.rows) >= 130  # everything captured while it was down arrived later, in order
    seconds = [r["seconds_from_open"] for r in w.db.rows]
    assert seconds == sorted(seconds) and len({r["captured_at"] for r in w.db.rows}) == len(w.db.rows)
    assert not w.capture._buffer


def test_buffer_is_bounded_while_the_database_stays_down():
    w = World(OPEN - 60)
    w.db.down = True
    w.capture.run_window(OPEN)
    assert not w.db.rows and 0 < len(w.capture._buffer) <= cfg.CAPTURE_BUFFER_MAX
    w.db.down = False
    w.capture.run_window(OPEN + 900)  # the next window delivers what the last one could not
    assert any(r["captured_at"] < utc(OPEN + 100) for r in w.db.rows)


def test_unresolvable_market_is_logged_as_a_skip_after_retrying():
    w = World(OPEN - 60)
    w.resolves = lambda n: None
    w.capture.run_window(OPEN)
    assert not w.db.rows and w.calls["resolve"] > 3
    assert [(t, reason) for t, reason, _ in w.db.skips] == [(TICKER, "snapshot_unresolved")]


def test_market_that_shows_up_late_is_still_captured():
    w = World(OPEN - 60)
    w.resolves = lambda n: feeds.FeedError("kalshi_unavailable", "down") if n < 4 else {"ticker": TICKER,
                                                                                         "floor_strike": None}
    w.capture.run_window(OPEN)
    assert len(w.db.rows) >= 130 and not w.db.skips


def test_joining_late_does_not_replay_missed_slots():
    w = World(OPEN + 30.3)
    w.capture.run_window(OPEN)
    seconds = [r["seconds_from_open"] for r in w.db.rows]
    assert seconds and seconds[0] >= 30.3 and 85 <= len(seconds) <= 92
    assert max(b - a for a, b in zip(seconds, seconds[1:])) < 1.1


def test_run_forever_walks_through_consecutive_markets_without_repeating_one():
    w = World(OPEN - 40)
    opened = []
    real = w.capture.run_window

    def run_window(when):
        opened.append(when)
        if len(opened) == 3:
            w.capture.stop()
            return
        real(when)

    w.capture.run_window = run_window
    w.capture.run_forever()
    assert opened == [OPEN, OPEN + 900, OPEN + 1800]
    assert len(w.db.rows) >= 2 * 130


def test_an_exception_in_a_window_does_not_end_the_loop():
    w = World(OPEN - 40)
    seen = []

    def run_window(when):
        seen.append(when)
        if len(seen) == 1:
            raise RuntimeError("bug")
        w.capture.stop()

    w.capture.run_window = run_window
    w.capture.run_forever()
    assert seen == [OPEN, OPEN + 900]


def test_stop_ends_a_long_wait():
    w = World(OPEN - 600)
    w.capture.stop()
    w.capture.run_window(OPEN)
    assert not w.db.rows and not w.db.skips
