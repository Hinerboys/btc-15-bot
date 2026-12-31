import unittest
from datetime import datetime, timedelta, timezone

from research.paper import (VOL_CALM_BELOW, VOL_CHOPPY_ABOVE, observation, report_lines, summarize,
                            volatility)


OPEN = datetime(2026, 12, 25, tzinfo=timezone.utc)
OPEN_TS = int(OPEN.timestamp())


def candles(step, price=50000.0):
    """Alternating +/-step log returns for the hour before OPEN."""
    import math
    rows, value = [], price
    for index, start in enumerate(range(OPEN_TS - 3660, OPEN_TS - 59, 60)):
        if index:
            value *= math.exp(step if index % 2 else -step)
        rows.append((start, value))
    return rows


def vol(bucket):
    step = {"calm": .0002, "normal": .0005, "choppy": .0008}[bucket]
    return volatility(candles(step), OPEN_TS)


def row(spot=50060, strike=50000, bid=.48, ask=.52, bid_size=5, ask_size=4, quote_offset=70):
    return ("KXBTC15M-TEST", OPEN, OPEN + timedelta(minutes=15),
            OPEN + timedelta(seconds=59), spot, OPEN + timedelta(seconds=59),
            OPEN + timedelta(seconds=quote_offset), strike, bid, ask, bid_size, ask_size)


def minute3(bucket, spot=50040, bid=.6, ask=.66, spot_start=120, quote_end=180, strike=50000):
    """observation() for a market with prior-hour volatility `bucket` and the given +180s inputs."""
    step = {"calm": .0002, "normal": .0005, "choppy": .0008}[bucket]
    history = candles(step) + [(OPEN_TS + spot_start, spot)]
    quote = None if bid is None else {"yes_bid": bid, "yes_ask": ask, "end_ts": OPEN_TS + quote_end}
    return observation(row() + (strike,), volatility(history, OPEN_TS), history, quote)


