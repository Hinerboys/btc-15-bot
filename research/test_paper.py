import unittest
from datetime import datetime, timedelta, timezone

from research.paper import observation, report_lines, summarize


OPEN = datetime(2026, 12, 25, tzinfo=timezone.utc)


def row(spot=50060, strike=50000, bid=.48, ask=.52, bid_size=5, ask_size=4, quote_offset=70):
    return ("KXBTC15M-TEST", OPEN, OPEN + timedelta(minutes=15),
            OPEN + timedelta(seconds=59), spot, OPEN + timedelta(seconds=59),
            OPEN + timedelta(seconds=quote_offset), strike, bid, ask, bid_size, ask_size)


class PaperTests(unittest.TestCase):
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
