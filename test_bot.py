import logging
import re
import sys
import threading
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg2
import psycopg2.extensions
import psycopg2.extras
import pytest

import bot
import feeds
import live_hook
import risk
import scoring
import store
import trader as tr
from pgtest import conn, db_url  # noqa: F401

T0 = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
REAL_SUBMIT_SETTLED = bot._submit_settled


class Housekeeping:
    """Stands in for trader.manage, so that no test of the bot reaches the real trader or its tables."""

    def __init__(self):
        self.calls = 0

    def manage(self, now=None):
        self.calls += 1
        return {"orders": 0, "cancels": 0, "reconciled": 0}


@pytest.fixture(autouse=True)
def trading(monkeypatch):
    """The bot as deployed without the new variables: trading off. Returns the trader.manage stand-in."""
    for name in ("TRADE_SIGNAL", "SPOT_STRIKE_MIN_DISTANCE", "MAX_SECONDS_SINCE_OPEN"):
        monkeypatch.delenv(name, raising=False)
    fake = Housekeeping()
    monkeypatch.setattr(tr, "manage", fake.manage)
    monkeypatch.setattr(tr, "_default", None)  # whatever a test builds there is dropped afterwards
    monkeypatch.setattr(bot, "_SETTLEMENT", bot.SettlementRefresh(defer_first=False))

    def submit(since):
        future = Future()
        try:
            future.set_result(feeds.settled_markets(since=since))
        except Exception as exc:
            future.set_exception(exc)
        return future

    monkeypatch.setattr(bot, "_submit_settled", submit)
    return fake


def test_due_window():
    m = {"open_time": T0, "close_time": T0 + timedelta(minutes=15)}
    assert not bot.due(m, T0 + timedelta(seconds=30))
    assert bot.due(m, T0 + timedelta(minutes=1))
    assert not bot.due(m, T0 + timedelta(minutes=15))


def test_price_changes_and_missing_data():
    closes = {T0 - timedelta(minutes=n): 100.0 + n for n in range(0, 70)}
    now = T0 + timedelta(seconds=10)
    changes, rng = feeds.price_changes(closes, now)
    assert changes == [-5.0, -10.0, -15.0, -30.0, -60.0]
    assert rng is not None and rng > 0
    assert feeds.price_changes({}, now) == ([None] * 5, None)


def test_normalize():
    m = feeds.normalize({"ticker": "T", "open_time": "2026-12-24T12:00:00Z", "close_time": "2026-12-24T12:15:00Z",
                         "floor_strike": 87000, "result": "", "status": "active"})
    assert m["result"] is None and m["close_time"] == T0 + timedelta(minutes=15)


# --- the model version -----------------------------------------------------------------------------------------

def test_model_version_changes_whenever_anything_that_decides_changes(monkeypatch):
    version = bot.model_version()
    assert version == bot.MODEL_VERSION and re.fullmatch(r"mastermind-v1-[0-9a-f]{8}", version)
    assert bot.model_version() == version  # stable between calls
    monkeypatch.setattr(scoring, "STAY_BAND", scoring.STAY_BAND + 1)
    changed = bot.model_version()
    assert changed != version
    monkeypatch.setitem(scoring.GROUP_SCALE, "5m", 99)
    assert bot.model_version() not in (version, changed)
    monkeypatch.setattr(bot, "DECIDE_AFTER_OPEN", timedelta(minutes=2))
    assert bot.model_version() not in (version, changed)


def test_predict_returns_the_model_inputs_beside_the_decision():
    closes = {T0 - timedelta(minutes=n): 100.0 + n for n in range(0, 70)}
    now = T0 + timedelta(seconds=10)
    decision, reason, features = bot.predict({}, closes, ["yes", "no"], now)
    assert decision in ("UP", "DOWN", "STAY") and reason.startswith("total")
    assert features["d300"] == -5.0 and features["d3600"] == -60.0 and features["range_pct"] > 0
    assert features["score_total"] == scoring.score(-5.0, -10.0, -15.0, -30.0, -60.0, ["yes", "no"], None,
                                                    features["range_pct"], now)[0]
    assert bot.predict({}, {}, [], now) is None  # no candles, no prediction


