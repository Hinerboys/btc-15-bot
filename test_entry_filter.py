import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import entry_filter as sf
import feeds
import live_hook
import store
from pgtest import conn, db_url  # noqa: F401

OPEN = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
AT = OPEN + sf.MINUTE
TICKER = "KXBTC15M-TEST"


def settings(**overrides):
    return sf.settings(dict(SKIP_FILTER="on", **overrides))


def decision(spot="60100"):
    return dict(ticker=TICKER, spot=D(spot), open_time=OPEN, decided_at=AT, seconds_since_open=60)


@pytest.fixture
def skips(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="btc15.live_hook")
    rows = []
    monkeypatch.setattr(sf, "_db_write", lambda name, fn, *args: rows.append(args) if fn == store.log_skip else None)
    return rows


@pytest.mark.parametrize("direction,result,provisional", [("UP", "yes", "60000"), ("DOWN", "no", "59999")])
def test_streak_uses_official_first_then_close_spot_with_no_gaps(direction, result, provisional, skips, caplog):
    settings_ = settings(SKIP_RANGE_PCT="0", SKIP_TREND_USD="0")
    inputs = sf.Inputs()
    inputs.markets = {OPEN - i * sf.MARKET: (result, None) for i in range(1, 3)}
    inputs.markets[OPEN] = ("no" if result == "yes" else "yes", D("60000"))
    inputs.observe_close(feeds.Spot(D(provisional), OPEN - timedelta(seconds=1), OPEN), OPEN)
    inputs.observe_close(feeds.Spot(D("65000"), OPEN + timedelta(seconds=1), AT), OPEN)
    assert sf.allow(decision(), direction, settings_, inputs)
    assert "streak=0(official)" in caplog.text
    inputs.markets[OPEN] = (None, D("60000"))
    assert not sf.allow(decision(), direction, settings_, inputs)
    assert "streak=3(provisional)" in caplog.text
    assert skips[-1][1] == "skip_filter:streak"
    del inputs.markets[OPEN - sf.MARKET]
    inputs.markets[OPEN - 3 * sf.MARKET] = (result, None)
    assert sf.allow(decision(), direction, settings_, inputs)
    assert "skip_filter_missing=streak" in caplog.text


def test_close_candle_is_provisional_only_if_fetched_after_close(skips, caplog):
    rules = settings(SKIP_STREAK_MIN="1", SKIP_RANGE_PCT="0", SKIP_TREND_USD="0")
    inputs = sf.Inputs()
    inputs.markets[OPEN] = None, D("60000")
    candles = {OPEN - sf.MINUTE: feeds.Candle(D("60000"), D("60100"), D("60100"))}
    inputs.candles = OPEN - timedelta(seconds=2), candles
    assert sf.allow(decision(), "UP", rules, inputs)
    inputs.candles = OPEN + timedelta(seconds=2), candles
    assert not sf.allow(decision(), "UP", rules, inputs)
    assert "streak=1(provisional)" in caplog.text


@pytest.mark.parametrize("direction,spots", [("UP", ("60160", "60250", "60159")), ("DOWN", ("60040", "59950", "60041"))])
def test_range_uses_high_low_and_decision_spot(direction, spots, skips, caplog):
    rules = settings(SKIP_STREAK_MIN="0", SKIP_TREND_USD="0")
    inputs = sf.Inputs()
    candles = {AT - n * sf.MINUTE: feeds.Candle(D("60000"), D("60200"), D("60100")) for n in range(1, 181)}
    inputs.candles = AT - timedelta(seconds=6), candles
    boundary, breakout, inside = spots
    assert not sf.allow(decision(boundary), direction, rules, inputs)
    assert not sf.allow(decision(breakout), direction, rules, inputs)
    assert ("range_pct=100" if direction == "UP" else "range_pct=0") in caplog.text
    assert sf.allow(decision(inside), direction, rules, inputs)
    assert [row[1] for row in skips] == ["skip_filter:range"] * 2
    del candles[AT - 100 * sf.MINUTE]
    assert sf.allow(decision(breakout), direction, rules, inputs)
    assert "skip_filter_missing=range" in caplog.text


