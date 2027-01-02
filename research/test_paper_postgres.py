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

from research.paper import EXPERIMENT, collect, initialize, report


def candles(opened_ts):
    """Prior-hour candles plus the one finishing at +180s (spot 50040), as the worker fetches them."""
    return [(start, 50000 * (1.0005 if (start // 60) % 2 else 1))
            for start in range(opened_ts - 3660, opened_ts - 59, 60)] + [(opened_ts + 120, 50040.0)]


def quote(ticker, opened_ts):
    return {"yes_bid": .6, "yes_ask": .66, "end_ts": opened_ts + 180}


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
                             yes_bid_size numeric, yes_ask_size numeric,
                             seconds_from_open numeric, strike_known boolean NOT NULL DEFAULT false)""")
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
                        for k in (2, 3):  # previous 3 results: yes, yes, yes
                            cur.execute("INSERT INTO public.markets VALUES (%s,%s,%s,'yes')",
                                        (f"KXBTC15M-OLD{k}", opened - timedelta(minutes=15 * k),
                                         opened - timedelta(minutes=15 * (k - 1))))
                        cur.execute("""INSERT INTO public.snapshots VALUES
                            (%s,'open',%s,50060,%s,50000,NULL,NULL,NULL,NULL),
                            (%s,'open',%s,NULL,NULL,50000,.48,.52,3,4)""",
                                    ("KXBTC15M-TEST", opened + timedelta(seconds=59),
                                     opened + timedelta(seconds=59), "KXBTC15M-TEST",
                                     opened + timedelta(seconds=70)))
                        # The live bot's ~1/s open snapshots: gap +60 at 60c (bid .58) throughout.
                        for second in range(0, 120):
                            cur.execute("""INSERT INTO public.snapshots(ticker,kind,captured_at,spot,
                                               strike,yes_bid,yes_ask,yes_bid_size,yes_ask_size,
                                               seconds_from_open,strike_known)
                                           VALUES (%s,'open',%s,50060,50000,.58,.60,5,5,%s,true)""",
                                        ("KXBTC15M-TEST", opened + timedelta(seconds=second + .5),
                                         second + .5))
                    # During the open blackout nothing is fetched or recorded yet.
                    blackout = int(time.time()) // 900 * 900 + 60
                    self.assertEqual(collect(conn, candles, blackout, quote), 0)
                    self.assertEqual(collect(conn, candles, quiet_now(), quote), 1)
                    self.assertEqual(collect(conn, candles, quiet_now(), quote), 0)
                    initial = report(conn)
                    self.assertEqual(initial["strategies"]["gap_50"]["settled"], 0)
                    self.assertEqual(initial["strategies"]["gap_50"]["signals"], 1)
                    self.assertEqual(initial["observed_markets"], 1)
                    self.assertEqual(initial["experiment"], EXPERIMENT)
                    self.assertIn("normal_vol_gap50_cap70", initial["strategies"])
                    self.assertEqual(initial["strategies"]["scan_lockout_gap50_cap65"]["simulated_entries"], 1)
                    # Three YES results: the skip filter blocks the YES entry; the fade buys NO at 1 - .58.
                    self.assertEqual(initial["strategies"]["early5_lockout_gap35_cap65_skipf"]["skip_reasons"],
                                     {"skip_filter": 1})
                    with conn, conn.cursor() as cur:
                        cur.execute("""SELECT payload->'strategies'->'fade_streak3'->>'direction',
                                              payload->'strategies'->'fade_streak3'->>'simulated_entry'
                                       FROM research.paper_observations WHERE ticker='KXBTC15M-TEST'""")
                        self.assertEqual(cur.fetchone(), ("no", "0.42"))
                    with conn, conn.cursor() as cur:
                        cur.execute("""SELECT payload->'strategies'->'scan_lockout_gap50_cap65'->'trigger'->>'second'
                                       FROM research.paper_observations WHERE ticker='KXBTC15M-TEST'""")
                        self.assertEqual(cur.fetchone()[0], "30")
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
                    self.assertEqual(collect(conn, fail, quiet_now(), quote), 0)  # retried later
                    late = int(later.timestamp()) + 3600
                    self.assertEqual(collect(conn, fail, late, quote), 1)  # recorded as missing
                    # The minute-3 arm uses the candles ending at +180s, fetched after the blackout.
                    with conn, conn.cursor() as cur:
                        cur.execute("DELETE FROM research.paper_observations WHERE ticker='KXBTC15M-GAP'")
                    calls = []
                    def counted(opened_ts):
                        calls.append(opened_ts)
                        return candles(opened_ts)
                    self.assertEqual(collect(conn, counted, blackout, quote), 0)
                    self.assertEqual(calls, [])  # no request inside the open blackout
                    quiet_after = (int(later.timestamp()) + 3600) // 900 * 900 + 900 + 400  # past the deadline: GAP has no prior results
                    self.assertEqual(collect(conn, counted, quiet_after, quote), 1)
                    self.assertTrue(calls)
                    with conn, conn.cursor() as cur:
                        cur.execute("""SELECT payload->'minute3'->>'gap', payload->'minute3'->>'yes_ask'
                                       FROM research.paper_observations WHERE ticker='KXBTC15M-GAP'""")
                        self.assertEqual(cur.fetchone(), ("40.0", "0.66"))
                    with conn, conn.cursor() as cur:
                        cur.execute("DELETE FROM research.paper_observations WHERE ticker='KXBTC15M-GAP'")
                    self.assertEqual(collect(conn, fail, late, quote), 1)
                    stats = report(conn)["strategies"]["gap_50"]
                    vol_stats = report(conn)["strategies"]["normal_vol_gap50_cap70"]
                    self.assertEqual(vol_stats["skip_reasons"].get("missing_signal"), 1)
                    self.assertEqual(stats["skip_reasons"]["missing_signal"], 1)
                    self.assertEqual(stats["settled"], 1)
                finally:
                    conn.close()
            finally:
                server.cleanup()

    def test_minutes_sync_seeds_repairs_highs_lows_and_tops_up(self):
        from research.late import LATE_SINCE, MINUTES_SEED_DAYS, extreme_source, initialize_late, sync_minutes
        with tempfile.TemporaryDirectory(prefix="paper-pg-") as directory:
            server = pgserver.get_server(directory, cleanup_mode="stop")
            try:
                conn = psycopg2.connect(server.get_uri())
                try:
                    initialize(conn)
                    with conn, conn.cursor() as cur:
                        cur.execute("CREATE TABLE research.candle_history (ts bigint PRIMARY KEY, payload jsonb)")
                        seed = int(LATE_SINCE.timestamp()) - MINUTES_SEED_DAYS * 86400
                        for k in range(3):
                            cur.execute("INSERT INTO research.candle_history VALUES (%s, %s::jsonb)",
                                        (seed + 60 * k, '{"close": 100, "high": 101, "low": 99}'))
                        # A table from the previous release: no high/low columns, one close-only Coinbase row.
                        cur.execute("""CREATE TABLE research.paper_btc_minutes (ts bigint PRIMARY KEY,
                                       close double precision NOT NULL, source text NOT NULL)""")
                        cur.execute("INSERT INTO research.paper_btc_minutes VALUES (%s, 100, 'coinbase')",
                                    (seed + 600,))
                        for k in range(3):  # seeded (close only) by the previous release
                            cur.execute("INSERT INTO research.paper_btc_minutes VALUES (%s, 100, 'candle_history')",
                                        (seed + 60 * k,))
                    initialize_late(conn)
                    calls = []

                    def fetch(start, end):
                        calls.append((start, end))
                        return [(ts, 100.0, 102.0, 98.0) for ts in range(start, end + 1, 60) if ts != seed + 660]
                    now = seed + 1200 + 400 - (seed + 1200) % 900  # quiet, past the candles
                    sync_minutes(conn, fetch, now=now, max_requests=5)
                    with conn, conn.cursor() as cur:
                        cur.execute("SELECT count(*) FROM research.paper_btc_minutes")
                        self.assertGreater(cur.fetchone()[0], 4)
                        cur.execute("SELECT count(*) FROM research.paper_btc_minutes WHERE high IS NULL")
                        self.assertEqual(cur.fetchone()[0], 0)
                        cur.execute("SELECT high, low, source FROM research.paper_btc_minutes WHERE ts=%s", (seed,))
                        self.assertEqual(cur.fetchone(), (101.0, 99.0, "candle_history"))
                        cur.execute("SELECT high, low FROM research.paper_btc_minutes WHERE ts=%s", (seed + 600,))
                        self.assertEqual(cur.fetchone(), (102.0, 98.0))  # repaired by re-fetch
                        cur.execute("SELECT high, close FROM research.paper_btc_minutes WHERE ts=%s", (seed + 660,))
                        self.assertIsNone(cur.fetchone())  # not returned by Coinbase: not invented
                        cur.execute("SELECT max(ts) FROM research.paper_btc_minutes")
                        self.assertEqual(cur.fetchone()[0], now // 60 * 60 - 120)
                        self.assertEqual(extreme_source(cur)(seed + 120)["missing"], "insufficient_history")
                    self.assertEqual(calls[0][0], seed + 600)  # repair first, then top-up
                finally:
                    conn.close()
            finally:
                server.cleanup()