# --- skips and the trader hook ---------------------------------------------------------------------------------

def test_skip_logs_the_reason_and_never_raises(monkeypatch, caplog):
    def broken(*args):
        raise RuntimeError("database gone")

    monkeypatch.setattr(store, "log_skip", broken)
    assert bot.skip(None, [{"ticker": "T1"}, {"ticker": "T2"}], "spot_stale", "last trade 40.0s old", T0) == 2
    assert "skip | T1 | spot_stale | last trade 40.0s old" in caplog.text
    assert "skip log write failed | T2" in caplog.text


def test_the_trader_hook_does_nothing_while_trading_is_off(monkeypatch):
    loaded = []
    monkeypatch.setattr(live_hook, "_import_trader", lambda: loaded.append(1))
    assert bot.hand_to_trader({"ticker": "T", "decision": "UP"}) is None
    assert loaded == [], "with TRADE_SIGNAL unset the trading code is not even imported"


# --- the main loop ---------------------------------------------------------------------------------------------

class Stop(Exception):
    pass


class FakeConn:
    def __init__(self, rollback_works=True):
        self.rollback_works, self.closed, self.rollbacks = rollback_works, False, 0

    def rollback(self):
        self.rollbacks += 1
        if not self.rollback_works:
            raise psycopg2.InterfaceError("connection already closed")

    def close(self):
        self.closed = True


def run_main(monkeypatch, connect, cycle, naps=3, capture_start=None, startup=lambda: None):
    """Run bot.main() with everything outside it faked; it stops after `naps` sleeps."""
    monkeypatch.setattr(store, "connect", connect)
    monkeypatch.setattr(store, "init", lambda conn: None)
    monkeypatch.setattr(store, "register_model_version", lambda *args: None)
    monkeypatch.setattr(feeds.CLOCK, "sync", lambda *args, **kw: False)
    monkeypatch.setattr(bot, "cycle", lambda conn, settlement=None: cycle(conn))
    monkeypatch.setattr(live_hook, "startup", startup)
    monkeypatch.setattr(bot.cfg, "CAPTURE_ENABLED", capture_start is not None)
    if capture_start is not None:
        monkeypatch.setattr(bot.capture, "start", capture_start)
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) >= naps:
            raise Stop()

    monkeypatch.setattr(bot.time, "sleep", sleep)
    with pytest.raises(Stop):
        bot.main()
    return slept


def test_the_loop_survives_a_database_outage_and_reconnects(monkeypatch):
    # The original except handler called store.connect() unprotected: a failed reconnect killed the worker.
    first, second = FakeConn(rollback_works=False), FakeConn()
    outcomes = iter([first, psycopg2.OperationalError("could not connect to server"), second])
    used = []

    def connect():
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def cycle(conn):
        used.append(conn)
        if len(used) == 1:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")

    slept = run_main(monkeypatch, connect, cycle, naps=3)
    assert slept == [bot.POLL_SECONDS] * 3  # the loop never died: failed cycle, refused reconnect, then recovery
    assert used == [first, second] and first.closed and not second.closed


def test_the_loop_keeps_a_healthy_connection_after_a_failed_cycle(monkeypatch):
    opened, used = [], []

    def connect():
        opened.append(FakeConn())
        return opened[-1]

    def cycle(conn):
        used.append(conn)
        if len(used) == 1:
            raise feeds.FeedError("kalshi_unavailable", "both hosts")

    run_main(monkeypatch, connect, cycle, naps=2)
    assert len(opened) == 1 and used == [opened[0], opened[0]] and opened[0].rollbacks == 1


def test_a_capture_thread_that_cannot_start_does_not_stop_predictions(monkeypatch, caplog):
    cycles = []

    def no_capture():
        raise RuntimeError("cannot start thread")

    run_main(monkeypatch, FakeConn, lambda conn: cycles.append(conn), naps=2, capture_start=no_capture)
    assert len(cycles) == 2 and "snapshot capture could not start" in caplog.text