@pytest.mark.parametrize("direction,edge,beyond", [("UP", "60150", "60150.01"), ("DOWN", "59850", "59849.99")])
def test_trend_strict_threshold_at_the_hour_ago_close(direction, edge, beyond, skips, caplog):
    rules = settings(SKIP_STREAK_MIN="0", SKIP_RANGE_HOURS="0")
    inputs = sf.Inputs()
    past = AT - 61 * sf.MINUTE
    inputs.candles = AT, {past: feeds.Candle(D("60000"), D("60000"), D("60000")),
                          past + sf.MINUTE: feeds.Candle(D("60200"), D("60200"), D("60200"))}
    assert sf.allow(decision(edge), direction, rules, inputs)
    assert not sf.allow(decision(beyond), direction, rules, inputs)
    assert skips[0][1] == "skip_filter:trend"
    del inputs.candles[1][past]
    assert sf.allow(decision(beyond), direction, rules, inputs)
    assert "skip_filter_missing=trend" in caplog.text


@pytest.mark.parametrize("entry_mode", ["scan", "single"])
@pytest.mark.parametrize("mode,should_trade", [("off", True), ("shadow", True), ("on", False)])
def test_filter_runs_before_submission_at_single_entry_or_scan_mark(
        entry_mode, mode, should_trade, skips, monkeypatch, caplog):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("ENTRY_MODE", entry_mode)
    monkeypatch.setenv("SKIP_FILTER", mode)
    monkeypatch.setenv("SKIP_STREAK_MIN", "1")
    monkeypatch.setenv("SKIP_RANGE_PCT", "0")
    monkeypatch.setenv("SKIP_TREND_USD", "0")
    inputs = sf.Inputs()
    inputs.markets[OPEN] = "yes", D("60000")
    monkeypatch.setattr(sf, "_inputs", {OPEN: inputs})
    entries = []
    monkeypatch.setattr(live_hook, "_load_trader", lambda: SimpleNamespace(enter_decision=entries.append))
    sent = dict(decision(), strike_distance=D("100"))
    if entry_mode == "scan":
        immediate = lambda target, **kw: SimpleNamespace(start=target)
        monkeypatch.setattr(live_hook.threading, "Thread", immediate)
        clock = SimpleNamespace(now=lambda: AT)
        scan = live_hook.new_scan(TICKER, OPEN.timestamp(), clock, (60, 61, 2, (60,)))
        scan.observe(dict(sent, strike=D("60000"), yes_bid=D(".44"), yes_ask=D(".50"),
                          captured_at=AT, spot_time=AT), AT.timestamp() - 0.1)
        assert not entries and "trade filter" not in caplog.text
        scan.observe(dict(sent, strike=D("60000"), yes_bid=D(".44"), yes_ask=D(".50"),
                          captured_at=AT, spot_time=AT), AT.timestamp())
    else:
        live_hook.on_decision(sent)
    assert bool(entries) is should_trade
    assert [row[1] for row in skips] == ([] if should_trade else ["skip_filter:streak"])
    lines = [record.message for record in caplog.records if record.message.startswith("trade filter |")]
    assert len(lines) == (0 if mode == "off" else 1)
    if lines:
        assert "fired=['streak']" in lines[0]
        assert "action=" + ("trade" if should_trade else "skip") in lines[0]


def test_missing_skip_is_logged_and_shadow_never_blocks(skips, caplog):
    assert not sf.allow(decision(), "UP", settings(SKIP_FILTER_MISSING="skip"), sf.Inputs())
    assert skips[0][1] == "skip_filter:missing_streak,missing_range,missing_trend"
    assert sf.allow(decision(), "UP", sf.settings(dict(SKIP_FILTER="shadow", SKIP_FILTER_MISSING="skip")), sf.Inputs())
    assert len(skips) == 1
    assert "skip_filter_missing=streak,range,trend" in caplog.text
    assert "would_skip=true" in caplog.text
    caplog.clear()
    assert sf.allow(decision(), "UP", sf.settings(dict(SKIP_FILTER="shadow")), sf.Inputs())
    assert "skip_filter_missing=streak,range,trend" in caplog.text
    assert "would_skip=false" in caplog.text


