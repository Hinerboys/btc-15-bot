import unittest
from datetime import datetime, timedelta, timezone

from research.paper import (LIVE_EARLY_CHECKS, SHADOW_EARLY_STRATEGIES, SHADOW_SCAN_OPTIONS, backfill_shadow_arms,
                            live_scan_arm, needs_candles)
from research.shadow import (ARMS, AUTO_MIN_ARM, COMPARISONS, FAMILIES, arm_stats, auto_lines, auto_replay,
                             auto_summary,
                             contracts_setting, decide, learn, market_rows, mode_setting, paired,
                             record_auto, verdict)

STRIKE = 100000.0
PST = timezone(timedelta(hours=-8))
BASE, CAP69 = "early_frozen_20261231_cap70", "early_frozen_20261231_cap69"


def snaps(price_at=None, spot=STRIKE + 50, skip=()):
    """~1 s live snapshots 0..62 s; YES is the leader; price_at maps second -> YES ask."""
    rows = []
    for second in range(0, 63):
        if second in skip:
            continue
        ask = (price_at or {}).get(second, .60)
        rows.append((second + .1, round(ask - .01, 2), ask, 10, 10, spot, STRIKE, True))
    return rows


class LiveScanArm(unittest.TestCase):
    def test_railway_checks_are_every_5s_through_60(self):
        self.assertEqual(LIVE_EARLY_CHECKS, tuple(range(5, 61, 5)))
        self.assertEqual({v[:4] for v in SHADOW_EARLY_STRATEGIES.values()},
                         {(35, .70, .70, LIVE_EARLY_CHECKS), (35, .69, .70, LIVE_EARLY_CHECKS),
                          (60, .64, .70, LIVE_EARLY_CHECKS), (35, .69, .75, LIVE_EARLY_CHECKS),
                          (35, .69, .70, tuple(range(5, 121, 5)))})

    def test_buys_at_60_inside_caps(self):
        arm = live_scan_arm(snaps(), 35, .70, .70, LIVE_EARLY_CHECKS)
        self.assertEqual((arm["direction"], arm["simulated_entry"]), ("yes", .60))

    def test_only_scheduled_checks_lock_out(self):
        self.assertEqual(live_scan_arm(snaps({7: .72}), 35, .70, .70, LIVE_EARLY_CHECKS)["simulated_entry"], .60)
        arm = live_scan_arm(snaps({10: .72}), 35, .70, .70, LIVE_EARLY_CHECKS)
        self.assertEqual((arm["skip_reason"], arm["lockout"]["second"]), ("locked_out", 10))

    def test_69c_entry_cap_keeps_the_70c_lockout(self):
        self.assertEqual(live_scan_arm(snaps({60: .70}), 35, .69, .70, LIVE_EARLY_CHECKS)["skip_reason"], "above_cap")
        self.assertEqual(live_scan_arm(snaps({60: .70}), 35, .70, .70, LIVE_EARLY_CHECKS)["simulated_entry"], .70)

    def test_missing_check_stops_like_live(self):
        arm = live_scan_arm(snaps(skip=(20, 21)), 35, .70, .70, LIVE_EARLY_CHECKS)
        self.assertEqual((arm["skip_reason"], arm["stopped_at"]), ("missing_check", 20))
        self.assertEqual(live_scan_arm(snaps(skip=(21, 22)), 35, .70, .70, LIVE_EARLY_CHECKS)["simulated_entry"], .60)