def test_the_trading_setup_is_reported_once_before_the_first_cycle(monkeypatch):
    events = []
    run_main(monkeypatch, FakeConn, lambda conn: events.append("cycle"), naps=2,
             startup=lambda: events.append("startup"))
    assert events == ["startup", "cycle", "cycle"]


# --- a whole cycle against a real PostgreSQL, with the network faked ---------------------------------------------

TICKER = "KXBTC15M-26DEC240715-15"  # opens 12:00Z, closes 07:15 ET
PREVIOUS = "KXBTC15M-26DEC240700-00"
NOW = T0 + timedelta(seconds=80)  # the decision falls 80 s after the open
TRADER_KEYS = {"ticker", "decision", "reason", "model_version", "decided_at", "open_time", "close_time",
               "seconds_since_open", "yes_bid", "yes_ask", "yes_bid_size", "yes_ask_size", "spread", "book_at",
               "spot", "spot_time", "spot_age_s", "strike", "strike_distance", "score_total"}


def raw_market(**kw):
    market = {"ticker": TICKER, "open_time": "2026-12-24T12:00:00Z", "close_time": "2026-12-24T12:15:00Z",
              "status": "active", "floor_strike": 50000.0, "result": "", "volume_fp": "1234.50",
              "open_interest_fp": "800.00"}
    market.update(kw)
    return market


def settled_previous(**kw):
    fields = dict(ticker=PREVIOUS, open_time="2026-12-24T11:45:00Z", close_time="2026-12-24T12:00:00Z",
                  status="finalized", result="yes", expiration_value="50000.00", floor_strike=49900.0)
    fields.update(kw)
    return raw_market(**fields)


class Net:
    """What Kalshi and Coinbase would answer at `now` (advanced by run_cycle); the feeds functions are replaced by these."""

    def __init__(self, monkeypatch):
        minute = NOW.replace(second=0, microsecond=0)
        self.now = NOW
        self.open_markets = [raw_market()]
        self.settled = []
        self.settled_args = []
        self.closes = {minute - timedelta(minutes=n): 50000.0 - n for n in range(70)}
        self.spot_age = 1.0
        self.fail = {}
        for name in ("kalshi_markets", "settled_markets", "minute_closes", "fetch_spot", "fetch_orderbook"):
            monkeypatch.setattr(feeds, name, getattr(self, name))

    def _fail(self, name):
        if name in self.fail:
            raise self.fail[name]

    def kalshi_markets(self, status, limit=100, timeout=15):
        self._fail("kalshi_markets")
        return list(self.open_markets)

    def settled_markets(self, since=None, limit=100, max_pages=15, timeout=15):
        self.settled_args.append(since)
        self._fail("settled_markets")
        return list(self.settled)

    def minute_closes(self, timeout=15, now=None, minutes=70):
        self._fail("minute_closes")
        return dict(self.closes)

    def fetch_spot(self, timeout=5.0):
        self._fail("fetch_spot")
        return feeds.Spot(Decimal("50080"), self.now - timedelta(seconds=self.spot_age), self.now, Decimal("50079.9"),
                          Decimal("50080.1"), 25.0)

    def fetch_orderbook(self, ticker, timeout=2.5):
        self._fail("fetch_orderbook")
        book = {"yes_dollars": [["0.4800", "10.00"], ["0.4900", "25.00"]],
                "no_dollars": [["0.4900", "12.00"], ["0.5000", "40.00"]]}  # yes bid 0.49, yes ask 1 - 0.50
        return feeds.parse_orderbook({"orderbook_fp": book}, ticker, self.now, 31.0)


def run_cycle(connection, net, after=0.0):
    """One bot cycle `after` seconds past NOW, with the fake exchanges' clocks moved along."""
    net.now = NOW + timedelta(seconds=after)
    bot.cycle(connection, net.now)


@pytest.fixture
def ready(conn):
    store.init(conn)
    return conn


@pytest.fixture
def net(monkeypatch):
    return Net(monkeypatch)


