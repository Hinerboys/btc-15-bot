import logging
from decimal import Decimal as D

import pytest

import late_entry as late
import live_hook
import risk
import store
from pgtest import conn, db_url  # noqa: F401
from settings_env import Environment


def snapshot(at, spot=1001, *, bid="0.84", ask="0.85", strike=1000):
    return dict(seconds_from_open=at, spot=spot, yes_bid=bid, yes_ask=ask,
                strike=strike, strike_known=strike is not None, spot_age_s=1)


def evaluator(**values):
    return late.Evaluator(late.Settings.from_env({"BTC_LATE_MODE": "shadow", **values}))


@pytest.mark.parametrize("value", ["-1", "11", "2.5"])
def test_price_buffer_requires_whole_cents_in_range(value):
    with pytest.raises(ValueError, match="BTC_LATE_PRICE_BUFFER_CENTS must be between 0 and 10"):
        late.Settings.from_env({"BTC_LATE_PRICE_BUFFER_CENTS": value})


def test_late_percentage_fallback_and_70_opt_in():
    env = {"BTC_LATE_CONTRACTS": "2.50%"}
    settings = late.Settings.from_env(env)
    assert settings.size_for("leader") == settings.size_for("sniper")
    assert settings.describe()["BTC_LATE_CONTRACTS_80"] == "2.50%"
    assert not settings.leader70.enabled
    opted_in = late.Settings.from_env(dict(env, BTC_LATE_LEADER70_ENABLED="on"))
    assert opted_in.leader70.enabled and opted_in.size_for("leader70") == settings.size_for("sniper")


@pytest.mark.parametrize("override,expected", [
    ({}, (12, 0, 12)),
    ({"BTC_LATE_LEADER70_ENABLED": "on"}, (12, 12, 12)),
    ({"BTC_LATE_LEADER70_ENABLED": "on", "BTC_LATE_CONTRACTS_70": "0"}, (12, 0, 12)),
    ({"BTC_LATE_CONTRACTS_80": "4", "BTC_LATE_CONTRACTS_70": "5"}, (4, 5, 12)),
    ({"BTC_LATE_CONTRACTS_SNIPER": "3"}, (12, 0, 3)),
])
def test_per_rule_sizes_and_opt_in(override, expected):
    s = late.Settings.from_env({"BTC_LATE_MODE": "on", "BTC_LATE_CONTRACTS": "12", **override})
    assert tuple(s.size_for(rule) for rule in ("leader", "leader70", "sniper")) == expected
    assert s.leader70.enabled == bool(expected[1])


@pytest.mark.parametrize("at,price", [(810, "0.70"), (855, "0.80")])
def test_leader70_fires_at_inclusive_edges_without_calm_history(at, price):
    ev = evaluator(BTC_LATE_CONTRACTS_70="4", BTC_LATE_LEADER_ENABLED="off", BTC_LATE_SNIPER_ENABLED="off")
    assert ev.observe(snapshot(809, ask="0.75")) == []
    if at != 810:
        assert ev.observe(snapshot(810, ask="0.699")) == []
    [v] = ev.observe(snapshot(at, ask=price))
    assert (v.rule, v.reason, v.ask, v.width) == ("leader70", "trigger", D(price), None)
    assert ev.observe(snapshot(at + 1, ask="0.75")) == []


def test_leader70_does_not_evaluate_by_default_or_enter_after_window():
    default = evaluator(BTC_LATE_LEADER_ENABLED="off", BTC_LATE_SNIPER_ENABLED="off")
    assert default.observe(snapshot(810, ask="0.75")) == default.advance(900) == []
    enabled = evaluator(BTC_LATE_CONTRACTS_70="2", BTC_LATE_LEADER_ENABLED="off", BTC_LATE_SNIPER_ENABLED="off")
    assert enabled.observe(snapshot(856, ask="0.75"))[0].reason == "missing_snapshots"


@pytest.mark.parametrize("at,ask", [(600, "0.80"), (780, "0.90")])
def test_leader_inclusive_window_and_ask_boundaries(at, ask):
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off")
    for t in range(at - 170, at, 5):
        assert ev.observe(snapshot(t, ask="0.79")) == []
    [v] = ev.observe(snapshot(at, ask=ask))
    assert (v.rule, v.reason, v.ask, v.width) == ("leader", "trigger", D(ask), 0)
    assert ev.observe(snapshot(at + 1)) == []


