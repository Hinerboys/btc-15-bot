"""Integration test against a private, disposable PostgreSQL server."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

try:
    import pgserver
    import psycopg2
except ImportError:
    pgserver = None

import time

from research.paper import EXPERIMENT, capture_minute3, collect, initialize, report


def candles(opened_ts):
    return [(start, 50000 * (1.0005 if (start // 60) % 2 else 1))
            for start in range(opened_ts - 3660, opened_ts - 59, 60)]


def quiet_now():
    # Mid-way between quarter-hour opens, outside the Coinbase/Kalshi blackout.
    return int(time.time()) // 900 * 900 + 400


@unittest.skipIf(pgserver is None, "requires pgserver and psycopg2")
class PaperPostgresTests(unittest.TestCase):
    def test_prospective_idempotent_collection_and_settlement(self):
        with tempfile.TemporaryDirectory(prefix="paper-pg-") as directory:
            server = pgserver.get_server(directory, cleanup_mode="stop")
            try:
                conn = psycopg2.connect(server.get_uri())
                try:
                    with conn, conn.cursor() as cur:
                        cur.execute("""CREATE TABLE public.markets
                            (ticker text PRIMARY KEY, open_time timestamptz,
                             close_time timestamptz, result text)""")
                        cur.execute("""CREATE TABLE public.snapshots
                            (ticker text, kind text, captured_at timestamptz, spot numeric,
                             spot_time timestamptz, strike numeric, yes_bid numeric, yes_ask numeric,
                             yes_bid_size numeric, yes_ask_size numeric)""")
                    start = initialize(conn)
                    self.assertEqual(initialize(conn), start)
                    opened = datetime.now(timezone.utc) - timedelta(minutes=10)
                    with conn, conn.cursor() as cur:
                        cur.execute("INSERT INTO research.paper_experiments(id) VALUES ('delayed_gap_v1')")
                        cur.execute("UPDATE research.paper_experiments SET started_at=%s",
                                    (opened - timedelta(minutes=1),))
                        cur.execute("INSERT INTO public.markets VALUES (%s,%s,%s,NULL)",
                                    ("KXBTC15M-TEST", opened, opened + timedelta(minutes=15)))
                        cur.execute("INSERT INTO public.markets VALUES (%s,%s,%s,'yes')",
                                    ("KXBTC15M-OLD", opened - timedelta(minutes=15), opened))
                        cur.execute("""INSERT INTO public.snapshots VALUES
                            (%s,'open',%s,50060,%s,50000,NULL,NULL,NULL,NULL),
                            (%s,'open',%s,NULL,NULL,50000,.48,.52,3,4)""",
                                    ("KXBTC15M-TEST", opened + timedelta(seconds=59),
                                     opened + timedelta(seconds=59), "KXBTC15M-TEST",
                                     opened + timedelta(seconds=70)))
                    # During the open blackout nothing is fetched or recorded yet.
                    blackout = int(time.time()) // 900 * 900 + 60
                    self.assertEqual(collect(conn, candles, blackout), 0)
                    self.assertEqual(collect(conn, candles, quiet_now()), 1)
                    self.assertEqual(collect(conn, candles, quiet_now()), 0)
                    initial = report(conn)
                    self.assertEqual(initial["strategies"]["gap_50"]["settled"], 0)
                    self.assertEqual(initial["strategies"]["gap_50"]["signals"], 1)
                    self.assertEqual(initial["observed_markets"], 1)
                    self.assertEqual(initial["experiment"], EXPERIMENT)
                    self.assertIn("normal_vol_gap50_cap70", initial["strategies"])
                    with conn, conn.cursor() as cur:
                        cur.execute("SELECT payload->'volatility'->>'bucket' FROM research.paper_observations")
                        self.assertEqual(cur.fetchone()[0], "normal")
                    with conn, conn.cursor() as cur:
                        cur.execute("SELECT COUNT(*) FROM research.paper_experiments")
                        self.assertEqual(cur.fetchone()[0], 2)
                    with conn, conn.cursor() as cur:
                        cur.execute("UPDATE public.markets SET result='yes' WHERE ticker='KXBTC15M-TEST'")
                    result = report(conn)
                    self.assertEqual(result["observed_markets"], 1)
                    self.assertEqual(result["strategies"]["gap_50"]["wins"], 1)
                    self.assertAlmostEqual(result["strategies"]["gap_50"]["total_net"], .46)
                    with conn, conn.cursor() as cur:
                        later = opened + timedelta(minutes=1)
                        cur.execute("INSERT INTO public.markets VALUES (%s,%s,%s,'no')",
                                    ("KXBTC15M-GAP", later, later + timedelta(minutes=15)))
                        # The spot was published after its snapshot: it must not be used.
                        cur.execute("""INSERT INTO public.snapshots VALUES
                            (%s,'open',%s,49900,%s,50000,NULL,NULL,NULL,NULL),
                            (%s,'open',%s,NULL,NULL,50000,.48,.52,3,4)""",
                                    ("KXBTC15M-GAP", later + timedelta(seconds=59),
                                     later + timedelta(seconds=60), "KXBTC15M-GAP",
                                     later + timedelta(seconds=70)))
                    def fail(opened_ts):
                        raise OSError("offline")
                    self.assertEqual(collect(conn, fail, quiet_now()), 0)  # retried later
                    late = int(later.timestamp()) + 3600
                    self.assertEqual(collect(conn, fail, late), 1)  # recorded as missing
                    # The worker's own +180s capture feeds the minute-3 arm.
                    later_ts = int(later.timestamp())
                    ticks = iter([later_ts + 180.2, later_ts + 180.4, later_ts + 180.5, later_ts + 180.9])
                    spot_time = (later + timedelta(seconds=180)).isoformat()
                    stored = capture_minute3(conn, later_ts, clock=lambda: next(ticks),
                                             fetch_spot=lambda: (50040.0, spot_time),
                                             fetch_book=lambda ticker: {"yes_bid": .6, "yes_ask": .66,
                                                                        "yes_bid_size": 2, "yes_ask_size": 3})
                    self.assertTrue(stored)
                    with conn, conn.cursor() as cur:
                        cur.execute("SELECT payload->>'book_at_s' FROM research.paper_captures WHERE ticker='KXBTC15M-GAP'")
                        self.assertEqual(float(cur.fetchone()[0]), 180.7)
                    with conn, conn.cursor() as cur:
                        cur.execute("DELETE FROM research.paper_observations WHERE ticker='KXBTC15M-GAP'")
                    self.assertEqual(collect(conn, candles, late), 1)
                    with conn, conn.cursor() as cur:
                        cur.execute("""SELECT payload->'minute3'->>'gap'
                                       FROM research.paper_observations WHERE ticker='KXBTC15M-GAP'""")
                        self.assertEqual(cur.fetchone()[0], "40.0")
                    with conn, conn.cursor() as cur:
                        cur.execute("DELETE FROM research.paper_observations WHERE ticker='KXBTC15M-GAP'")
                    self.assertEqual(collect(conn, fail, late), 1)
                    stats = report(conn)["strategies"]["gap_50"]
                    vol_stats = report(conn)["strategies"]["normal_vol_gap50_cap70"]
                    self.assertEqual(vol_stats["skip_reasons"].get("missing_signal"), 1)
                    self.assertEqual(stats["skip_reasons"]["missing_signal"], 1)
                    self.assertEqual(stats["settled"], 1)
                finally:
                    conn.close()
            finally:
                server.cleanup()
