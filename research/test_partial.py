import argparse
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from research.backfill import connect, market_history, state
from research.features import DECISION_OFFSETS
from research.partial import captured_test, run_partial
from research.run import synthetic_history


def captures(n=50):
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows = []
    for i in range(n):
        opened = start + timedelta(minutes=15*i)
        capture = opened + timedelta(seconds=30)
        rows.append((f"KXBTC15M-{i}", opened, opened+timedelta(minutes=15),
                     "yes" if i % 2 else "no", capture, 10020, 10000, .48, .52,
                     capture-timedelta(seconds=1), 1))
    return rows


class PartialTests(unittest.TestCase):
    def test_partial_captured_test_uses_chronological_holdout_and_missing_denominator(self):
        rows = captures()
        newest = list(rows[-1])
        newest[4] = None
        rows[-1] = tuple(newest)
        result = captured_test(rows)
        self.assertEqual(result["earlier_markets"], 35)
        self.assertEqual(result["holdout_markets"], 15)
        self.assertEqual(result["strategies"]["always_yes"]["trades"], 14)
        self.assertEqual(result["strategies"]["spot_gap_25"]["trades"], 0)
        self.assertAlmostEqual(result["strategies"]["spot_gap_15"]["coverage"], 14/15)
        self.assertIn("exploratory", result["limitations"][0])

    def test_no_lookahead_and_stale_spot_stays_out(self):
        rows = captures()
        last = list(rows[-1])
        last[9] = last[4]+timedelta(seconds=1)
        rows[-1] = tuple(last)
        result = captured_test(rows)
        self.assertEqual(result["usable_snapshots"], 14)
        self.assertEqual(result["strategies"]["always_yes"]["trades"], 14)
        self.assertIsNone(captured_test(captures(10)))
        no_spot = []
        for row in captures():
            row = list(row)
            row[5] = None
            no_spot.append(tuple(row))
        self.assertIsNone(captured_test(no_spot))

    def test_collector_publishes_page_before_state_is_committed(self):
        class Store:
            def __init__(self):
                self.saved = []
                self.fail = True
            def save_history_rows(self, table, rows):
                self.saved.append((table, rows))
                if self.fail:
                    raise RuntimeError("database down")
        class Client:
            def __init__(self):
                self.store = Store()
            def get(self, *args, **kwargs):
                return {"markets": [{"ticker": "KXBTC15M-T", "open_time": 1000,
                                     "close_time": 1900, "floor_strike": 10,
                                     "result": "yes"}], "cursor": ""}
        with tempfile.TemporaryDirectory() as tmp:
            db, client = connect(Path(tmp)/"history.sqlite"), Client()
            with self.assertRaises(RuntimeError):
                market_history(db, client, "unused")
            self.assertIsNone(state(db, "markets:/markets"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM markets").fetchone()[0], 0)
            client.store.fail = False
            market_history(db, client, "unused")
            self.assertEqual(state(db, "markets:/markets"), "DONE")
            self.assertEqual(client.store.saved[-1][1][0]["ticker"], "KXBTC15M-T")
            db.close()

    def test_partial_worker_never_downloads_or_overwrites_history(self):
        class Store:
            def __init__(self, source):
                self.source = source
                self.results = []
            def captured_markets(self):
                return captures()
            def snapshot(self, target):
                self.source.backup(target)
                return {name: target.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                        for name in ("markets", "candles", "quotes")}
            def save_results(self, run_id, rows, result, files):
                self.results.append((run_id, result, [Path(p).read_bytes() for _, _, p in files]))
            def save_history(self, db):
                raise AssertionError("analyzer must never rewrite collector history")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/"source"
            synthetic_history(source, days=8)
            db = connect(source/"history.sqlite")
            store = Store(db)
            scratch = Path(tmp)/"scratch"
            scratch.mkdir()
            args = argparse.Namespace(data=scratch, min_holdout=10, train_days=3, test_days=1,
                                      trials=1, min_trades=10, charts=False)
            with patch("research.backfill.urlopen", side_effect=AssertionError("no HTTP allowed")):
                self.assertTrue(run_partial(store, args))
            # One captured-snapshot result plus one walk-forward result per decision offset.
            self.assertEqual(len(store.results), 1+len(DECISION_OFFSETS))
            self.assertEqual([r[1]["feature_summary"]["offset_seconds"] for r in store.results[1:]],
                             list(DECISION_OFFSETS))
            self.assertEqual(store.results[0][1]["source"], "public live open snapshots, read-only")
            self.assertIn(b"Exploratory only", store.results[0][2][0])
            self.assertEqual(list(scratch.iterdir()), [])
            db.close()

    def test_preflight_features_are_reused_for_opening_analysis(self):
        from research.run import run_once
        class Store:
            def save_results(self, *args):
                pass
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            synthetic_history(path, days=5)
            from research.features import build_rows
            db = connect(path/"history.sqlite")
            rows = build_rows(db)
            db.close()
            options = argparse.Namespace(data=path, demo=False, offline=True, offset=[0],
                                         train_days=3, test_days=1, trials=0, min_trades=10,
                                         seed=15, contracts=1, charts=False)
            with patch("research.features.build_rows", side_effect=AssertionError("duplicate build")):
                self.assertEqual(len(run_once(options, Store(), feature_rows={0: rows})), 1)


if __name__ == "__main__":
    unittest.main()