@pytest.fixture
def trader(monkeypatch):
    handed = []
    monkeypatch.setattr(bot, "hand_to_trader", handed.append)
    return handed


def fetch(connection, sql, *params):
    with connection, connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def count(connection, table):
    return fetch(connection, "SELECT COUNT(*) AS n FROM " + table)[0]["n"]


def test_cycle_stores_the_decision_with_what_is_needed_to_measure_edge(ready, net, trader, caplog):
    caplog.set_level(logging.DEBUG)
    net.settled = [settled_previous()]
    store.upsert_markets(ready, [feeds.normalize(settled_previous())], NOW)
    run_cycle(ready, net)

    changes = (85, 90, 95, 110, 140)  # spot 50080 against the closes 5/10/15/30/60 minutes back
    rng = 60 / 50080 * 100  # the 60-minute range of the candles, as a percentage of the spot
    [pred] = fetch(ready, "SELECT * FROM predictions WHERE ticker = %s", TICKER)
    assert pred["decision"] == scoring.decide(*changes, ["yes"], None, rng, NOW)[0]
    assert float(pred["score_total"]) == pytest.approx(scoring.score(*changes, ["yes"], None, rng, NOW)[0], abs=1e-3)
    assert [pred[k] for k in ("d300", "d600", "d900", "d1800", "d3600")] == list(changes)
    assert float(pred["range_pct"]) == pytest.approx(rng, abs=1e-4)
    assert pred["model_version"] == bot.MODEL_VERSION and pred["decided_at"] == NOW and pred["correct"] is None
    assert pred["seconds_since_open"] == 80
    assert (pred["spot"], pred["spot_age_s"], pred["spot_time"]) == (Decimal("50080"), 1, NOW - timedelta(seconds=1))
    assert (pred["strike"], pred["strike_distance"]) == (Decimal("50000"), Decimal("80"))
    assert (pred["yes_bid"], pred["yes_bid_size"]) == (Decimal("0.49"), Decimal("25"))
    assert (pred["yes_ask"], pred["yes_ask_size"], pred["spread"]) == (Decimal("0.50"), Decimal("40"), Decimal("0.01"))
    assert pred["book_at"] == NOW and pred["volume"] == Decimal("1234.50") and pred["open_interest"] == 800

    [market] = fetch(ready, "SELECT * FROM markets WHERE ticker = %s", TICKER)
    assert (market["first_seen_at"], market["strike_seen_at"], market["settled_seen_at"]) == (NOW, NOW, None)
    [previous] = fetch(ready, "SELECT * FROM markets WHERE ticker = %s", PREVIOUS)
    assert (previous["result"], previous["expiration_value"], previous["settled_seen_at"]) == ("yes", 50000, NOW)

    [snap] = fetch(ready, "SELECT * FROM snapshots")  # the decision snapshot: the same quote, kept as a time series row
    assert (snap["kind"], snap["ticker"], snap["error"]) == ("decision", TICKER, None)
    assert (snap["seconds_from_open"], snap["strike_known"], snap["strike_distance"]) == (80, True, 80)
    assert snap["yes_bid"] == Decimal("0.49") and snap["depth"]["yes_bids"] == [[0.49, 25.0], [0.48, 10.0]]

    [handed] = trader
    assert TRADER_KEYS <= set(handed)
    assert (handed["ticker"], handed["decision"], handed["yes_ask"], handed["strike_distance"]) == (
        TICKER, pred["decision"], Decimal("0.50"), Decimal("80"))
    assert "predictions made 1 | skipped 0 | newly graded 0" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and
                (r.getMessage().startswith("prediction |") or " | record " in r.getMessage())]
    assert count(ready, "skip_log") == 0


def test_mastermind_predictions_stay_out_of_the_info_log(ready, net, trader, caplog):
    caplog.set_level(logging.DEBUG)
    run_cycle(ready, net)
    quiet = [r for r in caplog.records if r.getMessage().startswith("prediction |") or " | record " in r.getMessage()]
    assert quiet and all(r.levelno == logging.DEBUG for r in quiet)
    assert count(ready, "predictions") == 1