@pytest.mark.parametrize("start,high,reason", [(430, 1054, "no_trigger"), (431, 1053, "missing_range"),
                                              (430, 1053, "trigger")])
def test_leader_requires_strict_calm_range_and_old_enough_history(start, high, reason):
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off")
    for t in range(start, 600, 5):
        ev.observe(snapshot(t, high if t == start else 1001, ask="0.79"))
    verdicts = ev.observe(snapshot(600)) or ev.advance(781)
    assert verdicts[0].reason == reason


def test_leader_requires_enough_spots_even_if_oldest_is_present():
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off")
    for t in range(420, 600, 10):  # 18 previous spots
        ev.observe(snapshot(t))
    assert ev.observe(snapshot(600)) == []
    assert ev.advance(781)[0].reason == "missing_range"


@pytest.mark.parametrize("spot,bid,ask,reason,chosen", [
    (1020, "0.49", "0.50", "gap_too_wide", D("0.50")),
    (1000, "0.49", "0.50", "no_leader", None),
    (1001, "0.49", "0.50", "trigger", D("0.50")),
    (981, "0.05", "0.06", "trigger", D("0.95")),
    (1001, "0.48", None, "missing_quote", None),
    (1001, "0.48", "0.49", "out_of_range", D("0.49")),
])
def test_sniper_tie_uses_earlier_snapshot_even_if_it_cannot_trade(spot, bid, ask, reason, chosen):
    ev = evaluator(BTC_LATE_LEADER_ENABLED="off")
    assert ev.observe(snapshot(834, spot, bid=bid, ask=ask)) == []
    [v] = ev.observe(snapshot(846, 1002, bid="0.60", ask="0.61"))
    assert (v.reason, v.ask, v.row["seconds_from_open"]) == (reason, chosen, 834)


def test_sniper_waits_for_nearer_candidate_and_rejects_missing_spot_or_strike():
    ev = evaluator(BTC_LATE_LEADER_ENABLED="off")
    assert ev.observe(snapshot(836)) == []
    [v] = ev.observe(snapshot(841))
    assert v.row["seconds_from_open"] == 841
    no_spot = evaluator(BTC_LATE_LEADER_ENABLED="off")
    no_spot.observe(snapshot(840, spot=None))
    assert no_spot.advance(847)[0].reason == "missing_snapshot"
    no_strike = evaluator(BTC_LATE_LEADER_ENABLED="off")
    no_strike.observe(snapshot(840, strike=None))
    assert no_strike.advance(847)[0].reason == "missing_strike"


def test_shadow_records_once_and_on_only_attempts_new_trigger_verdicts(db_url, monkeypatch):
    connection = store.connect()
    store.init(connection)
    calls = []

    def order(*args):
        calls.append(args)
        from trader import EntryResult
        return EntryResult("skipped", "late_too_late")

    monkeypatch.setattr(live_hook, "enter_late", order)
    shadow = evaluator(BTC_LATE_LEADER_ENABLED="off")
    verdicts = shadow.observe(snapshot(840))
    late.record("TEST", None, shadow.settings, verdicts)
    late.record("TEST", None, shadow.settings, verdicts)
    assert calls == []
    on = late.Settings.from_env({"BTC_LATE_MODE": "on"})
    late.record("TEST", None, on, verdicts)
    late.record("TEST", None, on, verdicts)
    off = late.Evaluator(late.Settings.from_env({}))
    assert off.observe(snapshot(840)) == off.advance(900) == []
    with connection, connection.cursor() as cur:
        cur.execute("SELECT mode, reason, execution_status, execution_reason FROM late_entry_verdicts ORDER BY mode")
        assert cur.fetchall() == [("on", "trigger", "skipped", "late_too_late"),
                                  ("shadow", "trigger", None, None)]
    assert len(calls) == 1
    connection.close()