class Backfill(unittest.TestCase):
    def payload(self, position_high):
        sibling = {"direction": "yes", "simulated_entry": None, "trigger": {"spot": STRIKE + 50, "side": "yes"},
                   "skip_filter": {"range_low": STRIKE - 500, "range_high": STRIKE + (60 if position_high else 2000),
                                   "move_1h": 20.0}}
        return {"strategies": {"early5_lockout_gap35_cap70_skip_streak4": sibling},
                "prior_results_4": {"length": 4, "known": True, "value": None}}

    def test_adds_flagged_arms_and_applies_stored_range(self):
        added = backfill_shadow_arms(self.payload(True), snaps())
        self.assertEqual(set(added), set(SHADOW_EARLY_STRATEGIES))
        self.assertTrue(all(arm["backfilled"] for arm in added.values()))
        self.assertEqual(added[BASE]["skip_reason"], "skip_filter")
        self.assertEqual(backfill_shadow_arms(self.payload(False), snaps())[BASE]["simulated_entry"], .60)

    def test_existing_arms_are_never_replaced(self):
        payload = self.payload(False)
        payload["strategies"][BASE] = {"kept": True}
        self.assertNotIn(BASE, backfill_shadow_arms(payload, snaps()))

    def test_candles_fill_in_when_no_sibling_stored_the_filter(self):
        payload = {"open_time": "2027-01-01T00:00:00+00:00", "strategies": {},
                   "prior_results_4": {"length": 4, "known": True, "value": "yes"}}
        self.assertTrue(needs_candles(payload, snaps()))
        self.assertEqual(backfill_shadow_arms(payload, snaps())[BASE]["skip_reason"], "backfill_skip_unavailable")
        opened = 1798761600
        candles = [(opened + 60 - 3 * 3600 + 60 * k, STRIKE, STRIKE - 400, STRIKE + 400) for k in range(180)]
        arm = backfill_shadow_arms(payload, snaps(), candles)[BASE]
        self.assertIn("streak4_same_side", arm["skip_filter"]["fired"])


GAP60 = "early_gap60_under65_trend360"


class BigGapArm(unittest.TestCase):
    def arm(self, price_at=None, spot=STRIKE + 70):
        return live_scan_arm(snaps(price_at, spot), *SHADOW_EARLY_STRATEGIES[GAP60][:4])

    def test_needs_a_60_dollar_gap_and_a_price_under_65c(self):
        self.assertEqual(self.arm(spot=STRIKE + 59)["skip_reason"], "below_threshold")
        self.assertEqual(self.arm({60: .64})["simulated_entry"], .64)
        self.assertEqual(self.arm({60: .65})["skip_reason"], "above_cap")
        self.assertEqual(self.arm({60: .39})["skip_reason"], "below_floor")
        self.assertEqual(self.arm({30: .71})["skip_reason"], "locked_out")  # same 70c lockout as live
        self.assertEqual(self.arm({30: .70})["simulated_entry"], .60)

    def payload(self, move_1h, streak="yes"):
        sibling = {"direction": "yes", "simulated_entry": None, "trigger": {"spot": STRIKE + 70, "side": "yes"},
                   "skip_filter": {"range_low": STRIKE - 500, "range_high": STRIKE + 71, "move_1h": move_1h}}
        return {"strategies": {"early5_lockout_gap35_cap70_skip_streak4": sibling},
                "prior_results_4": {"length": 4, "known": True, "value": streak}}

    def test_only_a_strong_1h_trend_with_the_entry_skips(self):
        calm = backfill_shadow_arms(self.payload(100.0), snaps(spot=STRIKE + 70))
        self.assertEqual(calm[CAP69]["skip_reason"], "skip_filter")  # streak and 3h range fire for live
        self.assertEqual(calm[GAP60]["simulated_entry"], .60)
        self.assertEqual(set(calm[GAP60]["skip_filter"]["ignored"]), {"streak4_same_side", "range_3h_extreme"})
        strong = backfill_shadow_arms(self.payload(400.0), snaps(spot=STRIKE + 70))[GAP60]
        self.assertEqual((strong["skip_reason"], strong["skip_filter"]["fired"]),
                         ("skip_filter", ["move_1h_with_entry"]))
        against = backfill_shadow_arms(self.payload(-400.0), snaps(spot=STRIKE + 70))[GAP60]
        self.assertEqual(against["simulated_entry"], .60)  # strong move against a YES entry does not skip

    def test_live_path_uses_candles_for_the_trend(self):
        opened = 1798761600
        def candles(hour_ago_close):
            rows = [(opened + 60 - 3 * 3600 + 60 * k, STRIKE, STRIKE - 400, STRIKE + 400) for k in range(180)]
            return [(s, hour_ago_close if s == opened + 60 - 3600 else c, lo, hi) for s, c, lo, hi in rows]
        payload = {"open_time": "2027-01-01T00:00:00+00:00", "strategies": {},
                   "prior_results_4": {"length": 4, "known": True, "value": None}}
        up = backfill_shadow_arms(dict(payload, strategies={}), snaps(spot=STRIKE + 70), candles(STRIKE - 300))
        self.assertEqual(up[GAP60]["skip_reason"], "skip_filter")  # +$370 in the last hour, entry YES
        flat = backfill_shadow_arms(dict(payload, strategies={}), snaps(spot=STRIKE + 70), candles(STRIKE))
        self.assertEqual(flat[GAP60]["simulated_entry"], .60)

    def test_compared_with_69c_baseline_and_an_auto_candidate(self):
        self.assertEqual(COMPARISONS["Early big gap"], (CAP69, [GAP60]))
        self.assertIn(GAP60, FAMILIES["early"])
        self.assertEqual(ARMS[GAP60]["size"], "early")
        before = ARMS[GAP60]["since"] - timedelta(hours=1)
        row = market_rows([("T", before, before + timedelta(minutes=15), "yes",
                            {"strategies": {GAP60: {"direction": "yes", "simulated_entry": .60}}}, None)])
        self.assertFalse(row[0]["arms"][GAP60]["prospective"])  # before the arm existed: replay only


