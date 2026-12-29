import logging
from datetime import datetime, timezone
from decimal import Decimal

import pytest

import live_hook
import risk

OPEN = 1800000000


class Clock:
    def __init__(self):
        self.seconds = 0

    def now(self):
        return datetime.fromtimestamp(OPEN + self.seconds, timezone.utc)


def observation(clock, distance="50", bid="0.48", ask="0.50"):
    now = clock.now()
    return dict(spot=Decimal("50000") + Decimal(distance), strike=Decimal("50000"),
                yes_bid=Decimal(bid), yes_ask=Decimal(ask), captured_at=now, spot_time=now)


def scanner(config=(5, 120, 5, (30, 60, 90, 120))):
    clock = Clock()
    entries = []
    scan = live_hook.Scan("KXBTC15M-TEST", OPEN, clock, Decimal("50"), Decimal("180"),
                          risk.Settings(), config=config, submit=lambda d, mark: entries.append((d, mark)))
    return scan, clock, entries


def check(scan, clock, second, **row):
    clock.seconds = second
    scan.observe(observation(clock, **row), OPEN + second)


def test_price_lockout_survives_later_price_drop(caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    for second in (5, 10, 15):
        check(scan, clock, second, ask="0.61" if second == 10 else "0.50", bid="0.59" if second == 10 else "0.48")
    for second in range(20, 125, 5):
        check(scan, clock, second)
    assert entries == []
    assert caplog.text.count("reason=scan_lockout") == 1
    assert "seconds=10" in caplog.text and "side=yes" in caplog.text and "price_cents=61" in caplog.text


@pytest.fixture
def configured_scan(monkeypatch):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("MAX_ENTRY_CENTS", "80")
    monkeypatch.delenv("LOCKOUT_MAX_CENTS", raising=False)
    clock = Clock()
    return clock, lambda: live_hook.new_scan("KXBTC15M-TEST", OPEN, clock, (5, 10, 5, (15,)))


@pytest.mark.parametrize("threshold,ask,locked", [(None, "0.80", False), (None, "0.81", True),
                                                  ("70", "0.75", True), ("70", "0.70", False)])
def test_scan_lockout_threshold(configured_scan, monkeypatch, caplog, threshold, ask, locked):
    caplog.set_level(logging.INFO)
    if threshold is not None:
        monkeypatch.setenv("LOCKOUT_MAX_CENTS", threshold)
    clock, create_scan = configured_scan
    scan = create_scan()
    entries = []
    scan.submit = lambda _, mark: entries.append(mark)
    check(scan, clock, 5, bid=str(Decimal(ask) - Decimal("0.02")), ask=ask)
    check(scan, clock, 10)
    check(scan, clock, 15, bid="0.78", ask="0.80")
    assert entries == ([] if locked else [15])
    assert ("reason=scan_lockout" in caplog.text) == locked
    if locked:
        assert "lockout_max_cents=%s" % (threshold or "80") in caplog.text


@pytest.mark.parametrize("threshold", ["0", "100", "70.5", "invalid", ""])
def test_invalid_lockout_threshold_disables_scan(configured_scan, monkeypatch, caplog, threshold):
    monkeypatch.setenv("LOCKOUT_MAX_CENTS", threshold)
    _, create_scan = configured_scan
    assert create_scan() is None
    assert "LOCKOUT_MAX_CENTS" in caplog.text and "trading stays off" in caplog.text


def test_only_first_qualifying_30_second_mark_submits():
    scan, clock, entries = scanner()
    for second in range(5, 125, 5):
        check(scan, clock, second, distance="49" if second == 30 else "50")
    assert [mark for _, mark in entries] == [60]
    assert entries[0][0]["decision"] == "UP"


def test_price_below_minimum_waits_and_120_is_a_buy_mark():
    scan, clock, entries = scanner()
    for second in range(5, 125, 5):
        check(scan, clock, second, bid="0.37" if second < 120 else "0.48",
              ask="0.39" if second < 120 else "0.50")
    assert [mark for _, mark in entries] == [120]


def test_down_side_lockout_uses_no_ask(caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    check(scan, clock, 5, distance="-50", bid="0.39", ask="0.41")
    assert not entries and "side=no" in caplog.text and "price_cents=61" in caplog.text


def test_no_qualifying_entry_is_reported_at_120(caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    for second in range(5, 125, 5):
        check(scan, clock, second, distance="49")
    scan.finish()
    assert not entries and caplog.text.count("reason=scan_no_qualifying_entry") == 1


@pytest.mark.parametrize("second", [7, 30, 60])
def test_missed_initial_check_fails_closed(second, caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    check(scan, clock, second)
    assert scan.done and not entries and "reason=scan_missing_check" in caplog.text


def test_missing_observation_fails_closed(caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    clock.seconds = 5
    row = observation(clock)
    del row["strike"]
    scan.observe(row, OPEN + 5)
    assert scan.done and not entries and "reason=scan_data_unavailable" in caplog.text


def test_skipped_intermediate_check_fails_closed(caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    check(scan, clock, 5)
    check(scan, clock, 15)
    assert scan.done and not entries and "reason=scan_missing_check" in caplog.text


def test_slow_capture_cannot_fill_in_a_missed_check(caplog):
    caplog.set_level(logging.INFO)
    scan, clock, entries = scanner()
    clock.seconds = 8
    scan.observe(observation(clock), OPEN + 5)
    assert scan.done and not entries and "reason=scan_missing_check" in caplog.text


@pytest.mark.parametrize("interval", [5, 15])
def test_configured_single_60_second_buy_mark(interval):
    scan, clock, entries = scanner((interval, 60, interval, (60,)))
    for second in range(interval, 61, interval):
        check(scan, clock, second)
    assert [mark for _, mark in entries] == [60]


@pytest.mark.parametrize("interval", [5, 15])
def test_requested_variant_uses_configured_gap_and_price(interval):
    clock = Clock()
    entries = []
    rules = risk.Settings.from_env({"MAX_ENTRY_CENTS": "70"})
    scan = live_hook.Scan("KXBTC15M-TEST", OPEN, clock, Decimal("35"), Decimal("180"), rules,
                          config=(interval, 60, interval, (60,)), submit=lambda d, mark: entries.append((d, mark)))
    for second in range(interval, 61, interval):
        check(scan, clock, second, distance="35", bid="0.68", ask="0.70")
    assert [mark for _, mark in entries] == [60]


@pytest.mark.parametrize("interval", [5, 15])
def test_configured_single_mark_keeps_earlier_lockout(interval):
    scan, clock, entries = scanner((interval, 60, interval, (60,)))
    for second in range(interval, 61, interval):
        check(scan, clock, second, bid="0.59" if second == interval else "0.48",
              ask="0.61" if second == interval else "0.50")
    assert scan.done and not entries


@pytest.mark.parametrize("env", [
    {"LOCKOUT_INTERVAL_S": "0"},
    {"LOCKOUT_START_S": "60"},
    {"LOCKOUT_END_S": "900"},
    {"BUY_MARKS_S": "60,60"},
    {"BUY_MARKS_S": "61,60"},
    {"BUY_MARKS_S": "hello"},
    {"BUY_MARKS_S": "181"},
    {"BUY_MARKS_S": "60", "MAX_SECONDS_SINCE_OPEN": "59"},
])
def test_invalid_scan_configuration_fails_closed(env, caplog):
    assert live_hook.scan_config(env) is None
    assert "trading stays off" in caplog.text


def test_scan_configuration_accepts_requested_variant():
    assert live_hook.scan_config({"LOCKOUT_START_S": "15", "LOCKOUT_INTERVAL_S": "15",
                                  "LOCKOUT_END_S": "60", "BUY_MARKS_S": "60"}) == (15, 60, 15, (60,))
    assert live_hook.scan_config({}) == (5, 60, 5, (60,))
    assert live_hook.scan_config({"LOCKOUT_START_S": "0", "LOCKOUT_INTERVAL_S": "1000",
                                  "BUY_MARKS_S": "0,60"}) == (0, 60, 1000, (0, 60))


def test_custom_lockout_times_and_independent_buy_mark():
    scan, clock, entries = scanner((10, 55, 15, (60,)))
    for second in (10, 25, 40, 55, 60):
        check(scan, clock, second)
    assert [mark for _, mark in entries] == [60]


def test_custom_start_lockout_is_applied():
    scan, clock, entries = scanner((10, 55, 15, (60,)))
    check(scan, clock, 10)
    check(scan, clock, 25, bid="0.59", ask="0.61")
    for second in (40, 55, 60):
        check(scan, clock, second)
    assert not entries and scan.done


def test_buy_mark_outside_lockout_still_checks_price_band():
    scan, clock, entries = scanner((5, 10, 5, (15, 30)))
    for second in (5, 10):
        check(scan, clock, second)
    check(scan, clock, 15, bid="0.59", ask="0.61")
    check(scan, clock, 30)
    assert [mark for _, mark in entries] == [30]


def test_scan_mode_disables_normal_prediction_hook(monkeypatch):
    monkeypatch.setenv("ENTRY_MODE", "scan")
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setattr(live_hook, "_on_decision", lambda *args: pytest.fail("normal hook must not trade"))
    assert live_hook.on_decision({"ticker": "KXBTC15M-TEST"}) is None


def test_invalid_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("ENTRY_MODE", "typo")
    monkeypatch.setattr(live_hook, "_on_decision", lambda *args: pytest.fail("invalid mode must not trade"))
    assert live_hook.on_decision({"ticker": "KXBTC15M-TEST"}) is None
