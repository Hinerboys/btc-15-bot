"""Integration test against a private, disposable PostgreSQL server."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

try:
    import pgserver
    import psycopg2
except ImportError:
    pgserver = None

from research.paper import collect, initialize, report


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
                        cur.execute("""CREATE TABLE public.predictions
                            (ticker text, decision text, score_total numeric, model_version text,
                             decided_at timestamptz, seconds_since_open numeric)""")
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
                        cur.execute("""INSERT INTO public.predictions VALUES
                            (%s,'DOWN',8,'too-early',%s,50),
                            (%s,'UP',8,'mastermind-test',%s,60)""",
                                    ("KXBTC15M-TEST", opened + timedelta(seconds=50),
                                     "KXBTC15M-TEST", opened + timedelta(seconds=60)))
                    self.assertEqual(collect(conn), 1)
                    self.assertEqual(collect(conn), 0)
                    initial = report(conn)
                    self.assertEqual(initial["strategies"]["gap_50"]["settled"], 0)
                    self.assertEqual(initial["strategies"]["gap_50_mastermind"]["signals"], 1)
                    self.assertEqual(initial["strategies"]["gap_50_mastermind"]["wins"], 0)
                    self.assertEqual(initial["observed_markets"], 1)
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
                    self.assertEqual(collect(conn), 1)
                    stats = report(conn)["strategies"]["gap_50"]
                    self.assertEqual(stats["skip_reasons"]["missing_signal"], 1)
                    self.assertEqual(stats["settled"], 1)
                finally:
                    conn.close()
            finally:
                server.cleanup()
