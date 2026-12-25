import tempfile
import unittest
from pathlib import Path

from research.backfill import connect
from research.features import build_rows, mastermind


def fixture(db):
    opening = 200000 // 60 * 60
    for ts in range(opening - 1450*60, opening+300, 60):
        price = 10000 + (ts-opening)/60*.02
        db.execute("INSERT INTO candles VALUES (?,?,?,?,?,?)",
                   (ts, price-.1, price+.1, price, price, 1))
    db.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
               ("KXBTC15M-A", opening, opening+900, 10000, 10010, "yes", opening+960,
                "/markets", "{}"))
    db.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
               ("KXBTC15M-PREV", opening-900, opening, 9990, 10000, "no", opening+30,
                "/markets", "{}"))
    return opening


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.tmp.name) / "history.sqlite")
        self.opening = fixture(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_future_candles_and_labels_cannot_change_features(self):
        before = build_rows(self.db)[1]
        self.db.execute("UPDATE candles SET high=99999,close=99999 WHERE ts>=?", (self.opening,))
        self.db.execute("UPDATE markets SET result='no',expiration_value=1 WHERE ticker='KXBTC15M-A'")
        after = build_rows(self.db)[1]
        for key in before:
            if key not in ("result", "expiration_value"):
                self.assertEqual(before[key], after[key], key)
        self.assertEqual(before["history_count"], 0)
        self.assertLessEqual(before["spot_ts"], before["decision_ts"]-2)

    def test_quote_and_previous_settlement_only_after_available(self):
        self.db.execute("INSERT INTO quotes VALUES ('KXBTC15M-A',?,.45,.55,'{}')",
                        (self.opening+60,))
        self.db.execute("INSERT INTO quotes VALUES ('KXBTC15M-A',?,.95,.99,'{}')",
                        (self.opening+120,))
        at_open = build_rows(self.db)[1]
        at70 = build_rows(self.db, offset=70)[1]
        self.assertIsNone(at_open["yes_ask"])
        self.assertEqual(at70["yes_ask"], .55)
        self.assertAlmostEqual(at70["no_ask"], .55)
        self.assertEqual(at70["previous_result"], -1)
        self.assertEqual(at70["history_count"], 1)

    def test_gap_is_explicit_and_never_filled(self):
        self.db.execute("DELETE FROM candles WHERE ts=?", (self.opening-600,))
        row = build_rows(self.db)[1]
        self.assertEqual(row["eligible"], 0)
        self.assertEqual(row["missing"], "incomplete_24h_candles")

    def test_original_mastermind_buckets(self):
        self.assertEqual(mastermind({5: 4, 10: 12, 15: 50, 30: 120, 60: -30}, .1, []), -9)

    def test_rolling_windows_match_direct_causal_calculation(self):
        row = build_rows(self.db, offset=70)[1]
        cutoff = row["decision_ts"]-2
        last = (cutoff-60)//60*60
        candles = self.db.execute("SELECT * FROM candles WHERE ts>=? AND ts<=? ORDER BY ts",
                                  (last-1440*60, last)).fetchall()
        spot = candles[-1]["close"]
        for window in (30, 60, 240, 1440):
            high = max(c["high"] for c in candles[-window:])
            low = min(c["low"] for c in candles[-window:])
            self.assertAlmostEqual(row[f"range_position_{window}"], 2*(spot-low)/(high-low)-1)
        path = sum(abs(candles[i]["close"]-candles[i-1]["close"])
                   for i in range(len(candles)-60, len(candles)))
        self.assertAlmostEqual(row["trend_efficiency"],
                               abs(spot-candles[-61]["close"])/path)

    def test_invalid_candle_is_not_hidden_by_window_preprocessing(self):
        self.db.execute("UPDATE candles SET high=NULL WHERE ts=?", (self.opening-600,))
        self.assertEqual(build_rows(self.db)[1]["missing"], "invalid_candles")

    def test_late_result_is_ordered_by_close_not_settlement(self):
        self.db.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
                       ("KXBTC15M-OLDER", self.opening-1800, self.opening-900, 9990,
                        10000, "yes", self.opening+60, "/markets", "{}"))
        row = next(r for r in build_rows(self.db, offset=70) if r["ticker"] == "KXBTC15M-A")
        self.assertEqual(row["history_count"], 2)
        self.assertEqual(row["previous_result"], -1)


if __name__ == "__main__":
    unittest.main()