@pytest.mark.parametrize("seconds,expected_level", [
    (44.999, logging.DEBUG), (45, logging.INFO), (60, logging.INFO), (75, logging.INFO),
    (75.001, logging.DEBUG), (100, logging.DEBUG), (900, logging.DEBUG),
])
def test_quiet_cycle_log_is_info_only_near_decision_time(ready, net, trader, caplog, monkeypatch,
                                                         seconds, expected_level):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(bot, "decide", lambda *args: (0, 0))
    bot.cycle(ready, T0 + timedelta(seconds=seconds))
    [line] = [r for r in caplog.records
              if r.getMessage() == "cycle | predictions made 0 | skipped 0 | newly graded 0"]
    assert line.levelno == expected_level


@pytest.mark.parametrize("made,skipped,graded", [(1, 0, 0), (0, 1, 0), (0, 0, 1)])
def test_nonempty_cycle_is_info_outside_the_window(ready, net, trader, caplog, monkeypatch,
                                                   made, skipped, graded):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(bot, "decide", lambda *args: (made, skipped))
    monkeypatch.setattr(store, "grade", lambda conn: graded)
    bot.cycle(ready, T0 + timedelta(seconds=100))
    message = "cycle | predictions made %d | skipped %d | newly graded %d" % (made, skipped, graded)
    assert any(r.getMessage() == message and r.levelno == logging.INFO for r in caplog.records)


def test_a_market_is_predicted_once(ready, net, trader, caplog):
    caplog.set_level(logging.DEBUG)
    run_cycle(ready, net)
    caplog.clear()
    run_cycle(ready, net, 20)
    assert "predictions made 0 | skipped 0" in caplog.text
    assert not [r for r in caplog.records if r.getMessage().startswith("prediction |")]
    assert len(trader) == 1 and count(ready, "predictions") == 1 and count(ready, "snapshots") == 1


def test_made_counts_only_real_inserts(ready, net, trader, caplog, monkeypatch):
    # Another instance (or an overlapping cycle) saved the prediction between the check and the insert: the original
    # code counted ON CONFLICT DO NOTHING as a prediction made.
    caplog.set_level(logging.DEBUG)
    run_cycle(ready, net)
    monkeypatch.setattr(store, "predicted_tickers", lambda connection, tickers: set())
    caplog.clear()
    run_cycle(ready, net, 20)
    assert "predictions made 0 | skipped 0" in caplog.text
    assert len(trader) == 1 and count(ready, "predictions") == 1 and count(ready, "snapshots") == 1


def test_a_stale_spot_skips_the_market_and_says_why(ready, net, trader, caplog):
    caplog.set_level(logging.DEBUG)
    net.spot_age = 40.0
    run_cycle(ready, net)
    run_cycle(ready, net, 20)
    [skipped] = fetch(ready, "SELECT * FROM skip_log")
    assert (skipped["ticker"], skipped["reason"], skipped["n"]) == (TICKER, "spot_stale", 2)
    assert "40.0s" in skipped["detail"] and "limit 15s" in skipped["detail"]
    assert "skip | %s | spot_stale" % TICKER in caplog.text and "predictions made 0 | skipped 1" in caplog.text
    assert count(ready, "predictions") == 0 and trader == []
    net.spot_age = 1.0  # the feed recovers: the market gets its prediction, nothing was lost
    run_cycle(ready, net, 40)
    assert count(ready, "predictions") == 1 and len(trader) == 1


@pytest.mark.parametrize("name, error, reason", [
    ("minute_closes", feeds.FeedError("candles_stale", "newest candle starts 400s ago"), "candles_stale"),
    ("minute_closes", feeds.FeedError("candles_unavailable", "HTTPError: 429"), "candles_unavailable"),
    ("fetch_spot", feeds.FeedError("spot_unavailable", "ConnectionError: reset"), "spot_unavailable"),
])
def test_a_price_feed_failure_skips_with_its_own_reason(ready, net, trader, name, error, reason):
    net.fail[name] = error
    run_cycle(ready, net)
    [skipped] = fetch(ready, "SELECT * FROM skip_log")
    assert (skipped["ticker"], skipped["reason"], skipped["detail"]) == (TICKER, reason, error.detail)
    assert count(ready, "predictions") == 0 and trader == []