def test_aliases_keep_legacy_behavior_and_reject_conflicts(caplog):
    old = {"LIVE": "1", "CONTRACTS_PER_MARKET": "50", "KALSHI_ENV": "demo"}
    new = {"BTC_SAFETY_LIVE": "1", "BTC_ENTRY_CONTRACTS": "50", "BTC_KALSHI_ENV": "demo"}
    assert risk.Settings.from_env(old) == risk.Settings.from_env(new) == risk.Settings.from_env(old | new)
    import logging
    with caplog.at_level(logging.INFO):
        Environment(old | new).validate(logging.getLogger("settings"))
    assert sum("legacy LIVE is set | use BTC_SAFETY_LIVE" in r.message for r in caplog.records) == 1
    with pytest.raises(ValueError, match="SKIP_FILTER.*BTC_SKIP_MODE"):
        risk.Settings.from_env({"SKIP_FILTER": "", "BTC_SKIP_MODE": "on"})


def calm_history(ev, skip=(), spike_at=None, spike_ask="0.70"):
    for t in range(420, 600, 5):
        if t not in skip:
            assert ev.observe(snapshot(t, ask=spike_ask if t == spike_at else "0.79")) == []


@pytest.mark.parametrize("limit,traded", [(None, True), ("15", False), ("16", True)])
def test_late80_antispike_skips_a_rise_of_at_least_the_limit(caplog, limit, traded):
    caplog.set_level(logging.INFO)
    extra = {} if limit is None else {"BTC_LATE_ANTISPIKE_CENTS": limit}
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", **extra)
    calm_history(ev, spike_at=540)                          # 70c at 540 s, 85c at 600 s: up 15c in 60 s
    verdicts = ev.observe(snapshot(600))
    assert [v.reason for v in verdicts] == (["trigger"] if traded else [])
    assert ("reason=late_antispike |" in caplog.text) == (not traded)
    if not traded:
        assert "rise_cents=15 | limit_cents=15 | skipped" in caplog.text
        [v] = ev.observe(snapshot(605))                     # 85c vs 79c at 545 s: up 6c, so it triggers
        assert (v.reason, v.row["seconds_from_open"]) == ("trigger", 605)


def test_late80_antispike_reason_when_every_band_snapshot_spiked():
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", BTC_LATE_ANTISPIKE_CENTS="5")
    calm_history(ev)
    assert ev.observe(snapshot(600, ask="0.85")) == []      # 79c -> 85c
    for t in range(605, 785, 5):
        ev.observe(snapshot(t, ask="0.79"))
    assert [v.reason for v in ev.advance(781)] == ["late_antispike"]


def test_late80_antispike_uses_the_leader_side_for_no():
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", BTC_LATE_ANTISPIKE_CENTS="10")
    for t in range(420, 600, 5):                            # spot below strike: NO leads at 1 - yes_bid
        ev.observe(snapshot(t, spot=999, bid="0.30" if t == 540 else "0.20", ask="0.32"))
    assert ev.observe(snapshot(600, spot=999, bid="0.15", ask="0.17")) == []   # NO 70c -> 85c


def test_late80_antispike_without_a_snapshot_60s_back_trades_and_logs(caplog):
    caplog.set_level(logging.INFO)
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", BTC_LATE_ANTISPIKE_CENTS="1")
    calm_history(ev, skip=range(525, 555))                  # nothing within 10 s of 540 s
    [v] = ev.observe(snapshot(600))
    assert v.reason == "trigger" and "reason=late_antispike_missing" in caplog.text


def test_antispike_applies_to_late80_only():
    ev = evaluator(BTC_LATE_LEADER_ENABLED="off", BTC_LATE_CONTRACTS_70="2", BTC_LATE_ANTISPIKE_CENTS="1")
    for t in range(700, 810, 5):
        ev.observe(snapshot(t, ask="0.50"))
    assert [(v.rule, v.reason) for v in ev.observe(snapshot(810, ask="0.75"))] == [("leader70", "trigger")]
    sniper = evaluator(BTC_LATE_LEADER_ENABLED="off", BTC_LATE_ANTISPIKE_CENTS="1")
    for t in range(780, 840, 5):
        sniper.observe(snapshot(t, ask="0.50"))
    assert [(v.rule, v.reason) for v in sniper.observe(snapshot(840, ask="0.85"))] == [("sniper", "trigger")]


