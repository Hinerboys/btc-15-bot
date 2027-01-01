import unittest
from datetime import datetime, timedelta, timezone

from research.paper import (LIVE_EARLY_CHECKS, SHADOW_EARLY_STRATEGIES, backfill_shadow_arms,
                            live_scan_arm, needs_candles)
from research.shadow import (AUTO_MIN_ARM, arm_stats, auto_replay, contracts_setting, learn, market_rows,
                             mode_setting, paired, verdict)

STRIKE = 100000.0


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
    def test_buys_at_60_inside_caps(self):
        arm = live_scan_arm(snaps(), 35, .70, .70, LIVE_EARLY_CHECKS)
        self.assertEqual((arm["direction"], arm["simulated_entry"]), ("yes", .60))

    def test_odd_second_lockout_the_5s_arm_would_miss(self):
        arm = live_scan_arm(snaps({7: .72}), 35, .70, .70, LIVE_EARLY_CHECKS)
        self.assertEqual(arm["skip_reason"], "locked_out")
        self.assertEqual(arm["lockout"]["second"], 7)

    def test_entry_cap_is_separate_from_lockout_cap(self):
        arm = live_scan_arm(snaps({60: .70}), 35, .69, .70, LIVE_EARLY_CHECKS)
        self.assertEqual(arm["skip_reason"], "above_cap")
        self.assertIsNone(arm["simulated_entry"])
        self.assertEqual(live_scan_arm(snaps({60: .70}), 35, .70, .70, LIVE_EARLY_CHECKS)["simulated_entry"], .70)

    def test_missing_check_stops_like_live(self):
        arm = live_scan_arm(snaps(skip=(21, 22)), 35, .70, .70, LIVE_EARLY_CHECKS)
        self.assertEqual((arm["skip_reason"], arm["stopped_at"]), ("missing_check", 21))

    def test_small_gap_does_not_buy(self):
        self.assertEqual(live_scan_arm(snaps(spot=STRIKE + 10), 35, .70, .70, LIVE_EARLY_CHECKS)["skip_reason"],
                         "below_threshold")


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
        self.assertEqual(added["shadow_early_live_current"]["skip_reason"], "skip_filter")
        self.assertEqual(added["shadow_early_cand_gap35_l70_cap69"]["simulated_entry"], .60)  # no skip filter
        clear = backfill_shadow_arms(self.payload(False), snaps())
        self.assertEqual(clear["shadow_early_live_current"]["simulated_entry"], .60)

    def test_existing_arms_are_never_replaced(self):
        payload = self.payload(False)
        payload["strategies"]["shadow_early_live_current"] = {"kept": True}
        self.assertNotIn("shadow_early_live_current", backfill_shadow_arms(payload, snaps()))

    def test_candles_fill_in_when_no_sibling_stored_the_filter(self):
        payload = {"open_time": "2027-01-01T00:00:00+00:00", "strategies": {},
                   "prior_results_4": {"length": 4, "known": True, "value": "yes"}}
        self.assertTrue(needs_candles(payload, snaps()))
        self.assertEqual(backfill_shadow_arms(payload, snaps())["shadow_early_live_current"]["skip_reason"],
                         "backfill_skip_unavailable")
        opened = 1798761600
        candles = [(opened + 60 - 3 * 3600 + 60 * k, STRIKE, STRIKE - 400, STRIKE + 400) for k in range(180)]
        arm = backfill_shadow_arms(payload, snaps(), candles)["shadow_early_live_current"]
        self.assertEqual(arm["skip_reason"], "skip_filter")  # 4 prior YES results, entry YES
        self.assertIn("streak4_same_side", arm["skip_filter"]["fired"])


def raw_market(i, start, arms, regime="normal", ticker=None):
    opened = start + timedelta(minutes=15 * i)
    early = {"volatility": {"bucket": regime}, "strategies": {}}
    late = {"strategies": {}}
    for name, (price, won) in arms.items():
        target = early if name.startswith(("shadow_early", "early5")) else late
        target["strategies"][name] = {"direction": "yes" if won else "no", "simulated_entry": price}
    return (ticker or f"T{i}", opened, opened + timedelta(minutes=15), "yes", early, late)