def test_shared_preload_is_requested_once_and_unfinished_inputs_never_wait(monkeypatch, skips):
    rules = settings(SKIP_STREAK_MIN="0", SKIP_RANGE_PCT="0")
    clock = SimpleNamespace(now=lambda: AT - timedelta(seconds=6),
                            epoch=lambda: AT.timestamp() - 6)
    jobs, calls = [], []
    monkeypatch.setattr(sf, "_inputs", {})
    monkeypatch.setattr(sf, "_background", lambda name, target: jobs.append(target))
    monkeypatch.setattr(feeds, "minute_candles", lambda **kw: calls.append(kw) or {})
    inputs = sf.prepare(OPEN, 60, rules, clock)
    assert sf.prepare(OPEN, 60, rules, clock) is inputs
    assert sf.allow(decision(), "UP", rules, inputs)
    assert len(jobs) == 1 and not calls
    jobs[0]()
    assert [call["now"] for call in calls] == [clock.now()]
    clock.epoch = lambda: AT.timestamp()
    assert sf.prepare(OPEN + sf.MINUTE, 0, rules, clock) is None


def test_coinbase_request_keeps_wicks_and_ignores_out_of_window_buckets(monkeypatch):
    observed = []

    def get(path, params, timeout, code):
        observed.append((path, params, timeout))
        return [
            [AT.timestamp(), 59000, 61000, 60000, 60500, 12],
            [(AT + sf.MINUTE).timestamp(), 58000, 62000, 60000, 61000, 10],
            [(AT - sf.MINUTE).timestamp(), 59000, "nan", 60000, 60500, 1],
        ]

    monkeypatch.setattr(feeds, "coinbase_get", get)
    now = AT + timedelta(seconds=5)
    assert feeds.minute_candles(now, 180, 6) == {AT: feeds.Candle(D("59000"), D("61000"), D("60500"))}
    assert observed == [("/products/BTC-USD/candles", {
        "granularity": 60, "start": feeds.iso_z(AT - 180 * sf.MINUTE), "end": feeds.iso_z(now),
    }, 6)]


def test_history_is_series_specific_and_includes_pending_close(conn):
    store.init(conn)
    with conn, conn.cursor() as cur:
        cur.executemany("INSERT INTO markets VALUES (%s, %s, %s, %s, %s, %s)", [
            ("KXBTC15M-PREV", OPEN - sf.MARKET, OPEN, 60000, None, "closed"),
            ("KXBTC15M-OLDER", OPEN - 2 * sf.MARKET, OPEN - sf.MARKET, 59900, "yes", "settled"),
            ("OTHER-PREV", OPEN - sf.MARKET, OPEN, 60100, "no", "settled"),
            ("KXBTC15M-NOW", OPEN, OPEN + sf.MARKET, 60100, None, "active"),
        ])
    assert store.entry_filter_markets(conn, OPEN, 2) == {
        OPEN: (None, D("60000")), OPEN - sf.MARKET: ("yes", D("59900")),
    }


def test_enforced_skip_records_all_firing_rules_in_skip_log(conn, monkeypatch):
    store.init(conn)
    monkeypatch.setattr(sf, "_background", lambda name, target: target())
    inputs = sf.Inputs()
    inputs.markets[OPEN] = "yes", D("60000")
    candle = feeds.Candle(D("59900"), D("60000"), D("59900"))
    inputs.candles = AT, {AT - n * sf.MINUTE: candle for n in range(1, 181)}
    assert not sf.allow(decision(), "UP", settings(SKIP_STREAK_MIN="1"), inputs)
    with conn.cursor() as cur:
        cur.execute("SELECT ticker, reason, first_at FROM skip_log")
        assert cur.fetchall() == [(TICKER, "skip_filter:streak,range,trend", AT)]