@pytest.mark.parametrize("value", ["-1", "51", "2.5"])
def test_antispike_setting_range(value):
    with pytest.raises(ValueError, match="BTC_LATE_ANTISPIKE_CENTS must be between 0 and 50"):
        late.Settings.from_env({"BTC_LATE_ANTISPIKE_CENTS": value})


def spiky_market(scope):
    """Like live KXBTC15M-27JAN011330-30 (10:25 AM PST Jan 1): spikes at 600/605/610 s, then an 80c snapshot at 615 s
    whose minute-earlier price was also 80c."""
    extra = {} if scope is None else {"BTC_LATE_ANTISPIKE_SCOPE": scope}
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", BTC_LATE_ANTISPIKE_CENTS="15", **extra)
    for t in range(420, 600, 5):
        assert ev.observe(snapshot(t, ask="0.65" if t < 555 else "0.80")) == []
    spikes = [ev.observe(snapshot(t, ask=ask)) for t, ask in ((600, "0.87"), (605, "0.84"), (610, "0.83"))]
    return ev, spikes, ev.observe(snapshot(615, ask="0.80"))


def test_antispike_market_scope_takes_no_late80_entry_after_the_first_spike(caplog):
    caplog.set_level(logging.INFO)
    ev, spikes, later = spiky_market("market")
    [[v], [], []] = spikes
    assert (v.rule, v.reason, v.ask, v.row["seconds_from_open"]) == ("leader", "late_antispike_market", D("0.87"), 600)
    assert later == [] and ev.advance(900) == []            # the 80c snapshot at 615 s never buys
    assert caplog.text.count("reason=late_antispike_market | rise_cents=22 | limit_cents=15 | market skipped") == 1


def test_antispike_snapshot_scope_is_the_default_and_keeps_watching():
    for scope in (None, "snapshot"):
        ev, spikes, later = spiky_market(scope)
        assert spikes == [[], [], []]
        assert [(v.reason, v.ask, v.row["seconds_from_open"]) for v in later] == [("trigger", D("0.80"), 615)]
    assert late.Settings.from_env({}).antispike_scope == "snapshot"


def test_antispike_market_scope_without_a_spike_trades_as_before():
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", BTC_LATE_ANTISPIKE_CENTS="15", BTC_LATE_ANTISPIKE_SCOPE="market")
    calm_history(ev)
    assert [v.reason for v in ev.observe(snapshot(600))] == ["trigger"]


def test_antispike_market_scope_leaves_sniper_and_late70_alone():
    env = dict(BTC_LATE_ANTISPIKE_CENTS="1", BTC_LATE_ANTISPIKE_SCOPE="market", BTC_LATE_CONTRACTS_70="2")
    ev = evaluator(BTC_LATE_SNIPER_ENABLED="off", **env)
    for t in range(700, 810, 5):
        ev.observe(snapshot(t, ask="0.50"))
    assert [(v.rule, v.reason) for v in ev.observe(snapshot(810, ask="0.75"))] == [("leader70", "trigger")]
    sniper = evaluator(BTC_LATE_LEADER_ENABLED="off", **env)
    for t in range(780, 840, 5):
        sniper.observe(snapshot(t, ask="0.50"))
    assert [(v.rule, v.reason) for v in sniper.observe(snapshot(840, ask="0.85"))] == [("sniper", "trigger")]


def test_antispike_scope_setting():
    assert late.Settings.from_env({"BTC_LATE_ANTISPIKE_SCOPE": "Market"}).antispike_scope == "market"
    with pytest.raises(ValueError, match="BTC_LATE_ANTISPIKE_SCOPE must be snapshot or market"):
        late.Settings.from_env({"BTC_LATE_ANTISPIKE_SCOPE": "ticker"})



def flag_market(result=(("trend",), ()), **extra):
    """BTC above the strike at +60 s; the stub stands in for the live Early skip filter on that side."""
    calls = []

    def check(direction, row):
        calls.append((direction, row["seconds_from_open"]))
        return result
    env = dict(BTC_LATE_MODE="shadow", BTC_LATE_SKIP_FLAGGED_SIDE="on", **extra)
    ev = late.Evaluator(late.Settings.from_env(env), flag_check=check)
    gate = [v for t in (58, 59, 61, 62) for v in ev.observe(snapshot(t))]
    return ev, gate, calls


