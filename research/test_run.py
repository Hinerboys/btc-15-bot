import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from research.run import run_once, synthetic_history


class PipelineTests(unittest.TestCase):
    def test_offline_pipeline_is_repeatable_and_generates_readable_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(data=Path(tmp), demo=True, offline=True, offset=[0, 70],
                                      train_days=7, test_days=7, trials=4, min_trades=10,
                                      seed=15, contracts=1, charts=True)
            with patch("research.backfill.urlopen", side_effect=AssertionError("offline only")):
                ids = run_once(args)
                repeated = run_once(args)
            self.assertEqual(ids, repeated)
            for offset in (0, 70):
                path = Path(tmp)/"reports"/f"offset_{offset}"
                report = (path/"REPORT.md").read_text()
                self.assertIn("SYNTHETIC TEST ONLY", report)
                result = json.loads((path/"evaluation.json").read_text())
                self.assertTrue(result["synthetic"])
                self.assertEqual(result["data_span"]["markets"], 14*96)
                for chart in (path/"charts").glob("*.svg"):
                    ElementTree.parse(chart)
                    self.assertIn("SYNTHETIC TEST DATA", chart.read_text())
                if offset == 0:
                    self.assertEqual(result["strategies"]["always_yes"]["quoted_trades"], 0)
                else:
                    self.assertGreater(result["strategies"]["always_yes"]["quoted_trades"], 0)

    def test_synthetic_fixture_never_replaces_real_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/"history.sqlite").write_bytes(b"real")
            with self.assertRaises(ValueError):
                synthetic_history(tmp)
            self.assertEqual((Path(tmp)/"history.sqlite").read_bytes(), b"real")

    def test_charts_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(data=Path(tmp), demo=True, offline=True, offset=[0],
                                      train_days=7, test_days=7, trials=0, min_trades=10,
                                      seed=15, contracts=1, charts=False)
            run_once(args)
            self.assertFalse((Path(tmp)/"reports"/"offset_0"/"charts").exists())


if __name__ == "__main__":
    unittest.main()