def test_shadow_records_each_reached_mark_with_the_enforced_verdict(conn, monkeypatch, caplog):
    store.init(conn)
    caplog.set_level(logging.INFO, logger="btc15.live_hook")
    for key, value in dict(TRADE_SIGNAL="spot_vs_strike", SKIP_FILTER="shadow",
                           SKIP_FILTER_MISSING="skip", SKIP_STREAK_MIN="1").items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sf, "_background", lambda name, target: target())
    inputs = sf.Inputs()
    monkeypatch.setattr(sf, "_inputs", {OPEN: inputs})
    clock = SimpleNamespace(now=lambda: AT)
    scan = live_hook.new_scan(TICKER, OPEN.timestamp(), clock, (60, 61, 2, (60, 90)))
    entries = []
    scan.submit = lambda order, mark: entries.append(mark)
    observation = dict(decision(), strike=D("60000"), yes_bid=D(".30"), yes_ask=D(".35"),
                       captured_at=AT, spot_time=AT)
    scan.observe(observation, AT.timestamp())  # below the entry price band; input history missing
    inputs.markets[OPEN] = "yes", D("60000")
    later = AT + timedelta(seconds=30)
    clock.now = lambda: later
    scan.observe(dict(observation, yes_bid=D(".45"), yes_ask=D(".50"), captured_at=later,
                      spot_time=later), later.timestamp())
    assert entries == [90]
    with conn.cursor() as cur:
        cur.execute("""SELECT ticker, buy_mark_s, entry_eligible, direction, would_skip, fired, unavailable,
                              streak, streak_source FROM skip_filter_shadow ORDER BY buy_mark_s""")
        assert cur.fetchall() == [
            (TICKER, 60, False, "UP", True, [], ["streak", "range", "trend"], None, "unknown"),
            (TICKER, 90, True, "UP", True, ["streak"], ["range", "trend"], 1, "official"),
        ]
        cur.execute("SELECT count(*) FROM skip_log")
        assert cur.fetchone() == (0,)
    assert sum(record.message.startswith("trade filter |") for record in caplog.records) == 2



def test_flag_gate_check_uses_the_live_filter_on_the_side_at_60s(monkeypatch):
    import capture
    import late_entry
    opened = datetime(2027, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(sf, "settings", lambda environ=None: sf._settings(
        ("on", "trade", "4", "3", "20", "360")))
    inputs = sf.Inputs()
    inputs.markets = {opened - i * sf.MARKET: ("yes", D(100)) for i in range(4)}
    check = capture._flag_check(opened.timestamp(), inputs)
    row = dict(captured_at=opened + timedelta(seconds=60), spot=D(101))
    assert check("UP", row) == (["streak"], ["range", "trend"])      # four UP results in a row, no candles
    assert check("DOWN", row) == ([], ["range", "trend"])
    monkeypatch.setattr(sf, "settings", lambda environ=None: sf._settings(
        ("bogus", "trade", "4", "3", "20", "360")))
    assert capture._flag_check(opened.timestamp(), inputs)("UP", row) == ((), ("invalid_skip_filter_settings",))
    assert late_entry.FLAG_AT_S == 60



def test_flag_gate_preloads_inputs_even_when_the_early_filter_is_off(monkeypatch):
    monkeypatch.setattr(sf, "_background", lambda name, target: None)
    monkeypatch.setattr(sf, "_inputs", {})
    clock = SimpleNamespace(epoch=lambda: OPEN.timestamp())
    off = sf.settings(dict(SKIP_FILTER="off", SKIP_STREAK_MIN="4", SKIP_TREND_USD="360"))
    assert sf.prepare(OPEN, 60, off, clock) is None
    assert isinstance(sf.prepare(OPEN, 60, off, clock, force=True), sf.Inputs)