RISE, LOCK75, SPIKE = ("early_frozen_20261231_cap69_skiprise5", "early_frozen_20261231_cap69_lock75",
                       "late_leader_80_90_calm_antispike15")


class ApprovedMinuteStudyArms(unittest.TestCase):
    def added(self, price_at=None):
        sibling = {"direction": "yes", "simulated_entry": None, "trigger": {"spot": STRIKE + 50, "side": "yes"},
                   "skip_filter": {"range_low": STRIKE - 500, "range_high": STRIKE + 2000, "move_1h": 20.0}}
        payload = {"strategies": {"early5_lockout_gap35_cap70_skip_streak4": sibling},
                   "prior_results_4": {"length": 4, "known": True, "value": None}}
        return backfill_shadow_arms(payload, snaps(price_at))

    def test_skip_rise_compares_the_30s_check_with_the_buy(self):
        self.assertEqual(SHADOW_SCAN_OPTIONS[RISE], {"rise": (30, .05)})
        self.assertEqual(self.added({k: .65 for k in range(50, 63)})[RISE]["rise_guard"]["earlier_check"], 30)
        flat = self.added()
        self.assertEqual((flat[RISE]["simulated_entry"], flat[RISE]["rise_guard"]["change"]), (.60, 0))
        rose = self.added({k: .65 for k in range(50, 63)})  # 60c at +30s, 65c at the +60s buy
        self.assertEqual(rose[CAP69]["simulated_entry"], .65)
        self.assertEqual((rose[RISE]["skip_reason"], rose[RISE]["rise_guard"]["change"]), ("price_rise", .05))
        self.assertEqual(self.added({k: .64 for k in range(50, 63)})[RISE]["simulated_entry"], .64)
        self.assertEqual(self.added({k: .55 for k in range(50, 63)})[RISE]["simulated_entry"], .55)

    def test_window_buys_at_the_first_qualifying_mark_with_lockout_until_it(self):
        window = "early_frozen_20261231_cap69_marks45to120"
        self.assertEqual(SHADOW_SCAN_OPTIONS[window], {"mark": (45, 60, 75, 90, 105, 120)})
        name_args = SHADOW_EARLY_STRATEGIES[window][:4]
        far = [(s + .1, .59, .60, 10, 10, STRIKE + (50 if s >= 80 else 10), STRIKE, True) for s in range(0, 123)]
        arm = live_scan_arm(far, *name_args, mark=(45, 60, 75, 90, 105, 120))
        self.assertEqual((arm["simulated_entry"], arm["trigger"]["second"]), (.60, 90))  # gap reaches $35 at 80s
        self.assertEqual(live_scan_arm(far, 35, .69, .70, LIVE_EARLY_CHECKS)["skip_reason"], "below_threshold")
        near = [row[:5] + (STRIKE + 10,) + row[6:] for row in far]  # never $35: every mark through +120s is judged
        self.assertEqual(live_scan_arm(near, *name_args, mark=(45, 60, 75, 90, 105, 120))["skip_reason"],
                         "below_threshold")
        locked = [row if int(row[0]) != 85 else (85.1, .70, .71) + row[3:] for row in far]
        self.assertEqual(live_scan_arm(locked, *name_args, mark=(45, 60, 75, 90, 105, 120))["skip_reason"],
                         "locked_out")  # lockout checks run past +60s up to the buy mark
        early = self.added()
        self.assertEqual((early[window]["simulated_entry"], early[window]["trigger"]["second"]), (.60, 45))
        self.assertEqual(COMPARISONS["Early 0:45-2:00 window"], (CAP69, [window]))
        self.assertIn(window, FAMILIES["early"])
        self.assertEqual(ARMS[window]["size"], "early")

    def test_75c_lockout_keeps_the_69c_cap(self):
        self.assertEqual(SHADOW_EARLY_STRATEGIES[LOCK75][:4], (35, .69, .75, LIVE_EARLY_CHECKS))
        got = self.added({30: .74})
        self.assertEqual((got[CAP69]["skip_reason"], got[LOCK75]["simulated_entry"]), ("locked_out", .60))
        self.assertEqual(self.added({30: .76})[LOCK75]["skip_reason"], "locked_out")
        self.assertEqual(self.added({60: .70})[LOCK75]["skip_reason"], "above_cap")

    def test_compared_with_baselines_and_offered_to_auto_prospectively(self):
        self.assertEqual(COMPARISONS["Early skip-rise"], (CAP69, [RISE]))
        self.assertEqual(COMPARISONS["Early 75c lockout"], (CAP69, [LOCK75]))
        self.assertEqual(COMPARISONS["Late 80 anti-spike"], ("late_leader_80_90_calm", [SPIKE, SPIKE + "_skipmarket"]))
        self.assertEqual(COMPARISONS["Late 80 anti-spike: skip market vs keep watching"], (SPIKE, [SPIKE + "_skipmarket"]))
        self.assertIn(SPIKE + "_skipmarket", FAMILIES["late_main"])
        self.assertEqual(ARMS[SPIKE + "_skipmarket"]["size"], "late80")
        self.assertTrue({RISE, LOCK75} <= set(FAMILIES["early"]))
        self.assertIn(SPIKE, FAMILIES["late_main"])
        self.assertEqual([ARMS[n]["size"] for n in (RISE, LOCK75, SPIKE)], ["early", "early", "late80"])
        for name in (RISE, LOCK75, SPIKE):
            since = ARMS[name]["since"]
            rows = market_rows([("T", opened, opened + timedelta(minutes=15), "yes",
                                 {"strategies": {name: {"direction": "yes", "simulated_entry": .60}}}, None)
                                for opened in (since - timedelta(minutes=15), since)])
            self.assertEqual([r["arms"][name]["prospective"] for r in rows], [False, True])


