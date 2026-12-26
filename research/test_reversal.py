import tempfile
import unittest
from pathlib import Path

from research.backfill import connect
from research.reversal import live_streaks, records, study, trade_value
from research.test_features import fixture


def record(direction, result, recent=(), wins=(), move=None):
    return {"ticker": "T", "decision_ts": 0, "result": result, "direction": direction,
            "yes_ask": None, "no_ask": None, "previous_known": True,
            "recent_results": list(recent), "recent_signal_wins": list(wins),
            "move": move or {}, "strike_drift": {}}


class ReversalTests(unittest.TestCase):
    def test_previous_market_counts_only_after_it_settled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp)/"history.sqlite")
            opening = fixture(db)  # previous market settles 30s after this market opens
            at_open = next(r for r in records(db, 0, 15) if r["ticker"] == "KXBTC15M-A")
            at70 = next(r for r in records(db, 70, 15) if r["ticker"] == "KXBTC15M-A")
            db.close()
        self.assertEqual(at_open["recent_results"], [])
        self.assertFalse(at_open["previous_known"])
        self.assertEqual(at70["recent_results"], ["no"])
        self.assertTrue(at70["previous_known"])

    def test_fade_and_stay_out_policies_use_triggered_markets_only(self):
        losing_streak = [record(1, "no", wins=(False, False, False))]*4
        normal = [record(1, "yes")]*6
        result = study(losing_streak + normal)
        streak = next(t for t in result["triggers"] if t["name"] == "signal_loss_streak_3")
        self.assertEqual(streak["triggered"], 4)
        self.assertEqual(streak["follow"]["accuracy"], 0)
        self.assertEqual(streak["fade"]["accuracy"], 1)
        self.assertEqual(streak["policy_stay_out"]["trades"], 6)
        self.assertEqual(streak["policy_fade"]["trades"], 10)
        self.assertEqual(streak["policy_fade"]["wins"], 10)
        self.assertAlmostEqual(trade_value(1, "no", .5), -.52)

    def test_move_relation_is_relative_to_signal(self):
        result = study([record(-1, "no", move={3: -250}), record(1, "yes", move={3: -250})])
        hits = {t["name"]: t["triggered"] for t in result["triggers"]}
        self.assertEqual(hits["move_3m_200_signal_with"], 1)
        self.assertEqual(hits["move_3m_200_signal_against"], 1)
        self.assertEqual(hits["move_3m_300_signal_with"], 0)

    def test_live_streak_follow_up(self):
        summary = live_streaks([-1, -1, -1, 2, -1, -1, -1, -1, -3])
        self.assertEqual(summary["next_trade_after_3_losses"], {"cases": 3, "next_won": 1})
        self.assertEqual(summary["next_trade_after_4_losses"], {"cases": 1, "next_won": 0})




class QuoteEvTests(unittest.TestCase):
    def test_cap_and_uncovered_markets(self):
        from research.quote_ev import rule_rows
        def row(spot, result, yes_ask=None, no_ask=None):
            return {"eligible": 1, "result": result, "spot": spot, "strike": 100,
                    "yes_ask": yes_ask, "no_ask": no_ask}
        rows = [row(150, "yes", yes_ask=.70), row(160, "no", yes_ask=.71),
                row(40, "no", no_ask=.55), row(150, "yes"), row(120, "yes", yes_ask=.5)]
        capped = rule_rows(rows, 50, .70)
        self.assertEqual((capped["signals"], capped["quoted"], capped["trades"]), (4, 3, 2))
        self.assertEqual(capped["wins"], 2)
        self.assertAlmostEqual(capped["total"], (1-.70-.02) + (1-.55-.02))
        self.assertEqual(rule_rows(rows, 50, None)["trades"], 3)


if __name__ == "__main__":
    unittest.main()