class PaperTests(unittest.TestCase):
    def test_minute3_calm_arm(self):
        name = "calm_vol_gap35_min3_cap70"
        data = minute3("calm")
        arm = data["strategies"][name]
        self.assertEqual((arm["direction"], arm["simulated_entry"], arm["skip_reason"]), ("yes", .66, None))
        self.assertEqual(data["volatility"]["bucket"], "calm")  # the +180s candle is not prior-hour data
        self.assertEqual((data["minute3"]["gap"], data["minute3"]["decision_s"]), (40, 180))
        self.assertEqual(minute3("calm", spot=50035)["strategies"][name]["direction"], "yes")  # inclusive
        def reason(bucket="calm", **kwargs):
            return minute3(bucket, **kwargs)["strategies"][name]["skip_reason"]
        self.assertEqual(reason(spot=50034.99), "below_threshold")
        self.assertEqual(reason(ask=.71), "above_cap")
        self.assertEqual(reason("normal"), "volatility_normal")
        self.assertEqual(reason(bid=None), "missing_capture")
        self.assertEqual(reason(spot_start=60), "missing_capture")  # spot not as of +180s
        self.assertEqual(reason(quote_end=240), "missing_capture")  # quote not as of +180s
        down = minute3("calm", spot=49950, bid=.35, ask=.4)["strategies"][name]
        self.assertEqual(down["direction"], "no")
        self.assertAlmostEqual(down["simulated_entry"], .65)
        self.assertEqual(observation(row(), vol("calm"))["strategies"][name]["skip_reason"], "missing_capture")

    def test_scan_lockout_and_single60(self):
        def snaps(points, step=1, size=5):
            """points: {second: (spot, yes_bid, yes_ask)} held until the next point, one row per `step` s."""
            rows, keys = [], sorted(points)
            for second in range(0, 120, step):
                key = max((k for k in keys if k <= second), default=None)
                if key is not None and points[key] is not None:
                    spot, bid, ask = points[key]
                    rows.append((second + .3, bid, ask, size, size, spot, 50000, True))
            return rows
        def arms(points, step=1):
            data = observation(row(), vol("calm"), snapshots=snaps(points, step))
            return data, data["strategies"]
        # Gap +40 from the start at 60c: $35 arms buy YES at the 30s mark; $50 arms never trigger.
        data, got = arms({0: (50040, .58, .60)})
        self.assertEqual(data["scan_checks_missing"], [])
        hit = got["scan_lockout_gap35_cap65"]
        self.assertEqual((hit["direction"], hit["simulated_entry"], hit["trigger"]["second"]), ("yes", .6, 30))
        self.assertEqual(hit["trigger"]["snapshot_s"], 29.3)
        self.assertEqual(got["scan_lockout_gap50_cap65"]["skip_reason"], "no_trigger")
        self.assertEqual(got["single60_gap35_cap65"]["simulated_entry"], .6)
        self.assertEqual(got["single60_gap50_cap70"]["skip_reason"], "below_threshold")
        # 68c at 10s locks out the 65c arms for good, even though the price drops back to 60c by 30s.
        _, got = arms({0: (50060, .58, .60), 10: (50060, .66, .68), 20: (50060, .58, .60)})
        locked = got["scan_lockout_gap50_cap65"]
        self.assertEqual((locked["skip_reason"], locked["lockout"]), ("locked_out", {"second": 15, "price": .68, "gap": 60}))  # 10.3s row is after the 10s check
        self.assertIsNone(locked["simulated_entry"])
        self.assertEqual(got["scan_lockout_gap50_cap70"]["trigger"]["second"], 30)
        self.assertEqual(got["single60_gap50_cap65"]["simulated_entry"], .6)  # no lockout
        # NO side: price is 1 - YES bid; below 40c is not bought, and the next mark is.
        _, got = arms({0: (49940, .65, .67), 45: (49940, .42, .44)})
        down = got["scan_lockout_gap50_cap70"]
        self.assertEqual((down["direction"], down["simulated_entry"], down["trigger"]["second"]), ("no", .58, 60))
        self.assertEqual(got["single60_gap35_cap65"]["direction"], "no")
        # A gap below the threshold is still checked against the cap for lockout.
        _, got = arms({0: (50010, .70, .72), 15: (50060, .58, .60)})
        self.assertEqual(got["scan_lockout_gap50_cap70"]["lockout"]["second"], 5)
        # Snapshots older than 5s are missing; no snapshots at all is its own reason.
        data, got = arms({0: (50060, .58, .60)}, step=7)
        self.assertIn(20, data["scan_checks_missing"])  # latest is 14.3s: too old
        self.assertNotIn(30, data["scan_checks_missing"])  # 28.3s
        unknown = [r[:7] + (False,) for r in snaps({0: (50060, .58, .60)})]
        self.assertEqual(observation(row(), snapshots=unknown)["strategies"]["scan_lockout_gap35_cap70"]
                         ["skip_reason"], "missing_snapshots")  # strike not yet known
        _, got = arms({})
        self.assertEqual(got["scan_lockout_gap35_cap70"]["skip_reason"], "missing_snapshots")
        self.assertEqual(got["single60_gap35_cap70"]["skip_reason"], "missing_snapshot")
        # The rule has no displayed-size condition.
        got = observation(row(), vol("calm"), snapshots=snaps({0: (50060, .58, .60)}, size=0))["strategies"]
        self.assertEqual(got["scan_lockout_gap50_cap65"]["simulated_entry"], .6)
        self.assertEqual(got["single60_gap50_cap65"]["simulated_entry"], .6)

    def test_early_lockout_buys_only_at_60s(self):
        def snaps(points):
            rows, keys = [], sorted(points)
            for second in range(0, 120):
                spot, bid, ask = points[max(k for k in keys if k <= second)]
                rows.append((second + .3, bid, ask, 5, 5, spot, 50000, True))
            return rows
        def arms(points):
            return observation(row(), vol("calm"), snapshots=snaps(points))["strategies"]
        # Qualifies from the start: the 120s scan buys at 30s, the early arms wait for 60s.
        got = arms({0: (50060, .58, .60)})
        self.assertEqual(got["scan_lockout_gap50_cap65"]["trigger"]["second"], 30)
        for name in ("early5_lockout_gap50_cap65", "early15_lockout_gap50_cap65"):
            self.assertEqual((got[name]["trigger"]["second"], got[name]["simulated_entry"]), (60, .6))
        # 68c only from 20s to 25s: the 5s arm locks out at 25s (24.3s row), the 15s arm never sees it.
        got = arms({0: (50060, .58, .60), 20: (50060, .66, .68), 26: (50060, .58, .60)})
        self.assertEqual(got["early5_lockout_gap50_cap65"]["lockout"], {"second": 25, "price": .68, "gap": 60})
        self.assertEqual(got["early15_lockout_gap50_cap65"]["trigger"]["second"], 60)
        # Gap reaches $50 only at 50s: every arm buys at 60s; a later spike is after the buy.
        got = arms({0: (50040, .58, .60), 50: (50060, .58, .60), 70: (50060, .70, .72)})
        self.assertEqual(got["early5_lockout_gap50_cap70"]["trigger"]["second"], 60)
        self.assertEqual(got["scan_lockout_gap50_cap70"]["trigger"]["second"], 60)
        # Gap only qualifies after 60s: no buy at the single 60s mark.
        got = arms({0: (50040, .58, .60), 61: (50060, .58, .60)})
        self.assertEqual(got["early15_lockout_gap50_cap70"]["skip_reason"], "no_trigger")
        self.assertEqual(got["scan_lockout_gap50_cap70"]["trigger"]["second"], 90)

    def test_skip_filter_and_fade(self):
        from research.paper import skip_filter, streak
        def history(*results):
            return [(f"KXBTC15M-P{k}", OPEN - timedelta(minutes=15 * k), r) for k, r in enumerate(results, 1)]
        def hours(last=50000.0, hour_ago=50000.0, low=49800.0, high=50200.0):
            """3h of candles finished by +60s: flat 50000 within [low, high], `hour_ago` an hour before."""
            rows = []
            for start in range(OPEN_TS + 60 - 3 * 3600, OPEN_TS + 1, 60):
                close = hour_ago if start == OPEN_TS + 60 - 3600 else last if start == OPEN_TS else 50000.0
                rows.append((start, close, min(low, close), max(high, close)))
            return rows + [(OPEN_TS + 60, 99999.0, 1.0, 99999.0)]  # finishes after the decision: ignored
        prior = streak(history("yes", "yes", "yes"), OPEN_TS)
        self.assertEqual(prior["value"], "yes")
        self.assertIsNone(streak(history("yes", "no", "yes"), OPEN_TS)["value"])
        self.assertFalse(streak(history("yes", "yes", None), OPEN_TS)["known"])
        self.assertFalse(streak(history("yes", "yes"), OPEN_TS)["known"])
        mixed = streak(history("no", "yes", "no"), OPEN_TS)
        # Streak matches only the same side.
        self.assertEqual(skip_filter("yes", 50000, hours(), prior, OPEN_TS)["fired"], ["streak3_same_side"])
        self.assertEqual(skip_filter("no", 50000, hours(), prior, OPEN_TS)["fired"], [])
        # Range: spot included; 50170 is at 92.5% of [49800, 50200] -> blocks YES only.
        top = skip_filter("yes", 50170, hours(hour_ago=50100), mixed, OPEN_TS)
        self.assertEqual((top["fired"], round(top["range_position"], 3)), (["range_3h_extreme"], .925))
        self.assertEqual(skip_filter("no", 50170, hours(hour_ago=50100), mixed, OPEN_TS)["fired"], [])
        self.assertEqual(skip_filter("no", 49820, hours(hour_ago=49900), mixed, OPEN_TS)["fired"], ["range_3h_extreme"])
        self.assertEqual(skip_filter("yes", 50300, hours(), mixed, OPEN_TS)["range_position"], 1)
        # 1-hour move: strictly more than $150 in the entry direction.
        rows = hours(hour_ago=49840, low=49000, high=51000)
        self.assertEqual(skip_filter("yes", 50000, rows, mixed, OPEN_TS)["fired"], ["move_1h_with_entry"])
        self.assertEqual(skip_filter("no", 50000, rows, mixed, OPEN_TS)["fired"], [])
        self.assertEqual(skip_filter("yes", 49990, rows, mixed, OPEN_TS)["fired"], [])  # $150 exactly
        missing = skip_filter("yes", 50000, None, streak([], OPEN_TS), OPEN_TS)
        self.assertEqual((missing["fired"], len(missing["unavailable"])), ([], 3))

        def snaps(spot=50060, bid=.58, ask=.60):
            return [(second + .3, bid, ask, 5, 5, spot, 50000, True) for second in range(120)]
        def arms(results, **kwargs):
            return observation(row(), vol("calm"), hours(), snapshots=snaps(**kwargs),
                               history=history(*results))["strategies"]
        got = arms(("yes", "yes", "yes"))
        self.assertEqual(got["early5_lockout_gap35_cap65"]["simulated_entry"], .6)
        blocked = got["early5_lockout_gap35_cap65_skipf"]
        self.assertEqual((blocked["skip_reason"], blocked["simulated_entry"], blocked["skip_filter"]["fired"]),
                         ("skip_filter", None, ["streak3_same_side"]))
        self.assertEqual((got["fade_streak3"]["direction"], got["fade_streak3"]["simulated_entry"]), ("no", .42))
        got = arms(("no", "yes", "yes"))
        self.assertEqual(got["early5_lockout_gap35_cap75_skipf"]["simulated_entry"], .6)
        self.assertEqual(got["fade_streak3"]["skip_reason"], "no_streak")
        # 72c: locks out the 65c arm, buys under the 75c cap; the fade side (1 - .70) is in 5-95c.
        got = arms(("no", "no", "no"), bid=.70, ask=.72)
        self.assertEqual(got["early5_lockout_gap35_cap65"]["skip_reason"], "locked_out")
        self.assertEqual(got["early5_lockout_gap35_cap75"]["simulated_entry"], .72)
        self.assertEqual(got["early5_lockout_gap35_cap75_skipf"]["simulated_entry"], .72)
        self.assertEqual((got["fade_streak3"]["direction"], got["fade_streak3"]["simulated_entry"]), ("yes", .72))
        self.assertEqual(arms(("no", "no", "no"), bid=.96, ask=.97)["fade_streak3"]["skip_reason"], "above_cap")
        self.assertEqual(arms(("yes", "yes", None))["fade_streak3"]["skip_reason"], "missing_history")

    def test_cap70_skip_filter_variants(self):
        def history(*results):
            return [(f"KXBTC15M-P{k}", OPEN - timedelta(minutes=15 * k), r) for k, r in enumerate(results, 1)]
        def hours(hour_ago=50000.0):
            rows = [(start, hour_ago if start == OPEN_TS + 60 - 3600 else 50000.0, 49000.0, 51000.0)
                    for start in range(OPEN_TS + 60 - 3 * 3600, OPEN_TS + 1, 60)]
            return rows
        def arms(results, spot=50040, bid=.58, ask=.60, hour_ago=50000.0):
            snaps = [(second + .3, bid, ask, 5, 5, spot, 50000, True) for second in range(120)]
            return observation(row(), vol("calm"), hours(hour_ago), snapshots=snaps,
                               history=history(*results))["strategies"]
        base = "early5_lockout_gap35_cap70"
        s4, s3 = base + "_skip_streak4", base + "_skip_streak3"
        no55, gap50 = base + "_streak3_no55_60", base + "_streak3_gap50"
        # 3 YES then NO: the streak-3 arms skip a YES entry, the streak-4 baseline buys.
        got = arms(("yes", "yes", "yes", "no"))
        self.assertEqual(got[s4]["simulated_entry"], .6)
        self.assertEqual((got[s3]["skip_reason"], got[s3]["skip_filter"]["fired"]),
                         ("skip_filter", ["streak3_same_side"]))
        got = arms(("yes", "yes", "yes", "yes"))
        self.assertEqual(got[s4]["skip_filter"]["fired"], ["streak4_same_side"])
        # 55-60c band: 55c skipped, 60c (upper bound excluded) bought; gap $40 is below $50.
        got = arms(("no", "yes", "yes", "yes"), bid=.53, ask=.55)
        self.assertEqual(got[no55]["skip_filter"]["fired"], ["entry_55_60"])
        self.assertEqual(got[s3]["simulated_entry"], .55)
        self.assertEqual(got[gap50]["skip_reason"], "no_trigger")
        got = arms(("no", "yes", "yes", "yes"), spot=50060)
        self.assertEqual((got[no55]["simulated_entry"], got[gap50]["simulated_entry"]), (.6, .6))
        # Trend: $360 strictly, in the entry direction (the older $150 arms skip at $200).
        got = arms(("no", "yes", "yes", "yes"), hour_ago=49840)
        self.assertEqual(got[s3]["simulated_entry"], .6)
        self.assertEqual(got["early5_lockout_gap35_cap65_skipf"]["skip_filter"]["fired"], ["move_1h_with_entry"])
        got = arms(("no", "yes", "yes", "yes"), hour_ago=49670)
        self.assertEqual(got[s3]["skip_filter"]["fired"], ["move_1h_with_entry"])
        # 70c lockout carries through from the base arm.
        self.assertEqual(arms(("no", "yes", "yes", "yes"), bid=.70, ask=.72)[s4]["skip_reason"], "locked_out")

    def test_minute3_quote_uses_candle_ending_at_180s(self):
        from unittest import mock
        from research import paper
        end = OPEN_TS + 180
        payload = {"candlesticks": [
            {"end_period_ts": end - 60, "yes_bid": {"close_dollars": "0.5000"}, "yes_ask": {"close_dollars": "0.5200"}},
            {"end_period_ts": end, "yes_bid": {"close": "0.6000"}, "yes_ask": {"close": "0.6600"}}]}
        with mock.patch.object(paper, "paced_json", return_value=payload) as fetch:
            self.assertEqual(paper.kalshi_minute3_quote("KXBTC15M-TEST", OPEN_TS),
                             {"yes_bid": .6, "yes_ask": .66, "end_ts": end})
        self.assertIn(f"end_ts={end}", fetch.call_args[0][0])
        with mock.patch.object(paper, "paced_json", return_value={"candlesticks": payload["candlesticks"][:1]}):
            self.assertIsNone(paper.kalshi_minute3_quote("KXBTC15M-TEST", OPEN_TS))

    def test_gap_thresholds_and_side_specific_book(self):
        data = observation(row())
        self.assertEqual(data["strategies"]["gap_50"]["direction"], "yes")
        self.assertEqual(data["strategies"]["gap_50"]["simulated_entry"], .52)
        self.assertEqual(data["strategies"]["gap_62_50"]["skip_reason"], "below_threshold")
        self.assertEqual(data["strategies"]["gap_25"]["direction"], "yes")
        self.assertEqual(data["strategies"]["gap_35"]["direction"], "yes")
        self.assertEqual(observation(row(spot=50025))["strategies"]["gap_25"]["skip_reason"],
                         "below_threshold")
        self.assertEqual(observation(row(spot=50035))["strategies"]["gap_35"]["skip_reason"],
                         "below_threshold")
        self.assertIsNone(observation(row(spot=50050))["strategies"]["gap_50"]["direction"])
        down = observation(row(spot=49930, bid=.4, ask=.42))
        self.assertEqual(down["strategies"]["gap_62_50"]["direction"], "no")
        self.assertAlmostEqual(down["strategies"]["gap_62_50"]["simulated_entry"], .6)

    def test_sixty_five_dollar_arm_and_quote_must_follow_signal(self):
        data = observation(row(spot=50066))
        self.assertEqual(data["strategies"]["gap_65"]["direction"], "yes")
        self.assertEqual(observation(row(spot=50065))["strategies"]["gap_65"]["skip_reason"],
                         "below_threshold")
        early = observation(row(quote_offset=50))["strategies"]["gap_50"]
        self.assertEqual(early["skip_reason"], "quote_precedes_signal")
        self.assertIsNone(early["simulated_entry"])
        self.assertNotIn("mastermind", data["strategies"])

    def test_no_invented_signal_or_fill(self):
        self.assertEqual(observation(row(spot=None))["strategies"]["gap_50"]["skip_reason"],
                         "missing_signal")
        self.assertEqual(observation(row(bid=None))["strategies"]["gap_50"]["skip_reason"],
                         "missing_quote")
        self.assertEqual(observation(row(ask_size=.5))["strategies"]["gap_50"]["skip_reason"],
                         "insufficient_displayed_size")
        self.assertIsNone(observation(row(bid=.6, ask=.5))["strategies"]["gap_50"]["simulated_entry"])

    def test_prior_hour_volatility_buckets_without_lookahead(self):
        self.assertEqual([vol(b)["bucket"] for b in ("calm", "normal", "choppy")],
                         ["calm", "normal", "choppy"])
        normal = vol("normal")
        self.assertEqual(normal["returns"], 60)
        self.assertLess(VOL_CALM_BELOW, normal["fraction"])
        self.assertLess(normal["fraction"], VOL_CHOPPY_ABOVE)
        self.assertAlmostEqual(normal["dollars_15m"], normal["fraction"] * normal["price"])
        # Candles starting at or after the open have not finished by then and must be ignored.
        future = candles(.0005) + [(OPEN_TS, 90000), (OPEN_TS + 60, 10000)]
        self.assertEqual(volatility(future, OPEN_TS), normal)
        self.assertIsNone(volatility(candles(.0005)[:40], OPEN_TS)["bucket"])

    def test_volatility_arms_require_bucket_inclusive_gap_and_cap(self):
        arms = observation(row(spot=50050), vol("normal"))["strategies"]
        self.assertEqual(arms["normal_vol_gap50_cap70"]["simulated_entry"], .52)
        self.assertIsNone(arms["gap_50"]["direction"])  # existing arms stay strict
        self.assertEqual(arms["choppy_vol_gap75_cap70"]["skip_reason"], "volatility_normal")
        capped = observation(row(spot=50060, bid=.70, ask=.71), vol("normal"))["strategies"]
        self.assertEqual(capped["normal_vol_gap50_cap70"]["skip_reason"], "above_cap")
        self.assertIsNone(capped["normal_vol_gap50_cap70"]["simulated_entry"])
        at_cap = observation(row(spot=50060, bid=.69, ask=.70), vol("normal"))["strategies"]
        self.assertEqual(at_cap["normal_vol_gap50_cap70"]["simulated_entry"], .70)
        choppy = observation(row(spot=49925, bid=.40, ask=.42), vol("choppy"))
        self.assertEqual(choppy["strategies"]["choppy_vol_gap75_cap70"]["direction"], "no")
        self.assertAlmostEqual(choppy["strategies"]["choppy_vol_gap75_cap70"]["simulated_entry"], .60)
        self.assertEqual(observation(row(spot=49926), vol("choppy"))["strategies"]
                         ["choppy_vol_gap75_cap70"]["skip_reason"], "below_threshold")
        self.assertEqual(choppy["volatility"]["bucket"], "choppy")
        missing = observation(row(spot=50100))["strategies"]["normal_vol_gap50_cap70"]
        self.assertEqual(missing["skip_reason"], "missing_volatility")

    def test_earlier_experiment_payloads_report_only_their_arms(self):
        old = observation(row())
        for name in ("normal_vol_gap50_cap70", "choppy_vol_gap75_cap70"):
            del old["strategies"][name]
        summary = summarize([(old, "yes")], OPEN, "delayed_gap_v3")
        self.assertEqual(summary["experiment"], "delayed_gap_v3")
        self.assertNotIn("normal_vol_gap50_cap70", summary["strategies"])
        self.assertEqual(summary["strategies"]["gap_50"]["wins"], 1)

    def test_pending_settlement_and_fee_adjusted_summary(self):
        yes = observation(row())
        no = observation(row(spot=49930))
        pending = observation(row(spot=50070))
        summary = summarize([(yes, "yes"), (no, "yes"), (pending, None)], OPEN)
        stats = summary["strategies"]["gap_50"]
        self.assertEqual((stats["signals"], stats["simulated_entries"], stats["settled"], stats["wins"]),
                         (3, 3, 2, 1))
        self.assertAlmostEqual(stats["total_net"], (1 - .52 - .02) + (0 - .52 - .02))
        self.assertEqual(summary["days_utc"]["2026-12-25"]["observed_markets"], 3)
        no_quote = observation(row(bid=None))
        stats = summarize([(no_quote, "yes")], OPEN)["strategies"]["gap_50"]
        self.assertEqual((stats["signal_accuracy"], stats["simulated_entries"], stats["accuracy"]),
                         (1, 0, None))

    def test_compact_report_keeps_every_strategy_and_both_wilson_bounds(self):
        summary = summarize([(observation(row()), "yes"), (observation(row(spot=49930)), "yes")], OPEN)
        lines = report_lines(summary)
        self.assertEqual(len(lines), 1 + len(summary["strategies"]))
        gap50 = next(line for line in lines if line.startswith("PAPER gap_50:"))
        low, high = summary["strategies"]["gap_50"]["accuracy_wilson95"]
        self.assertIn(f"wilson95={low*100:.1f}-{high*100:.1f}%", gap50)
        self.assertIn("acc=1/2=50.0%", gap50)
        self.assertTrue(all("\n" not in line for line in lines))


if __name__ == "__main__":
    unittest.main()
