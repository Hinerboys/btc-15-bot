import copy
import logging
import sys
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest
import requests

import bot
import live_hook
import trader as tr
from fake_exchange import NEXT_TICKER, TICKER
from test_trader import ENV_NAMES, Rig, _drop_postgres_schemas, decision, refuse_dns  # noqa: F401

HOOK_ENV = ("TRADE_SIGNAL", "SPOT_STRIKE_MIN_DISTANCE", "MAX_SECONDS_SINCE_OPEN", "ENTRY_MODE", "LOCKOUT_MAX_CENTS")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    """No variable of the machine running the tests may reach the hook, and no real database can be reached."""
    for name in ENV_NAMES + HOOK_ENV + ("DATABASE_URL",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tr, "_default", None)
    monkeypatch.setattr(live_hook, "_import_logged", None)
    monkeypatch.setattr(requests.Session, "request", refuse_dns)


class FakeTrader:
    """Stands in for the trader module and records what the hook hands it."""

    def __init__(self):
        self.loads = self.managed = 0
        self.entered = []
        self.result = tr.EntryResult("paper", "", TICKER, mode="paper")

    def enter_decision(self, d):
        self.entered.append(d)
        return self.result

    def manage(self, now=None):
        self.managed += 1
        return {"orders": 0, "cancels": 0, "reconciled": 0}


@pytest.fixture
def fake(monkeypatch):
    module = FakeTrader()

    def load():
        module.loads += 1
        return module

    monkeypatch.setattr(live_hook, "_import_trader", load)
    return module


def hook(**over):
    """The dict bot.save hands to bot.hand_to_trader: strike_distance is spot minus strike."""
    return decision(**dict({"strike_distance": D("11.84")}, **over))


def traded(module):
    return [d["decision"] for d in module.entered]


# ---- the settings

@pytest.mark.parametrize("value", [None, "", "   ", "off", "OFF", " Off "])
def test_trading_is_off_unless_the_variable_says_otherwise(value, caplog):
    env = {} if value is None else {"TRADE_SIGNAL": value}
    assert live_hook.settings(env)[0] == "off"
    assert live_hook.settings(dict(env, SPOT_STRIKE_MIN_DISTANCE="junk", MAX_SECONDS_SINCE_OPEN="0"))[0] == "off"
    assert caplog.records == [], "off is a normal setting and says nothing"


@pytest.mark.parametrize("value,signal", [("scorer", "scorer"), (" SCORER ", "scorer"),
                                          ("spot_vs_strike", "spot_vs_strike"), ("Spot_Vs_Strike", "spot_vs_strike")])
def test_the_signals_and_their_defaults(value, signal):
    assert live_hook.settings({"TRADE_SIGNAL": value}) == (signal, D(15), D(180))
    assert live_hook.settings({"TRADE_SIGNAL": value, "SPOT_STRIKE_MIN_DISTANCE": " 25.5 ",
                               "MAX_SECONDS_SINCE_OPEN": "90"}) == (signal, D("25.5") if signal == "spot_vs_strike"
                                                                    else D(15), D(90))


@pytest.mark.parametrize("value", ["on", "true", "1", "live", "up", "spot-vs-strike", "scorer,spot_vs_strike"])
def test_an_unknown_signal_is_off_and_the_error_names_the_variable(value, caplog, fake):
    assert live_hook.settings({"TRADE_SIGNAL": value})[0] == "off"
    [error] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "TRADE_SIGNAL" in error and value[:10] in error
    assert live_hook.on_decision(hook(), {"TRADE_SIGNAL": value}) is None
    assert fake.loads == 0 and fake.entered == []


@pytest.mark.parametrize("name,signal", [("SPOT_STRIKE_MIN_DISTANCE", "spot_vs_strike"),
                                         ("MAX_SECONDS_SINCE_OPEN", "scorer"),
                                         ("MAX_SECONDS_SINCE_OPEN", "spot_vs_strike")])
@pytest.mark.parametrize("value", ["abc", "0", "-5", "0.0", "nan", "NaN", "inf", "-Infinity", "1,5"])
def test_a_bad_number_turns_trading_off_instead_of_using_a_default(name, signal, value, caplog, fake):
    env = {"TRADE_SIGNAL": signal, name: value}
    assert live_hook.settings(env)[0] == "off"
    [error] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert name in error
    assert live_hook.on_decision(hook(), env) is None
    assert fake.loads == 0 and fake.entered == []


