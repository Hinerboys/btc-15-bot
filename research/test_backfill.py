import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from research.backfill import (
    PublicClient, connect, market_history, coinbase_history, quote_prices, quotes_history, repair_quotes,
    set_state, state, timestamp,
)
from research.features import build_rows
from research.postgres import repaired_quote
from research.test_features import fixture

# Shape observed in research.opening_quotes: decimal-dollar strings in close, no close_dollars.
REAL_RAW = {"end_period_ts": 0, "yes_bid": {"close": "0.3900"}, "yes_ask": {"close": "0.4000"}}


class BackfillTests(unittest.TestCase):
    def test_quote_candlestick_dollar_and_legacy_cent_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "history.sqlite")
            opened = 1_800_000_000
            db.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
                       ("KXBTC15M-TEST", opened, opened+900, 100, 101, "yes", opened+960,
                        "/markets", "{}"))

            class Client:
                def get(self, base, path, params):
                    return {"candlesticks": [
                        {"end_period_ts": opened+60,
                         "yes_bid": {"close_dollars": "0.4800", "close": 48},
                         "yes_ask": {"close_dollars": "0.5200", "close": 52}},
                        {"end_period_ts": opened+120,
                         "yes_bid": {"close": 49}, "yes_ask": {"close": 51}},
                    ]}

            quotes_history(db, Client(), "unused")
            rows = db.execute("SELECT end_ts,yes_bid,yes_ask,raw FROM quotes ORDER BY end_ts").fetchall()
            self.assertEqual([(r["yes_bid"], r["yes_ask"]) for r in rows],
                             [(0.48, 0.52), (0.49, 0.51)])
            self.assertEqual(json.loads(rows[0]["raw"])["yes_ask"]["close_dollars"], "0.5200")
            self.assertEqual(state(db, "quote300:KXBTC15M-TEST"), "DONE")
            db.close()

    def test_decimal_dollar_close_strings_are_not_divided_again(self):
        self.assertEqual(quote_prices(REAL_RAW), (0.39, 0.40))
        self.assertEqual(quote_prices(json.dumps(REAL_RAW)), (0.39, 0.40))
        self.assertEqual(quote_prices({"yes_bid": {"close": 39}, "yes_ask": {"close": "40"}}),
                         (0.39, 0.40))
        bad = {"ticker": "T", "end_ts": 60, "yes_bid": .0039, "yes_ask": .004,
               "raw": json.dumps(REAL_RAW)}
        self.assertEqual((repaired_quote(bad)["yes_bid"], repaired_quote(bad)["yes_ask"]), (.39, .40))

    def test_wrong_stored_prices_are_repaired_and_used_by_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "history.sqlite")
            opening = fixture(db)
            db.execute("INSERT INTO quotes VALUES ('KXBTC15M-A',?,.0039,.004,?)",
                       (opening+60, json.dumps(REAL_RAW)))
            row = next(r for r in build_rows(db, offset=70) if r["ticker"] == "KXBTC15M-A")
            self.assertEqual((row["yes_ask"], row["no_ask"]), (.40, .61))
            self.assertEqual(repair_quotes(db), 1)
            self.assertEqual(repair_quotes(db), 0)
            self.assertEqual(tuple(db.execute("SELECT yes_bid,yes_ask FROM quotes").fetchone()),
                             (.39, .40))
            db.close()

    def test_old_180s_quotes_are_refetched_once_with_300s_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect(Path(tmp) / "history.sqlite")
            opened = 1_800_000_000
            for ticker, old in (("KXBTC15M-OLD", "DONE"), ("KXBTC15M-GONE", "UNAVAILABLE")):
                db.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
                           (ticker, opened, opened+900, 100, 101, "yes", opened+960,
                            "/markets", "{}"))
                set_state(db, "quote:" + ticker, old)
            calls = []

            class Client:
                def get(self, base, path, params):
                    calls.append((path, params))
                    return {"candlesticks": [{"end_period_ts": opened+240,
                                              "yes_bid": {"close_dollars": "0.40"},
                                              "yes_ask": {"close_dollars": "0.42"}}]}

            quotes_history(db, Client(), "unused")
            quotes_history(db, Client(), "unused")
            self.assertEqual(len(calls), 1)
            self.assertIn("KXBTC15M-OLD", calls[0][0])
            self.assertEqual(calls[0][1]["end_ts"], opened+300)
            self.assertEqual(db.execute("SELECT end_ts FROM quotes").fetchone()[0], opened+240)
            db.close()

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
                    left, right = timestamp(params["start"]), timestamp(params["end"])
                    return [[ts, 99, 101, 100, 100, 1] for ts in range(left, right, 60)]
            client = Client()
            coinbase_history(db, client)
            calls = client.calls
            coinbase_history(db, client)
            self.assertEqual(client.calls, calls)
            db.close()

    def test_public_cache_and_failed_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = PublicClient(tmp, delay=.5, retries=1, before=0, after=0)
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
                    PublicClient(tmp, delay=.5, before=0, after=0).get("https://example.org", "/x")

    def test_blackout_and_throttle_share_a_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = PublicClient(tmp, delay=2)
            for phase, expected_wait in ((0, 210), (209, 1), (870, 240), (899, 211)):
                with self.subTest(phase=phase):
                    clock = [float(phase)]
                    sleeps = []
                    def sleep(seconds):
                        sleeps.append(seconds)
                        clock[0] += seconds
                    client.last_request = phase - 10
                    with patch("research.backfill.time.time", side_effect=lambda: clock[0]), \
                         patch("research.backfill.time.monotonic", side_effect=lambda: clock[0]), \
                         patch("research.backfill.time.sleep", side_effect=sleep):
                        client.wait_for_safe_request()
                    self.assertAlmostEqual(sum(sleeps), expected_wait)
                    self.assertEqual(clock[0] % 900, 210)
            clock = [400.0]
            client.last_request = 399
            with patch("research.backfill.time.time", side_effect=lambda: clock[0]), \
                 patch("research.backfill.time.monotonic", side_effect=lambda: clock[0]), \
                 patch("research.backfill.time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0]+s)):
                client.wait_for_safe_request()
            self.assertEqual(clock[0], 401)

    def test_retry_after_and_rate_limit_are_honored(self):
        from io import BytesIO
        with tempfile.TemporaryDirectory() as tmp:
            client = PublicClient(tmp, delay=.5, before=0, after=0)
            with patch("research.backfill.urlopen", side_effect=[
                HTTPError("url", 429, "limited", {"Retry-After": "7"}, None), BytesIO(b"{}")
            ]), patch("research.backfill.time.sleep") as sleep:
                client.get("https://example.org", "/retry")
            self.assertIn(unittest.mock.call(7.0), sleep.call_args_list)


if __name__ == "__main__":
    unittest.main()