def test_flagged_side_blocks_late80_on_that_side_for_the_rest_of_the_market(caplog):
    caplog.set_level(logging.INFO)
    ev, [gate], calls = flag_market(BTC_LATE_SNIPER_ENABLED="off")
    assert calls == [("UP", 59)]                             # nearest +60 s, ties to the earlier snapshot
    assert (gate.rule, gate.reason, gate.direction) == ("leader_flag", "late_flagged_side", "UP")
    calm_history(ev)
    assert ev.observe(snapshot(600)) == []                  # a calm 85c UP snapshot that would otherwise buy
    assert [v.reason for v in ev.advance(781)] == ["late_flagged_side"]
    assert "fired=trend | missing=none | reason=late_flagged_side | Late 80 blocks UP for this market" in caplog.text
    assert caplog.text.count("reason=late_flagged_side | fired=trend | skipped") == 1


def test_flagged_side_still_lets_late80_buy_the_other_side():
    ev, _, _ = flag_market(BTC_LATE_SNIPER_ENABLED="off")
    for t in range(420, 600, 5):
        ev.observe(snapshot(t, spot=999, bid="0.21", ask="0.23"))
    [v] = ev.observe(snapshot(600, spot=999, bid="0.15", ask="0.17"))
    assert (v.rule, v.reason, v.direction, v.ask) == ("leader", "trigger", "DOWN", D("0.85"))


@pytest.mark.parametrize("result,reason", [(((), ()), "late_flag_clear"),
                                           (((), ("range", "trend")), "late_flag_missing")])
def test_late80_trades_normally_when_the_filter_does_not_fire_or_lacks_data(result, reason):
    ev, [gate], _ = flag_market(result, BTC_LATE_SNIPER_ENABLED="off")
    assert gate.reason == reason and ev.flagged is None
    calm_history(ev)
    assert [v.reason for v in ev.observe(snapshot(600))] == ["trigger"]


def test_no_snapshot_near_60s_means_no_block():
    calls = []
    ev = late.Evaluator(late.Settings.from_env({"BTC_LATE_MODE": "shadow", "BTC_LATE_SKIP_FLAGGED_SIDE": "1",
                                                "BTC_LATE_SNIPER_ENABLED": "off"}),
                        flag_check=lambda *a: calls.append(a) or (("trend",), ()))
    assert ev.observe(snapshot(50)) == []
    [gate] = ev.observe(snapshot(64))
    assert (gate.reason, calls, ev.flagged) == ("late_flag_missing", [], None)


def test_flagged_side_leaves_sniper_and_late70_alone():
    ev, _, _ = flag_market(BTC_LATE_LEADER_ENABLED="off", BTC_LATE_CONTRACTS_70="2")
    for t in range(700, 810, 5):
        ev.observe(snapshot(t, ask="0.50"))
    assert [(v.rule, v.reason) for v in ev.observe(snapshot(810, ask="0.75"))] == [("leader70", "trigger")]
    sniper, _, _ = flag_market(BTC_LATE_LEADER_ENABLED="off")
    for t in range(780, 840, 5):
        sniper.observe(snapshot(t, ask="0.50"))
    [v] = sniper.observe(snapshot(840, ask="0.85"))
    assert (v.rule, v.reason, v.direction) == ("sniper", "trigger", "UP")


def test_flagged_side_gate_is_off_by_default():
    calls = []
    ev = late.Evaluator(late.Settings.from_env({"BTC_LATE_MODE": "shadow", "BTC_LATE_SNIPER_ENABLED": "off"}),
                        flag_check=lambda *a: calls.append(a) or (("trend",), ()))
    assert [v for t in (59, 60, 61) for v in ev.observe(snapshot(t))] == [] and calls == []
    calm_history(ev)
    assert [v.reason for v in ev.observe(snapshot(600))] == ["trigger"]
    with pytest.raises(ValueError, match="BTC_LATE_SKIP_FLAGGED_SIDE must be on or off"):
        late.Settings.from_env({"BTC_LATE_SKIP_FLAGGED_SIDE": "maybe"})