def test_the_distance_setting_is_only_judged_when_it_is_used(caplog):
    assert live_hook.settings({"TRADE_SIGNAL": "scorer", "SPOT_STRIKE_MIN_DISTANCE": "junk"})[0] == "scorer"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# ---- what reaches the trader

@pytest.mark.parametrize("value", [None, "off", "nonsense"])
def test_with_trading_off_the_trader_is_not_even_loaded(monkeypatch, fake, value):
    if value is not None:
        monkeypatch.setenv("TRADE_SIGNAL", value)
    for own in ("UP", "DOWN", "STAY"):
        assert bot.hand_to_trader(hook(decision=own)) is None
    assert fake.loads == 0 and fake.entered == []


@pytest.mark.parametrize("own", ["UP", "DOWN", "SIDEWAYS", None])
def test_scorer_hands_over_the_hooks_own_decision_unchanged(monkeypatch, fake, own):
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    sent = hook(decision=own, strike_distance=D("-500"))
    assert bot.hand_to_trader(sent) is fake.result
    [entered] = fake.entered
    assert entered == sent and entered["decision"] == own, "the trader judges a value it cannot use, not the hook"


@pytest.mark.parametrize("own", ["STAY", " stay "])
def test_stay_never_reaches_the_trader(monkeypatch, fake, caplog, own):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    assert bot.hand_to_trader(hook(decision=own)) is None
    assert fake.loads == 0 and fake.entered == []
    assert "trade skip | reason=stay | ticker=%s | signal=scorer" % TICKER in caplog.text


@pytest.mark.parametrize("own", ["UP", "DOWN", "STAY"])
@pytest.mark.parametrize("distance,expected", [
    (D("80"), "UP"), (D("15"), "UP"), (D("14.99"), None), (D("0"), None), (D("-14.99"), None), (D("-15"), "DOWN"),
    (D("-80"), "DOWN"), (15, "UP"), (-15.0, "DOWN"), (14.9, None), (-14.9, None), (None, None), (D("NaN"), None),
    (float("inf"), None), ("80", None), (True, None)])
def test_spot_vs_strike_trades_the_side_of_the_strike_and_ignores_the_scorer(monkeypatch, fake, own, distance,
                                                                             expected):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    live_hook.on_decision(hook(decision=own, strike_distance=distance))
    assert traded(fake) == ([] if expected is None else [expected])


@pytest.mark.parametrize("distance,expected", [(D("49.99"), None), (D("50"), "UP"), (D("-49.99"), None),
                                               (D("-50"), "DOWN"), (None, None)])
def test_the_minimum_distance_is_configurable(monkeypatch, fake, distance, expected):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("SPOT_STRIKE_MIN_DISTANCE", "50")
    live_hook.on_decision(hook(strike_distance=distance))
    assert traded(fake) == ([] if expected is None else [expected])