class AutoMode(unittest.TestCase):
    start = datetime(2027, 1, 1, tzinfo=timezone(timedelta(hours=-8)))

    def rows(self, days, arm, win_every, price=.85):
        raw = [raw_market(i, self.start, {arm: (price, i % win_every != 0)}) for i in range(96 * days)]
        return market_rows(raw)

    def test_no_evidence_means_no_rule(self):
        table = learn(self.rows(1, "late_leader_80_90_calm", 50), self.start + timedelta(days=1))
        self.assertFalse(table["arms"]["late_leader_80_90_calm"]["enabled"])  # only 1 day of data
        self.assertTrue(all(v is None for v in table["policy"].values()))

    def test_enables_a_consistent_winner_and_never_a_loser(self):
        good = self.rows(8, "late_leader_80_90_calm", 50)           # 98% wins at 85c
        table = learn(good, self.start + timedelta(days=8))
        self.assertTrue(table["arms"]["late_leader_80_90_calm"]["enabled"])
        self.assertEqual(table["policy"]["late_main|00|normal"], "late_leader_80_90_calm")
        bad = self.rows(8, "late_leader_70_80_last90", 3, .75)      # 67% wins at 75c
        self.assertFalse(learn(bad, self.start + timedelta(days=8))["arms"]["late_leader_70_80_last90"]["enabled"])

    def test_learning_ignores_markets_after_the_cutoff(self):
        rows = self.rows(8, "late_leader_80_90_calm", 50)
        cutoff = self.start + timedelta(days=4)
        table = learn(rows, cutoff)
        self.assertEqual(table["trained_markets"], sum(r["close"] < cutoff for r in rows))
        tables, decisions = auto_replay(rows, contracts_setting("late_main=3"))
        first_day = tables[min(tables)]
        self.assertEqual(first_day["trained_markets"], 0)
        self.assertTrue(all(not d["traded"] for row, fams in decisions if row["day"] == min(tables)
                            for d in fams.values()))
        self.assertTrue(any(fams["late_main"]["contracts"] == 3 for _, fams in decisions))

    def test_cell_can_switch_an_arm_off(self):
        raw = [raw_market(i, self.start, {"late_leader_80_90_calm": (.85, i % 50 != 0)}) for i in range(96 * 8)]
        # 30 losing trades in the 04:00-08:00 PST block on choppy days, spread over the 8 training days.
        raw += [raw_market(16 + 96 * (i % 8) + i // 8, self.start, {"late_leader_80_90_calm": (.85, False)},
                           "choppy", f"C{i}") for i in range(AUTO_MIN_ARM)]
        table = learn(market_rows(raw), self.start + timedelta(days=9))
        self.assertTrue(table["arms"]["late_leader_80_90_calm"]["enabled"])
        self.assertIsNone(table["policy"]["late_main|04|choppy"])

    def test_settings(self):
        self.assertEqual(contracts_setting("early=0,late70=2"), {"early": 0, "late_main": 1, "late70": 2})
        with self.assertRaises(ValueError):
            contracts_setting("late80=1")
        with self.assertRaises(ValueError):
            mode_setting("live")


class Comparison(unittest.TestCase):
    def test_gate_requires_samples(self):
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        rows = market_rows([raw_market(i, start, {"late_sniper_gap20_60s": (.80, True)}) for i in range(20)])
        stats = arm_stats(rows, "late_sniper_gap20_60s")
        self.assertEqual(stats["entries"], 20)
        self.assertTrue(verdict(stats, None).startswith("collecting"))
        self.assertAlmostEqual(paired(rows, "late_sniper_gap20_60s", None)["extra_c_per_market"], 18.0)  # 20c - 2c fee


if __name__ == "__main__":
    unittest.main()