START = datetime(2027, 1, 2, tzinfo=PST)


def raw_market(i, arms, regime="normal", ticker=None, late=True):
    opened = START + timedelta(minutes=15 * i)
    early = {"volatility": {"bucket": regime}, "strategies": {}}
    late_payload = {"strategies": {}} if late else None
    for name, spec in arms.items():
        price, won, *extra = spec
        arm = {"direction": "yes" if won else "no", "simulated_entry": price, **(extra[0] if extra else {})}
        if arm.get("skip_reason"):
            arm["simulated_entry"] = None
        (early if name.startswith("early") else late_payload)["strategies"][name] = arm
    return (ticker or f"T{i}", opened, opened + timedelta(minutes=15), "yes", early, late_payload)


class Evidence(unittest.TestCase):
    def test_backfill_and_unknown_never_count_toward_review(self):
        raw = [raw_market(i, {BASE: (.60, True, {"backfilled": True}), CAP69: (.60, True, {"backfilled": True})})
               for i in range(200)]
        raw += [raw_market(300, {BASE: (.60, True), CAP69: (.60, True, {"skip_reason": "missing_check"})})]
        rows = market_rows(raw)
        prospective, replay = arm_stats(rows, CAP69), arm_stats(rows, CAP69, False)
        self.assertEqual((prospective["entries"], prospective["unknown"]), (0, 1))
        self.assertEqual((replay["entries"], replay["unknown"]), (200, 1))
        self.assertTrue(verdict(prospective, paired(rows, CAP69, BASE)).startswith("collecting"))
        self.assertEqual(paired(rows, CAP69, BASE)["markets"], 0)         # the only prospective market is unknown
        self.assertEqual(paired(rows, CAP69, BASE, False)["markets"], 200)

    def test_rules_defined_after_a_market_are_replay(self):
        early = datetime(2026, 12, 30, tzinfo=PST)
        raw = [("OLD", early, early + timedelta(minutes=15), "yes", {"strategies": {}},
                {"strategies": {"late_leader_70_80_early_calm": {"direction": "yes", "simulated_entry": .75}}})]
        arm = market_rows(raw)[0]["arms"]["late_leader_70_80_early_calm"]
        self.assertEqual((arm["status"], arm["prospective"]), ("trade", False))


