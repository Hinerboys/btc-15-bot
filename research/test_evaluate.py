import random
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from research.evaluate import fee, fit, fold_progress, metrics, walk_forward
from research.features import FEATURES
from research.report import write_report


def rows_fixture(days=12):
    rng = random.Random(42)
    rows = []
    for i in range(days*96):
        row = {name: rng.uniform(-1, 1) for name in FEATURES}
        row.update(ticker=f"KXBTC15M-{i}", open_ts=i*900, decision_ts=i*900,
                   close_ts=i*900+900, settlement_ts=i*900+960,
                   eligible=1, result="yes" if row["spot_strike"] > 0 else "no",
                   regime="chop:lowvol:middle", yes_ask=None, no_ask=None)
        rows.append(row)
    return rows


class EvaluationTests(unittest.TestCase):
    def test_exact_fee_and_missing_prices(self):
        self.assertEqual(fee(.5), .02)
        self.assertEqual(fee(.5, 100), .0175)
        row = rows_fixture(1)[0]
        result = metrics([(row, 1)], 2)
        self.assertEqual(result["coverage"], .5)
        self.assertEqual(result["quoted_trades"], 0)
        self.assertIsNone(result["quoted_ev_taker"])

    def test_quote_ev_uses_selected_side_and_fees(self):
        row = rows_fixture(1)[0]
        row.update(result="no", yes_ask=.3, no_ask=.8)
        result = metrics([(row, -1)], 1)
        self.assertAlmostEqual(result["quoted_ev_taker"], 1-.8-fee(.8))
        self.assertEqual(result["quoted_accuracy"], 1)
        self.assertEqual(result["quoted_yes_trades"], 0)
        self.assertEqual(result["quoted_no_trades"], 1)
        self.assertAlmostEqual(result["quoted_gross_ev"], .2)
        self.assertAlmostEqual(result["quoted_mean_fee"], fee(.8))
        self.assertAlmostEqual(result["quoted_ev_taker"],
                               result["quoted_accuracy"] - result["quoted_mean_price"]
                               - result["quoted_mean_fee"])

    def test_quote_ev_ignores_prices_outside_binary_contract_range(self):
        row = rows_fixture(1)[0]
        row.update(result="yes", yes_ask=1.2, no_ask=0)
        result = metrics([(row, 1)], 1)
        self.assertEqual(result["quoted_trades"], 0)
        self.assertIsNone(result["quoted_ev_taker"])

    def test_spot_thresholds_map_to_dollar_gaps(self):
        result = walk_forward(rows_fixture(8), train_days=7, test_days=1, trials=0, min_trades=10)
        self.assertEqual(result["configuration"]["spot_threshold_gap_dollars"],
                         {"spot_threshold_1": 25, "spot_threshold_1.4": 35,
                          "spot_threshold_2": 50, "spot_threshold_2.5": 62.5,
                          "spot_threshold_2.6": 65})
        self.assertNotIn("mastermind", result["strategies"])

    def test_report_shows_quote_ev_diagnostics(self):
        rows = rows_fixture(8)
        result = walk_forward(rows, train_days=7, test_days=1, trials=0, min_trades=10)
        with tempfile.TemporaryDirectory() as tmp:
            write_report(result, rows, Path(tmp), charts=False)
            report = (Path(tmp)/"REPORT.md").read_text()
        self.assertIn("Quote accuracy | Mean quote price | Quote EV, taker", report)
        self.assertIn("ending 60 seconds before market open", report)
        self.assertIn("strict $62.50 gap", report)

    def test_future_label_changes_cannot_change_first_fold_model(self):
        rows = rows_fixture()
        original = walk_forward(rows, train_days=7, test_days=2, trials=8, min_trades=10)
        changed = deepcopy(rows)
        for row in changed:
            if row["decision_ts"] >= 7*86400:
                row["result"] = "no" if row["result"] == "yes" else "yes"
        altered = walk_forward(changed, train_days=7, test_days=2, trials=8, min_trades=10)
        self.assertEqual(original["folds"][0], altered["folds"][0])
        self.assertNotEqual(original["strategies"]["spot_vs_strike"]["accuracy"],
                            altered["strategies"]["spot_vs_strike"]["accuracy"])

    def test_unsettled_training_labels_are_excluded(self):
        rows = rows_fixture()
        for row in rows:
            row["settlement_ts"] = None
        result = walk_forward(rows, train_days=7, test_days=2, trials=1, min_trades=10)
        self.assertTrue(all(fold["weighted"] is None for fold in result["folds"]))
        self.assertEqual(result["strategies"]["weighted"]["trades"], 0)

    def test_ineligible_rows_stay_in_coverage_denominator(self):
        rows = rows_fixture()
        rows[-1]["eligible"] = 0
        result = walk_forward(rows, train_days=7, test_days=7, trials=0, min_trades=10)
        self.assertEqual(result["oos_markets"], 5*96)
        self.assertEqual(result["strategies"]["always_yes"]["trades"], 5*96-1)

    def test_fold_progress_logs_each_quarter_once(self):
        self.assertEqual([f+1 for f in range(377) if fold_progress(f, 377)], [95, 189, 283, 377])
        self.assertEqual([f+1 for f in range(3) if fold_progress(f, 3)], [1, 2, 3])

    def test_no_oos_fails_explicitly(self):
        with self.assertRaises(ValueError):
            walk_forward(rows_fixture(1))

    def test_reproducible_selection(self):
        rows = rows_fixture()
        self.assertEqual(fit(rows, 4, 17, 10, 1), fit(rows, 4, 17, 10, 1))


if __name__ == "__main__":
    unittest.main()
