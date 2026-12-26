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


def capture(spot=50040, bid=.6, ask=.66, received=181, book=182, age=1, bid_size=2, ask_size=3):
    traded = OPEN + timedelta(seconds=received - age)
    return {"spot": spot, "spot_time": traded.isoformat().replace("+00:00", "Z"),
            "spot_received_s": received, "book_at_s": book, "yes_bid": bid, "yes_ask": ask,
            "yes_bid_size": bid_size, "yes_ask_size": ask_size}


def minute3(cap, strike=50000):
    return row() + (strike, cap)


class PaperTests(unittest.TestCase):
    def test_minute3_calm_arm(self):
        name = "calm_vol_gap35_min3_cap70"
        data = observation(minute3(capture()), vol("calm"))
        arm = data["strategies"][name]
        self.assertEqual((arm["direction"], arm["simulated_entry"], arm["skip_reason"]), ("yes", .66, None))
        self.assertEqual(data["minute3"]["gap"], 40)
        self.assertEqual(data["minute3"]["decision_s"], 182)
        self.assertEqual(observation(minute3(capture(spot=50035)), vol("calm"))["strategies"][name]["direction"],
                         "yes")  # inclusive
        def reason(cap, bucket="calm"):
            return observation(minute3(cap), vol(bucket))["strategies"][name]["skip_reason"]
        self.assertEqual(reason(capture(spot=50034.99)), "below_threshold")
        self.assertEqual(reason(capture(ask=.71)), "above_cap")
        self.assertEqual(reason(capture(), "normal"), "volatility_normal")
        self.assertEqual(reason(None), "missing_capture")
        self.assertEqual(reason(capture(received=176, book=177)), "stale_capture")
        self.assertEqual(reason(capture(age=8)), "stale_capture")
        self.assertEqual(reason(capture(book=180.5)), "stale_capture")  # quote before spot
        self.assertEqual(reason(capture(ask_size=0)), "insufficient_displayed_size")
        down = observation(minute3(capture(spot=49950, bid=.35, ask=.4)), vol("calm"))["strategies"][name]
        self.assertEqual(down["direction"], "no")
        self.assertAlmostEqual(down["simulated_entry"], .65)
        self.assertEqual(observation(row(), vol("calm"))["strategies"][name]["skip_reason"], "missing_capture")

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
