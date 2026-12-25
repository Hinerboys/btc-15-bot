import unittest
from datetime import datetime, timedelta, timezone

from research.paper import observation, summarize


OPEN = datetime(2026, 12, 25, tzinfo=timezone.utc)


def row(spot=50060, strike=50000, bid=.48, ask=.52, bid_size=5, ask_size=4,
        model_decision="UP", model_score=8, model_offset=60):
    return ("KXBTC15M-TEST", OPEN, OPEN + timedelta(minutes=15),
            OPEN + timedelta(seconds=59), spot, OPEN + timedelta(seconds=59),
            OPEN + timedelta(seconds=70), strike, bid, ask, bid_size, ask_size,
            model_decision, model_score, "mastermind-test",
            OPEN + timedelta(seconds=model_offset), model_offset)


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

    def test_mastermind_vote_and_gap_confirmation(self):
        yes = observation(row(spot=50060, model_decision="UP"))
        self.assertEqual(yes["strategies"]["mastermind"]["direction"], "yes")
        self.assertEqual(yes["strategies"]["gap_50_mastermind"]["direction"], "yes")
        disagree = observation(row(spot=50060, model_decision="DOWN"))
        self.assertEqual(disagree["strategies"]["gap_50_mastermind"]["skip_reason"],
                         "mastermind_disagrees")
        stay = observation(row(spot=50060, model_decision="STAY"))
        self.assertEqual(stay["strategies"]["gap_50_mastermind"]["skip_reason"], "mastermind_stay")
        missing = observation(row(spot=50060, model_decision=None, model_score=None))
        self.assertEqual(missing["strategies"]["gap_50_mastermind"]["skip_reason"],
                         "missing_mastermind")
        late = observation(row(spot=50060, model_decision="UP", model_offset=80))
        self.assertEqual(late["strategies"]["gap_50_mastermind"]["direction"], "yes")
        self.assertEqual(late["strategies"]["gap_50_mastermind"]["skip_reason"],
                         "quote_precedes_signal")
        self.assertIsNone(late["strategies"]["gap_50_mastermind"]["simulated_entry"])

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


if __name__ == "__main__":
    unittest.main()