def test_a_distance_below_the_minimum_and_an_unknown_strike_are_logged_with_their_reasons(monkeypatch, fake, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    live_hook.on_decision(hook(strike_distance=D("3")))
    live_hook.on_decision(hook(strike_distance=None))
    assert "trade skip | reason=near_strike | ticker=%s | signal=spot_vs_strike | strike_distance=3 | min=15" % TICKER \
        in caplog.text
    assert "trade skip | reason=no_strike | ticker=%s | signal=spot_vs_strike | strike_distance=None" % TICKER \
        in caplog.text
    assert fake.entered == []


def test_a_decision_without_a_strike_distance_key_is_a_skip_not_an_error(monkeypatch, fake):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    sent = hook()
    del sent["strike_distance"]
    assert live_hook.on_decision(sent) is None and fake.entered == []


@pytest.mark.parametrize("signal", ["scorer", "spot_vs_strike"])
@pytest.mark.parametrize("seconds", [180.001, 181, D("1000"), None, "100", float("nan"), float("inf"), -1, True])
def test_a_late_or_untimed_decision_is_skipped_and_logged(monkeypatch, fake, caplog, signal, seconds):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("TRADE_SIGNAL", signal)
    assert live_hook.on_decision(hook(strike_distance=D("80"), seconds_since_open=seconds)) is None
    assert fake.loads == 0 and fake.entered == []
    assert "trade skip | reason=late_decision | ticker=%s | signal=%s" % (TICKER, signal) in caplog.text


@pytest.mark.parametrize("signal", ["scorer", "spot_vs_strike"])
def test_a_decision_that_says_nothing_about_its_age_is_skipped(monkeypatch, fake, caplog, signal):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("TRADE_SIGNAL", signal)
    sent = hook(strike_distance=D("80"))
    del sent["seconds_since_open"]
    assert live_hook.on_decision(sent) is None and fake.entered == []
    assert "trade skip | reason=late_decision | ticker=%s" % TICKER in caplog.text


@pytest.mark.parametrize("seconds", [0, 0.0, 60, 179.9, 180, 180.0, D("180")])
def test_a_decision_within_the_limit_is_traded(monkeypatch, fake, seconds):
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    live_hook.on_decision(hook(seconds_since_open=seconds))
    assert traded(fake) == ["UP"]


@pytest.mark.parametrize("seconds,expected", [(60, ["UP"]), (60.5, []), (61, [])])
def test_the_age_limit_is_configurable(monkeypatch, fake, seconds, expected):
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    monkeypatch.setenv("MAX_SECONDS_SINCE_OPEN", "60")
    live_hook.on_decision(hook(seconds_since_open=seconds))
    assert traded(fake) == expected


def test_the_hooks_dict_is_never_changed_and_the_trader_gets_a_copy(monkeypatch, fake):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    sent = hook(decision="UP", strike_distance=D("-80"))
    before = copy.deepcopy(sent)
    live_hook.on_decision(sent)
    [entered] = fake.entered
    assert entered["decision"] == "DOWN" and entered is not sent
    assert sent == before and sent["decision"] == "UP"
    assert "contracts" not in entered
    assert "tier" not in entered
    assert {k: v for k, v in entered.items() if k not in ("decision", "contracts")} == \
        {k: v for k, v in sent.items() if k != "decision"}


@pytest.mark.parametrize("distance", [D("15"), D("-24.99"), D("25"), D("-34.99"), D("35"),
                                      D("-49.99"), D("50"), D("-64.99"), D("65"), D("-400")])
def test_spot_vs_strike_uses_configured_contracts_at_every_gap(monkeypatch, fake, distance):
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    live_hook.on_decision(hook(strike_distance=distance))
    [entered] = fake.entered
    assert "contracts" not in entered
    assert "tier" not in entered
    assert entered["decision"] == ("UP" if distance > 0 else "DOWN")


@pytest.mark.parametrize("distance,contracts", [(D("15"), 1), (D("-15"), 2), (D("90"), 5), (D("-90"), 51)])
def test_spot_vs_strike_uses_contracts_per_market(tmp_path, monkeypatch, distance, contracts):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=contracts)
    rig.ex.balances[2] = D("100")
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    result = bot.hand_to_trader(hook(strike_distance=distance))
    assert result.status == "placed" and result.entry == "taker" and result.cap == 60
    [create] = rig.ex.creates()
    assert create.body["count"] == "%d.00" % contracts and create.body["post_only"] is False
    assert rig.order()["direction"] == ("UP" if distance > 0 else "DOWN")


def test_scorer_signal_keeps_the_configured_size(monkeypatch, fake):
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    live_hook.on_decision(hook(strike_distance=D("90")))
    [entered] = fake.entered
    assert "contracts" not in entered


def test_scan_mark_reaches_existing_taker_order_path(tmp_path, monkeypatch):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("ENTRY_MODE", "scan")
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    opened = rig.ex.clock() - 60

    class Clock:
        seconds = 0

        def now(self):
            return datetime.fromtimestamp(opened + self.seconds, timezone.utc)

    class ImmediateThread:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(live_hook.threading, "Thread", ImmediateThread)
    clock = Clock()
    scan = live_hook.Scan(TICKER, opened, clock, D("50"), D("180"), rig.t.settings)
    for second in range(5, 61, 5):
        clock.seconds = second
        now = clock.now()
        scan.observe(dict(spot=D("50050"), strike=D("50000"), yes_bid=D("0.47"), yes_ask=D("0.49"),
                          captured_at=now, spot_time=now), opened + second)
    [create] = rig.ex.creates()
    assert (create.body["count"], create.body["price"], create.body["post_only"]) == ("5.00", "0.4900", False)
    assert rig.order()["status"] == "filled"