class AutoMode(unittest.TestCase):
    def rows(self, days, arm, win_every, price=.85, extra=None):
        return market_rows([raw_market(i, {arm: (price, i % win_every != 0, extra or {})}) for i in range(96 * days)])

    def test_no_evidence_means_zero_selections_reported(self):
        rows = self.rows(1, "late_leader_80_90_calm", 50)
        tables, decisions = auto_replay(rows, contracts_setting(""))
        summary = auto_summary(decisions, tables)
        self.assertEqual(summary["late_main"]["selections"], 0)
        self.assertIn("ZERO selections", auto_lines(summary, contracts_setting(""))[1])

    def test_enables_a_consistent_winner_and_never_a_loser_or_replay(self):
        table = learn(self.rows(8, "late_leader_80_90_calm", 50), START + timedelta(days=8))
        self.assertTrue(table["arms"]["late_leader_80_90_calm"]["enabled"])
        self.assertEqual(table["policy"]["late_main|00|normal"], "late_leader_80_90_calm")
        bad = self.rows(8, "late_leader_70_80_last90", 3, .75)
        self.assertFalse(learn(bad, START + timedelta(days=8))["arms"]["late_leader_70_80_last90"]["enabled"])
        replay = self.rows(8, "late_leader_80_90_calm", 50, extra={"backfilled": True})
        self.assertFalse(learn(replay, START + timedelta(days=8))["arms"]["late_leader_80_90_calm"]["enabled"])

    def test_no_lookahead(self):
        rows = self.rows(8, "late_leader_80_90_calm", 50)
        cutoff = START + timedelta(days=4)
        self.assertEqual(learn(rows, cutoff)["trained_markets"], sum(r["close"] < cutoff for r in rows))
        tables, _ = auto_replay(rows, contracts_setting(""))
        self.assertEqual(tables[min(tables)]["trained_markets"], 0)

    def test_cell_can_switch_an_arm_off(self):
        raw = [raw_market(i, {"late_leader_80_90_calm": (.85, i % 50 != 0)}) for i in range(96 * 8)]
        raw += [raw_market(16 + 96 * (i % 8) + i // 8, {"late_leader_80_90_calm": (.85, False)}, "choppy", f"C{i}")
                for i in range(AUTO_MIN_ARM)]
        table = learn(market_rows(raw), START + timedelta(days=9))
        self.assertTrue(table["arms"]["late_leader_80_90_calm"]["enabled"])
        self.assertIsNone(table["policy"]["late_main|04|choppy"])

    def test_late80_and_sniper_sized_independently_in_one_slot(self):
        sizes = contracts_setting("early=0,late80=2,sniper=7,late70=1")
        self.assertEqual(sizes, {"early": 0, "late80": 2, "late70": 1, "sniper": 7})
        row = market_rows([raw_market(0, {"late_sniper_gap20_60s": (.80, True)})])[0]
        table = {"policy": {"late_main|00|normal": "late_sniper_gap20_60s", "early|00|normal": None,
                            "late70|00|normal": None}}
        d = decide(table, row, sizes)
        self.assertEqual(d["late_main"]["contracts"], 7)
        self.assertAlmostEqual(d["late_main"]["net_dollars"], 1.26)
        table["policy"]["late_main|00|normal"] = "late_leader_80_90_calm"
        self.assertEqual(decide(table, row, sizes)["late_main"]["contracts"], 2)

    def test_settings(self):
        with self.assertRaises(ValueError):
            contracts_setting("late_main=1")
        with self.assertRaises(ValueError):
            mode_setting("live")


class FakeConn:
    """Enough of psycopg2 for record_auto: two tables keyed by version and (ticker, family)."""
    def __init__(self, now):
        self.tables, self.decisions, self.now, self.result, self.rowcount = {}, {}, now, None, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, args=()):
        if sql.startswith("SELECT DISTINCT"):
            self.result = [(t,) for t, _ in self.decisions]
        elif "INTO research.auto_rule_tables" in sql:
            self.tables.setdefault(args[0], (__import__("json").loads(args[1]), self.now))
        elif sql.startswith("SELECT payload, created_at"):
            self.result = [self.tables[args[0]]]
        else:
            key = (args[0], args[1])
            self.rowcount = int(key not in self.decisions)
            self.decisions.setdefault(key, (args[2], __import__("json").loads(args[3])))

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0]