def test_missing_price_history_is_a_logged_skip(ready, net, trader):
    net.closes = {}
    run_cycle(ready, net)
    [skipped] = fetch(ready, "SELECT * FROM skip_log")
    assert (skipped["ticker"], skipped["reason"]) == (TICKER, "no_price_history")
    assert count(ready, "predictions") == 0 and trader == []


def test_an_unreadable_order_book_still_gives_a_prediction_without_a_quote(ready, net, trader):
    net.fail["fetch_orderbook"] = feeds.FeedError("kalshi_unavailable", "both hosts failed")
    run_cycle(ready, net)
    [pred] = fetch(ready, "SELECT * FROM predictions")
    assert pred["spot"] == 50080 and pred["strike_distance"] == 80
    assert all(pred[k] is None for k in ("yes_bid", "yes_ask", "yes_bid_size", "yes_ask_size", "spread", "book_at"))
    [snap] = fetch(ready, "SELECT * FROM snapshots")
    assert "book: kalshi_unavailable" in snap["error"] and snap["yes_bid"] is None and snap["spot"] == 50080
    assert len(trader) == 1 and trader[0]["yes_bid"] is None and trader[0]["yes_ask"] is None


def test_a_strike_that_is_not_known_yet_leaves_the_distance_empty(ready, net, trader):
    net.open_markets = [raw_market(floor_strike=None)]
    run_cycle(ready, net)
    [pred] = fetch(ready, "SELECT * FROM predictions")
    assert pred["strike"] is None and pred["strike_distance"] is None and pred["spot"] == 50080
    [market] = fetch(ready, "SELECT * FROM markets")
    assert market["target_price"] is None and market["strike_seen_at"] is None


def test_results_grade_earlier_predictions_and_bound_the_next_settled_fetch(ready, net, trader, caplog):
    caplog.set_level(logging.DEBUG)
    store.upsert_markets(ready, [feeds.normalize(settled_previous(status="active", result=""))], T0 - timedelta(minutes=14))
    store.save_prediction(ready, PREVIOUS, "UP", "made by an earlier run", T0 - timedelta(minutes=13))
    net.settled = [settled_previous()]
    run_cycle(ready, net)
    assert not net.settled_args
    run_cycle(ready, net, 20)
    run_cycle(ready, net, 40)
    assert fetch(ready, "SELECT correct FROM predictions WHERE ticker = %s", PREVIOUS)[0]["correct"] is True
    assert "newly graded 1" in caplog.text
    run_cycle(ready, net, 60)
    assert net.settled_args == [None]


def test_settlement_schedule_defers_idle_startup_and_avoids_redundant_reads(ready, net, trader):
    scheduler = bot.SettlementRefresh()
    store.upsert_markets(ready, [feeds.normalize(raw_market())], NOW)
    store.save_prediction(ready, TICKER, "UP", "already predicted", NOW)
    net.settled = [settled_previous()]
    bot.cycle(ready, NOW, scheduler)
    assert net.settled_args == []
    bot.cycle(ready, NOW + timedelta(seconds=20), scheduler)
    assert net.settled_args == [None]
    bot.cycle(ready, NOW + timedelta(seconds=40), scheduler)
    assert net.settled_args == [None]
    assert fetch(ready, "SELECT result FROM markets WHERE ticker = %s", PREVIOUS)[0]["result"] == "yes"


def test_settlement_retry_is_throttled_and_starts_after_capture_open_burst(ready, net, trader):
    scheduler = bot.SettlementRefresh(defer_first=False)
    net.open_markets = []
    net.fail["settled_markets"] = feeds.FeedError("kalshi_unavailable", "both hosts")
    for seconds in (0, 19, 20, 40, 79, 80):
        bot.cycle(ready, T0 + timedelta(seconds=seconds), scheduler)
    assert net.settled_args == [None, None]