@pytest.mark.parametrize("threshold,expected", [(None, "80"), ("70", "70"), ("100", "invalid")])
def test_scan_startup_reports_active_schedule(monkeypatch, caplog, threshold, expected):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("ENTRY_MODE", "scan")
    monkeypatch.setenv("LOCKOUT_START_S", "10")
    monkeypatch.setenv("LOCKOUT_END_S", "55")
    monkeypatch.setenv("LOCKOUT_INTERVAL_S", "15")
    monkeypatch.setenv("BUY_MARKS_S", "60")
    monkeypatch.setenv("MAX_ENTRY_CENTS", "80")
    if threshold is not None:
        monkeypatch.setenv("LOCKOUT_MAX_CENTS", threshold)
    live_hook.startup()
    assert ("BTC_ENTRY_MODE=scan | BTC_LOCKOUT_START_S=10 | BTC_LOCKOUT_END_S=55 | BTC_LOCKOUT_INTERVAL_S=15 "
            "| BTC_ENTRY_BUY_MARKS_S=60") in caplog.text
    assert any(line.startswith("trade hook | BTC_ENTRY_SIGNAL=") and "BTC_LOCKOUT_MAX_PRICE_CENTS=%s |" % expected in line
               for line in caplog.messages)


def test_the_result_is_logged_in_one_line(monkeypatch, fake, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    fake.result = tr.EntryResult("skipped", "quote_stale", TICKER, entry="taker", cap=60)
    live_hook.on_decision(hook(decision="STAY", strike_distance=D("-80")))
    assert ("trade signal | ticker=%s | signal=spot_vs_strike | direction=DOWN | contracts_requested=default | "
            "entry=taker | cap=60 | "
            "spot=87012.34 | strike=87000.50 | strike_distance=-80 "
            "| result=skipped (quote_stale)" % TICKER) in [r.getMessage() for r in caplog.records]


# ---- nothing here can stop the bot

@pytest.mark.parametrize("junk", [None, [], "UP", 42])
def test_a_decision_that_is_not_a_dict_is_skipped_without_an_error(monkeypatch, fake, junk):
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    assert live_hook.on_decision(junk) is None
    assert fake.entered == []


def test_a_trader_that_cannot_be_imported_cannot_stop_anything(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "trader", None)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    assert bot.hand_to_trader(hook()) is None
    assert live_hook.manage() is None
    live_hook.startup()
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "cannot be imported" in errors[0] and "predictions continue" in errors[0]


def test_an_import_failure_is_repeated_in_the_log_only_now_and_then(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "trader", None)
    now = [1000.0]
    monkeypatch.setattr(live_hook, "_monotonic", lambda: now[0])
    for _ in range(5):
        assert live_hook.manage() is None
        now[0] += 20
    assert len(caplog.records) == 1
    now[0] += live_hook.IMPORT_LOG_EVERY_S
    live_hook.manage()
    assert len(caplog.records) == 2


def test_a_bug_that_breaks_the_import_is_not_allowed_to_escape(monkeypatch, caplog):
    def broken():
        raise RuntimeError("a typo in trading code")

    monkeypatch.setattr(live_hook, "_import_trader", broken)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    assert live_hook.on_decision(hook()) is None and live_hook.manage() is None
    assert "RuntimeError: a typo in trading code" in caplog.text


def test_a_trader_that_raises_cannot_stop_anything(monkeypatch, fake, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    monkeypatch.setattr(fake, "enter_decision", boom)
    monkeypatch.setattr(fake, "manage", boom)
    assert live_hook.on_decision(hook()) is None
    assert live_hook.manage() is None
    assert "trade hook | failed | ticker=%s" % TICKER in caplog.text and "trade hook | manage failed" in caplog.text


@pytest.mark.parametrize("value", [None, "off", "scorer", "spot_vs_strike", "nonsense"])
def test_manage_runs_whatever_the_signal_is(monkeypatch, fake, value):
    if value is not None:
        monkeypatch.setenv("TRADE_SIGNAL", value)
    assert live_hook.manage() == {"orders": 0, "cancels": 0, "reconciled": 0}
    assert fake.managed == 1


# ---- the boot report

@pytest.mark.parametrize("buffer", ["0", "2"])
def test_startup_reports_the_setup_and_never_a_secret(monkeypatch, caplog, buffer):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    monkeypatch.setenv("ENTRY_BUFFER_CENTS", buffer)
    monkeypatch.setenv("KALSHI_API_KEY_ID", "key-id-9f3a7c")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----\nsecretsecret\n-----END PRIVATE KEY-----")
    live_hook.startup()
    assert ("trade hook | BTC_ENTRY_SIGNAL=spot_vs_strike | BTC_ENTRY_MODE=single | "
            "BTC_ENTRY_MAX_SECONDS_SINCE_OPEN=180 | BTC_ENTRY_MIN_STRIKE_GAP_USD=15 "
            "| mode=paper | kalshi_key=set") in caplog.text
    assert "trade rules | BTC_SAFETY_LIVE=0 | BTC_SAFETY_KILL_SWITCH=off" in caplog.text
    assert "trade rules |" in caplog.text and "BTC_ENTRY_MAX_PRICE_CENTS=60" in caplog.text
    assert "BTC_EXECUTION_PRICE_BUFFER_CENTS=%s" % buffer in caplog.text
    assert "key-id-9f3a7c" not in caplog.text and "secretsecret" not in caplog.text


def test_startup_says_when_the_defaults_leave_trading_off_and_the_key_missing(caplog):
    caplog.set_level(logging.DEBUG)
    live_hook.startup()
    assert "trade hook | BTC_ENTRY_SIGNAL=off | BTC_ENTRY_MODE=single | mode=paper | kalshi_key=missing" in caplog.text
    assert ("BTC_SKIP_MODE=off | BTC_SKIP_MISSING_DATA=trade | BTC_SKIP_STREAK_MIN=3 | "
            "BTC_SKIP_RANGE_HOURS=3 | BTC_SKIP_RANGE_PCT=20 | BTC_SKIP_TREND_USD=150") in caplog.text
    assert "trade late rules | BTC_LATE_MODE=off" in caplog.text


def test_startup_shows_percent_sizes_as_configured(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, live=False, client=False, BTC_ENTRY_CONTRACTS="5%")
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("BTC_LATE_CONTRACTS", "2.50%")
    monkeypatch.setenv("BTC_LATE_CONTRACTS_70", "1%")
    monkeypatch.setenv("BTC_LATE_CONTRACTS_SNIPER", "4%")
    live_hook.startup()
    assert "trade safety | Early size=5% |" in caplog.text
    assert "Late 80=2.50% | Late 70=1% | Sniper=4%" in caplog.text


def test_startup_logs_effective_late_settings(monkeypatch, caplog):
    settings = {
        "BTC_LATE_MODE": "on", "BTC_LATE_CONTRACTS": "12", "BTC_LATE_MIN_REST_S": "7",
        "BTC_LATE_CONTRACTS_80": "9", "BTC_LATE_CONTRACTS_70": "8", "BTC_LATE_PRICE_BUFFER_CENTS": "2",
        "BTC_LATE_LEADER_ENABLED": "0", "BTC_LATE_LEADER_START_S_TO_CLOSE": "280",
        "BTC_LATE_LEADER_END_S_TO_CLOSE": "130", "BTC_LATE_LEADER_MIN_PRICE_CENTS": "78",
        "BTC_LATE_LEADER_MAX_PRICE_CENTS": "91", "BTC_LATE_LEADER_RANGE_WINDOW_S": "175",
        "BTC_LATE_LEADER_MAX_RANGE_USD": "51", "BTC_LATE_LEADER_RANGE_MIN_SPOTS": "22",
        "BTC_LATE_LEADER_RANGE_MAX_START_GAP_S": "11", "BTC_LATE_SNIPER_ENABLED": "1",
        "BTC_LATE_SNIPER_TARGET_S_TO_CLOSE": "65", "BTC_LATE_SNIPER_TOLERANCE_S": "7",
        "BTC_LATE_SNIPER_MAX_STRIKE_GAP_USD": "21", "BTC_LATE_SNIPER_MIN_PRICE_CENTS": "52",
        "BTC_LATE_SNIPER_MAX_PRICE_CENTS": "94", "BTC_LATE_ANTISPIKE_CENTS": "15",
        "BTC_LATE_ANTISPIKE_SCOPE": "market", "BTC_LATE_SKIP_FLAGGED_SIDE": "on",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    with caplog.at_level(logging.DEBUG):
        live_hook.startup()
    [line] = [message for message in caplog.messages if message.startswith("trade late rules |")]
    assert dict(field.split("=", 1) for field in line.split(" | ")[1:]) == dict(
        settings, BTC_LATE_LEADER_ENABLED="off", BTC_LATE_SNIPER_ENABLED="on", BTC_LATE_LEADER70_ENABLED="on",
        BTC_LATE_CONTRACTS_SNIPER="12")
    assert ("trade late setup | BTC_LATE_MODE=on | Late 80=off | Late 70=8 | Sniper=12 | "
            "BTC_LATE_PRICE_BUFFER_CENTS=2 | Late 80 antispike=15 (market) | Late 80 flagged side=on") in caplog.messages
    assert all("BTC_LATE_SNIPER_MIN_PRICE_CENTS" not in r.message
               for r in caplog.records if r.levelno == logging.INFO)


def test_startup_does_not_report_invalid_late_settings_as_armed(monkeypatch, caplog):
    monkeypatch.setenv("BTC_LATE_MODE", "on")
    monkeypatch.setenv("BTC_LATE_CONTRACTS", "0")
    with caplog.at_level(logging.INFO):
        live_hook.startup()
    assert "BTC_LATE_CONTRACTS must be between" in caplog.text
    assert "late entry disabled" in caplog.text
    assert "BTC_LATE_MODE=on" not in caplog.text


def test_startup_says_so_when_the_trading_settings_are_invalid(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("LIVE", "maybe")
    live_hook.startup()
    assert "trade setup | invalid_settings" in caplog.text
    assert [r for r in caplog.records if r.levelno == logging.ERROR and "LIVE" in r.getMessage()]


def test_startup_cannot_raise(monkeypatch):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(live_hook, "_load_trader", broken)
    live_hook.startup()


def test_startup_logs_existing_live_totals_once(tmp_path, monkeypatch, caplog):
    rig = Rig(tmp_path, live=False, client=False)
    monkeypatch.setattr(tr, "_default", rig.t)
    caplog.set_level(logging.INFO)
    live_hook.startup()
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("trade totals |")] == [
        f"trade totals | {label} | 0 trades | W/L 0/0 (N/A) | P&L +$0.00 | 0 contracts filled"
        for label in ("All-time", "Early", "Late 80", "Late 70", "Sniper")] + [
        "trade totals | Today | net +$0.00 | limit off | since Dec 23 9:00 PM PST"]


# ---- through bot.hand_to_trader into the real trader, on the fake exchange (no network)

def test_a_paper_decision_becomes_a_paper_row(tmp_path, monkeypatch):
    rig = Rig(tmp_path, live=False, client=False)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    sent = hook(decision="UP")
    before = copy.deepcopy(sent)
    result = bot.hand_to_trader(sent)
    assert (result.status, result.mode, result.ticker) == ("paper", "paper", TICKER)
    row = rig.order()
    assert (row["mode"], row["status"], row["direction"], row["outcome"], row["book_side"], row["price_cents"]) == (
        "paper", "paper", "UP", "yes", "bid", 49)
    assert row["exchange_order_id"] is None and rig.ex.log == []
    assert sent == before
    assert bot.hand_to_trader(hook()).reason == "already_attempted"
    assert len(rig.sql("SELECT * FROM trader_orders")) == 1


def test_spot_vs_strike_can_trade_against_the_scorer(tmp_path, monkeypatch):
    rig = Rig(tmp_path, live=False, client=False)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    assert bot.hand_to_trader(hook(decision="UP", strike_distance=D("-40"))).status == "paper"
    row = rig.order()
    assert (row["direction"], row["outcome"], row["book_side"], row["price_cents"], row["yes_price_cents"]) == (
        "DOWN", "no", "ask", 53, 47)
    assert bot.hand_to_trader(hook(ticker=NEXT_TICKER, decision="STAY", strike_distance=D("40"))).status == "paper"
    assert rig.order(NEXT_TICKER)["direction"] == "UP"


def test_price_band_skip_includes_checked_no_ask_for_spot_signal(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, live=False, client=False)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "spot_vs_strike")
    result = bot.hand_to_trader(hook(strike_distance=D("-73.24"), yes_bid=D("0.34"), yes_ask=D("0.35")))
    assert (result.status, result.reason) == ("skipped", "price_out_of_band")
    assert ("outcome=no | entry=taker | price_cents=66 | yes_bid_cents=34 | yes_ask_cents=35 | "
            "min_cents=40 | cap_cents=60 | band_reason=above_cap") in caplog.text
    assert "result=skipped (price_out_of_band)" in caplog.text
    assert not rig.sql("SELECT * FROM trader_orders")


def test_a_missing_quote_is_left_to_the_trader_to_refuse(tmp_path, monkeypatch):
    rig = Rig(tmp_path, live=False, client=False)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    for quote in (dict(yes_bid=None, yes_ask=None), dict(yes_bid=None), dict(yes_ask=None)):
        result = bot.hand_to_trader(hook(**quote))
        assert (result.status, result.reason) == ("skipped", "no_quote")
    assert rig.sql("SELECT * FROM trader_orders") == []


def test_with_no_variables_set_nothing_is_traded_even_when_every_guard_would_pass(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    monkeypatch.setattr(tr, "_default", rig.t)
    for own in ("UP", "DOWN"):
        assert bot.hand_to_trader(hook(decision=own, strike_distance=D("80"))) is None
    assert rig.sql("SELECT * FROM trader_orders") == [] and rig.ex.log == []
    assert live_hook.manage() == {"orders": 0, "cancels": 0, "reconciled": 0}
    assert rig.ex.log == [], "housekeeping with nothing open makes no call"


@pytest.mark.parametrize("signal,over,side,price", [
    ("scorer", dict(decision="UP"), "bid", "0.4900"),
    ("scorer", dict(decision="DOWN"), "ask", "0.4700"),
    ("spot_vs_strike", dict(decision="STAY", strike_distance=D("25")), "bid", "0.4900"),
    ("spot_vs_strike", dict(decision="UP", strike_distance=D("-25")), "ask", "0.4700")])
def test_live_entries_are_immediate_takers_and_reconcile(tmp_path, monkeypatch, signal, over, side, price):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=3 if signal == "spot_vs_strike" else 1)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", signal)
    result = bot.hand_to_trader(hook(**over))
    assert (result.status, result.mode) == ("placed", "live")
    (create,) = rig.ex.creates()
    expected_count = "3.00" if signal == "spot_vs_strike" else "1.00"
    assert (create.body["side"], create.body["price"], create.body["count"], create.body["post_only"]) == (
        side, price, expected_count, False)
    assert rig.order()["status"] == "filled"
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert live_hook.manage()["reconciled"] == 1
    assert rig.order()["reconciled_at"] is not None
    assert len(rig.ex.creates()) == 1


@pytest.mark.parametrize("value", [None, "off", "nonsense"])
def test_live_with_trading_off_sends_nothing(tmp_path, monkeypatch, value):
    rig = Rig(tmp_path)
    monkeypatch.setattr(tr, "_default", rig.t)
    if value is not None:
        monkeypatch.setenv("TRADE_SIGNAL", value)
    assert bot.hand_to_trader(hook(strike_distance=D("80"))) is None
    assert rig.ex.creates() == [] and rig.sql("SELECT * FROM trader_orders") == []


def test_live_a_decision_made_long_after_the_open_is_not_traded(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    assert bot.hand_to_trader(hook(seconds_since_open=D("181"))) is None
    assert rig.ex.creates() == [] and rig.sql("SELECT * FROM trader_orders") == []
    assert "trade skip | reason=late_decision | ticker=%s" % TICKER in caplog.text


def test_live_the_traders_own_guards_still_apply_behind_the_hook(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    monkeypatch.setattr(tr, "_default", rig.t)
    monkeypatch.setenv("TRADE_SIGNAL", "scorer")
    stale = bot.hand_to_trader(hook(spot_age_s=16.0))
    assert (stale.status, stale.reason) == ("skipped", "spot_stale")
    rig.t.kill()
    halted = bot.hand_to_trader(hook())
    assert (halted.status, halted.reason) == ("halted", "kill_switch")
    assert rig.ex.creates() == []
