import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from research.backfill import PublicClient, connect, market_history, coinbase_history, state


class BackfillTests(unittest.TestCase):
    def test_pagination_resume_keeps_committed_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "history.sqlite")
            market = {"ticker": "KXBTC15M-TEST", "open_time": "2025-01-01T00:00:00Z",
                      "close_time": "2025-01-01T00:15:00Z", "result": "yes",
                      "floor_strike": 100, "expiration_value": 101}
            class Client:
                def get(self, base, path, params, refresh=False):
                    if params.get("cursor") == "second":
                        raise RuntimeError("network interrupted")
                    return {"markets": [market], "cursor": "second"}
            with self.assertRaises(RuntimeError):
                market_history(db, Client(), "unused")
            self.assertEqual(state(db, "markets:/markets"), "second")
            class Resume:
                def get(self, base, path, params, refresh=False):
                    assert params["cursor"] == "second"
                    return {"markets": [], "cursor": ""}
            market_history(db, Resume(), "unused")
            self.assertEqual(state(db, "markets:/markets"), "DONE")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM markets").fetchone()[0], 1)
            db.close()

    def test_completed_coinbase_chunks_are_not_repeated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "history.sqlite")
            db.execute("INSERT INTO markets VALUES ('KXBTC15M-T',86400,87300,100,101,'yes',"
                       "NULL,'/markets','{}')")
            class Client:
                calls = 0
                def get(self, base, path, params):
                    self.calls += 1
                    return [[0, 99, 101, 100, 100, 1]]
            client = Client()
            coinbase_history(db, client)
            calls = client.calls
            coinbase_history(db, client)
            self.assertEqual(client.calls, calls)
            db.close()

    def test_public_cache_and_failed_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = PublicClient(tmp, delay=0, retries=1)
            from io import BytesIO
            with patch("research.backfill.urlopen", return_value=BytesIO(b'{"markets":[]}')):
                self.assertEqual(client.get("https://example.org", "/markets"), {"markets": []})
            with patch("research.backfill.urlopen", side_effect=AssertionError("must use cache")):
                self.assertEqual(client.get("https://example.org", "/markets"), {"markets": []})
            with patch("research.backfill.urlopen", side_effect=URLError("offline")):
                with self.assertRaises(RuntimeError):
                    client.get("https://example.org", "/other")
            self.assertEqual(len(list(Path(tmp).glob("*.json"))), 1)
            cached = json.loads(next(Path(tmp).glob("*.json")).read_text())
            self.assertIn("fetched_at", cached)

    def test_non_retryable_http_error_is_not_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("research.backfill.urlopen",
                       side_effect=HTTPError("url", 401, "unauthorized", {}, None)):
                with self.assertRaises(HTTPError):
                    PublicClient(tmp, delay=0).get("https://example.org", "/x")


if __name__ == "__main__":
    unittest.main()