def test_pending_prediction_does_not_wait_for_stale_settlement_on_startup(ready, net, trader):
    scheduler = bot.SettlementRefresh()
    net.settled = [settled_previous()]
    bot.cycle(ready, NOW, scheduler)
    assert not net.settled_args
    assert count(ready, "predictions") == 1
    bot.cycle(ready, NOW + timedelta(seconds=20), scheduler)
    assert net.settled_args == [None]
    bot.cycle(ready, NOW + timedelta(seconds=40), scheduler)
    assert fetch(ready, "SELECT result FROM markets WHERE ticker = %s", PREVIOUS)[0]["result"] == "yes"


def test_fresh_results_do_not_delay_the_decision(ready, net, trader):
    scheduler = bot.SettlementRefresh()
    store.upsert_markets(ready, [feeds.normalize(settled_previous())], T0)
    bot.cycle(ready, NOW, scheduler)
    assert not net.settled_args and count(ready, "predictions") == 1


def test_slow_settlement_read_never_blocks_prediction_or_starts_a_second_read(ready, net, trader, monkeypatch):
    scheduler = bot.SettlementRefresh(defer_first=False)
    pending_fetch = Future()
    calls = []

    def submit(since):
        calls.append(since)
        return pending_fetch

    monkeypatch.setattr(bot, "_submit_settled", submit)
    bot.cycle(ready, T0 + timedelta(seconds=40), scheduler)
    bot.cycle(ready, NOW, scheduler)
    assert calls == [None] and count(ready, "predictions") == 1
    pending_fetch.set_result([settled_previous()])
    bot.cycle(ready, NOW + timedelta(seconds=20), scheduler)
    assert calls == [None]
    assert fetch(ready, "SELECT result FROM markets WHERE ticker = %s", PREVIOUS)[0]["result"] == "yes"