class RecordAuto(unittest.TestCase):
    def test_last_market_of_a_day_uses_its_own_days_table(self):
        last = START + timedelta(hours=23, minutes=45)          # closes at 00:00 PST the next day
        raw = [("LAST", last, last + timedelta(minutes=15), "yes", {"strategies": {}}, {"strategies": {}})]
        now = last + timedelta(hours=1)
        conn = FakeConn(now)
        self.assertEqual(record_auto(conn, market_rows(raw), contracts_setting(""), now), 3)
        version, payload = conn.decisions[("LAST", "late_main")]
        self.assertEqual(version, "2027-01-02")
        self.assertEqual(set(conn.tables), {"2027-01-02"})
        self.assertFalse(payload["table_before_open"])           # table created after the fact: replay
        self.assertEqual(record_auto(conn, market_rows(raw), contracts_setting(""), now), 0)

    def test_waits_for_late_arms_then_records_early_only(self):
        opened = START + timedelta(hours=1)
        raw = [("E", opened, opened + timedelta(minutes=15), "yes", {"strategies": {}}, None)]
        conn = FakeConn(opened)
        self.assertEqual(record_auto(conn, market_rows(raw), contracts_setting(""), opened + timedelta(minutes=20)), 0)
        self.assertEqual(record_auto(conn, market_rows(raw), contracts_setting(""), opened + timedelta(hours=2)), 3)
        self.assertFalse(conn.decisions[("E", "early")][1]["late_recorded"])


if __name__ == "__main__":
    unittest.main()