def test_settled_fetch_runs_on_a_separate_thread(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def fetch(since):
        started.set()
        assert release.wait(5)
        return [since]

    monkeypatch.setattr(feeds, "settled_markets", fetch)
    future = REAL_SUBMIT_SETTLED(T0)
    try:
        assert started.wait(5) and not future.done()
    finally:
        release.set()
    assert future.result(timeout=5) == [T0]


def test_a_settled_list_outage_postpones_grading_but_not_predictions(ready, net, trader, caplog):
    net.fail["settled_markets"] = feeds.FeedError("kalshi_unavailable", "both hosts failed")
    run_cycle(ready, net)
    run_cycle(ready, net, 20)
    run_cycle(ready, net, 40)
    assert count(ready, "predictions") == 1 and "grading postponed" in caplog.text


def test_an_open_list_outage_fails_the_cycle_so_the_loop_retries(ready, net):
    net.fail["kalshi_markets"] = feeds.FeedError("kalshi_unavailable", "both hosts failed")
    with pytest.raises(feeds.FeedError):
        run_cycle(ready, net)


def test_a_failing_trader_hook_cannot_lose_the_prediction(ready, net, monkeypatch, caplog):
    def exploding(decision):
        raise RuntimeError("trader exploded")

    monkeypatch.setattr(bot, "hand_to_trader", exploding)
    run_cycle(ready, net)
    assert count(ready, "predictions") == 1 and count(ready, "snapshots") == 1 and "trader hook failed" in caplog.text


def test_a_lost_decision_snapshot_cannot_lose_the_prediction(ready, net, trader, monkeypatch, caplog):
    def broken(connection, rows):
        raise psycopg2.DataError("bad row")

    monkeypatch.setattr(store, "save_snapshots", broken)
    run_cycle(ready, net)
    assert count(ready, "predictions") == 1 and len(trader) == 1 and "decision snapshot failed" in caplog.text


def test_the_cycle_leaves_no_transaction_open(ready, net, trader):
    # An idle-in-transaction connection holds table locks and would block a schema change during a deploy.
    run_cycle(ready, net)
    assert ready.info.transaction_status == psycopg2.extensions.TRANSACTION_STATUS_IDLE
    net.open_markets = []  # nothing pending: the no-decision path must not leave one either
    run_cycle(ready, net, 20)
    assert ready.info.transaction_status == psycopg2.extensions.TRANSACTION_STATUS_IDLE


# --- the trader in the cycle ------------------------------------------------------------------------------------

REAL_MANAGE = tr.manage  # the autouse fixture replaces tr.manage; a test that needs the real one puts this back


def paper_trader(net):
    """A paper Trader on the test schema (through DATABASE_URL), whose clock is the fake network's."""
    return tr.Trader(risk.Settings.from_env({}), clock=lambda: net.now.timestamp())


@pytest.mark.parametrize("signal", [None, "off", "scorer", "spot_vs_strike", "nonsense"])
def test_every_cycle_gives_the_trader_exactly_one_housekeeping_call(ready, net, trader, trading, monkeypatch, signal):
    if signal is not None:
        monkeypatch.setenv("TRADE_SIGNAL", signal)
    run_cycle(ready, net)   # a cycle that predicts
    assert trading.calls == 1
    run_cycle(ready, net, 20)   # one with nothing new to do
    assert trading.calls == 2
    net.open_markets = []
    run_cycle(ready, net, 40)   # one with no market at all
    assert trading.calls == 3


def test_the_housekeeping_runs_even_when_the_cycle_fails(ready, net, trading):
    net.fail["kalshi_markets"] = feeds.FeedError("kalshi_unavailable", "both hosts failed")
    with pytest.raises(feeds.FeedError):
        run_cycle(ready, net)
    assert trading.calls == 1


def test_a_failing_trader_housekeeping_cannot_stop_the_cycle(ready, net, trader, monkeypatch, caplog):
    def exploding(now=None):
        raise RuntimeError("trader exploded")

    monkeypatch.setattr(tr, "manage", exploding)
    run_cycle(ready, net)
    assert count(ready, "predictions") == 1 and "trade hook | manage failed" in caplog.text


def test_a_trader_that_cannot_be_imported_cannot_stop_predictions(ready, net, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "trader", None)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")   # the hook would trade this decision, if it could
    run_cycle(ready, net)
    assert count(ready, "predictions") == 1 and count(ready, "snapshots") == 1
    assert "cannot be imported" in caplog.text


def test_a_deploy_without_the_new_variables_records_no_order(ready, net, monkeypatch, caplog):
    monkeypatch.setattr(tr, "manage", REAL_MANAGE)
    monkeypatch.setattr(tr, "_default", paper_trader(net))
    run_cycle(ready, net)
    assert count(ready, "predictions") == 1 and count(ready, "trader_orders") == 0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_the_scorers_stay_is_not_traded(ready, net, monkeypatch):
    monkeypatch.setattr(tr, "manage", REAL_MANAGE)
    monkeypatch.setattr(tr, "_default", paper_trader(net))
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    run_cycle(ready, net)
    [pred] = fetch(ready, "SELECT decision FROM predictions")
    assert pred["decision"] == "STAY" and count(ready, "trader_orders") == 0


def test_a_cycle_turns_the_spot_against_the_strike_into_a_paper_order(ready, net, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(tr, "manage", REAL_MANAGE)
    monkeypatch.setattr(tr, "_default", paper_trader(net))
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")   # spot 50080 against the strike 50000 gives UP
    run_cycle(ready, net)
    [order] = fetch(ready, "SELECT * FROM trader_orders")
    assert (order["ticker"], order["mode"], order["status"], order["direction"], order["outcome"],
            order["book_side"], order["price_cents"], order["contracts"]) == (
        TICKER, "paper", "paper", "UP", "yes", "bid", 50, 1)
    assert order["exchange_order_id"] is None
    assert " | scorer=" not in caplog.text
    assert "trade signal | ticker=%s | signal=spot_vs_strike | direction=UP | contracts_requested=default" % TICKER in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    run_cycle(ready, net, 20)
    assert count(ready, "trader_orders") == 1 and count(ready, "predictions") == 1
