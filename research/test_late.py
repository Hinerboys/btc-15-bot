import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from research.late import (LATE_SINCE, TREND_MINUTES, TREND_VOL_MINUTES, collect_late, coverage, initialize_late,
                           extreme48, late_lines, late_observation, report_late, trend24)

OPEN = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
CLOSE = OPEN + timedelta(minutes=15)


def snaps(points, strike=50000, start=0, end=896, step=5, known=True):
    """points: {second: (spot, yes_bid, yes_ask)} held until the next point; one row every `step` s."""
    keys, rows = sorted(points), []
    for second in range(start, end, step):
        key = max((k for k in keys if k <= second), default=None)
        if key is not None:
            spot, bid, ask = points[key]
            rows.append((second + .4, bid, ask, spot, strike, known))
    return rows


def arms(points, **kwargs):
    return late_observation("KXBTC15M-LATE", OPEN, CLOSE, snaps(points, **kwargs))["strategies"]


class LateArmTests(unittest.TestCase):
    def test_leader_early_window_300_to_240_left(self):
        # 85c only from 700 s (200 s left): inside the 300-120 window, after the 300-240 window.
        got = arms({0: (50030, .70, .72), 700: (50030, .83, .85)})
        self.assertEqual(got["late_leader_80_90"]["entry"]["seconds_left"], 200 - .4)
        self.assertEqual(got["late_leader_80_90_early"]["skip_reason"], "no_trigger")
        got = arms({0: (50030, .70, .72), 620: (50030, .83, .85)})
        early = got["late_leader_80_90_early"]
        self.assertEqual((early["direction"], early["simulated_entry"]), ("yes", .85))
        self.assertEqual(early["entry"]["seconds_left"], 280 - .4)
        # Flat spot: calm, so the calm variant buys at the same snapshot.
        self.assertEqual(got["late_leader_80_90_early_calm"]["entry"], early["entry"])

    def test_leader_70_80_early_and_last90_windows(self):
        # 75c from 620 s (280 s left): early arms buy; last-90 arm waits for its 90-45 s window.
        got = arms({0: (50030, .60, .62), 620: (50030, .73, .75)})
        early = got["late_leader_70_80_early"]
        self.assertEqual((early["direction"], early["simulated_entry"], early["entry"]["seconds_left"]),
                         ("yes", .75, 280 - .4))
        self.assertEqual(got["late_leader_70_80_early_calm"]["entry"], early["entry"])
        last = got["late_leader_70_80_last90"]
        self.assertEqual((last["simulated_entry"], last["entry"]["seconds_left"]), (.75, 90 - .4))
        # 75c only from 820 s (80 s left): early arms never trigger; last-90 buys at 80 s left.
        got = arms({0: (50030, .60, .62), 820: (50030, .73, .75)})
        self.assertEqual(got["late_leader_70_80_early"]["skip_reason"], "no_trigger")
        self.assertEqual(got["late_leader_70_80_last90"]["entry"]["seconds_left"], 80 - .4)
        # 75c only from 860 s (40 s left): after the last-90 window.
        got = arms({0: (50030, .60, .62), 860: (50030, .73, .75)})
        self.assertEqual(got["late_leader_70_80_last90"]["skip_reason"], "no_trigger")

    def test_leader_first_snapshot_in_window(self):
        # Leader YES at 85c from the start; the window opens at 600 s (300 s left).
        got = arms({0: (50030, .83, .85)})
        leader = got["late_leader_80_90"]
        self.assertEqual((leader["direction"], leader["simulated_entry"]), ("yes", .85))
        self.assertEqual((leader["entry"]["second"], leader["entry"]["seconds_left"]), (600.4, 299.6))
        self.assertEqual(got["late_leader_80_90_calm"]["entry"]["range_3m"], 0)
        self.assertEqual(got["late_leader_70_80_calm"]["skip_reason"], "no_trigger")
        # NO leader: ask = 1 - YES bid; 78c only from 700 s, calm.
        got = arms({0: (49970, .35, .37), 700: (49970, .22, .24)})
        self.assertEqual((got["late_leader_70_80_calm"]["direction"], got["late_leader_70_80_calm"]["simulated_entry"],
                          got["late_leader_70_80_calm"]["entry"]["second"]), ("no", .78, 700.4))
        # A price only after 780 s (120 s left) is outside the window.
        self.assertEqual(arms({0: (50030, .60, .62), 785: (50030, .83, .85)})["late_leader_80_90"]["skip_reason"],
                         "no_trigger")

    def test_calm_range_uses_prior_180s(self):
        # A $60 swing at 500 s: still inside the 3-min range at 600 s, out of it from 685 s.
        points = {0: (50030, .83, .85), 500: (50090, .83, .85), 505: (50030, .83, .85)}
        got = arms(points)
        self.assertEqual(got["late_leader_80_90"]["entry"]["second"], 600.4)
        calm = got["late_leader_80_90_calm"]
        self.assertEqual(calm["entry"]["second"], 685.4)
        self.assertEqual(calm["entry"]["range_3m"], 0)
        # Without the rows before the window, the range is unknown: never assumed calm.
        got = arms({0: (50030, .83, .85)}, start=650)
        self.assertEqual(got["late_leader_80_90_calm"]["skip_reason"], "missing_range")
        self.assertEqual(got["late_leader_80_90"]["simulated_entry"], .85)

    def test_antispike_skips_a_snapshot_after_a_15c_jump(self):
        spike = "late_leader_80_90_calm_antispike15"
        # Leader ask jumps 70c -> 85c at 650 s: the 650 s snapshot (+15c over 60 s) is skipped; the arm waits
        # until the 60 s-earlier snapshot is also 85c (710 s) while the baseline buys at 650 s.
        got = arms({0: (50030, .68, .70), 650: (50030, .83, .85)})
        self.assertEqual(got["late_leader_80_90_calm"]["entry"]["second"], 650.4)
        anti = got[spike]
        self.assertEqual((anti["simulated_entry"], anti["entry"]["price_change"]), (.85, 0))
        self.assertGreater(anti["entry"]["second"], 650.4)
        self.assertEqual(anti["entry"]["spikes_skipped"], 12)
        # A 14c rise is allowed at the same snapshot as the baseline.
        got = arms({0: (50030, .70, .71), 650: (50030, .83, .85)})
        self.assertEqual(got[spike]["entry"], {**got["late_leader_80_90_calm"]["entry"], "price_change": .14,
                                               "spike_seconds": 60, "spike_limit": .15, "spikes_skipped": 0})
        # Still spiking when the window closes: no trade, recorded as late_antispike (as live; not unknown).
        got = arms({0: (50030, .68, .70), 770: (50030, .83, .85)})
        self.assertEqual(got["late_leader_80_90_calm"]["entry"]["second"], 770.4)
        self.assertEqual(got[spike]["skip_reason"], "late_antispike")

    def test_antispike_uses_live_10s_tolerance_and_allows_missing_history(self):
        spike = "late_leader_80_90_calm_antispike15"
        base = snaps({0: (50030, .68, .70), 650: (50030, .83, .85)})
        # Rows 585-595 s missing: 60 s before 650.4 s the nearest rows are exactly 10 s away, so it still compares.
        rows = [row for row in base if not 585 <= row[0] <= 596]
        got = late_observation("KXBTC15M-LATE", OPEN, CLOSE, rows)["strategies"]
        self.assertGreater(got[spike]["entry"]["second"], 650.4)
        # Nothing within 10 s of 60 s earlier: allowed, as live (late_antispike_missing).
        rows = [row for row in base if not 575 <= row[0] <= 606]
        got = late_observation("KXBTC15M-LATE", OPEN, CLOSE, rows)["strategies"]
        self.assertEqual((got[spike]["entry"]["second"], got[spike]["entry"]["price_change"]), (650.4, None))

    def test_antispike_skip_market_stops_after_the_first_spike(self):
        keep, stop = "late_leader_80_90_calm_antispike15", "late_leader_80_90_calm_antispike15_skipmarket"
        # Like live KXBTC15M-27JAN011330-30: a 70c -> 87c spike is skipped; keep-watching buys later once settled,
        # skip-market takes no entry for the rest of the market.
        got = arms({0: (50030, .68, .70), 650: (50030, .85, .87), 730: (50030, .78, .80)})
        self.assertEqual(got[keep]["simulated_entry"], .87)  # settled at 87c after 60 s
        self.assertEqual((got[stop]["skip_reason"], got[stop]["simulated_entry"]), ("late_antispike_market", None))
        self.assertEqual(got[stop]["entry"]["second"], 650.4)
        # No spike: identical to keep-watching.
        got = arms({0: (50030, .83, .85)})
        self.assertEqual(got[stop]["entry"]["second"], got[keep]["entry"]["second"])
        self.assertEqual(got[stop]["simulated_entry"], .85)

    def test_early_gate_same_side_skips_only_the_flagged_side(self):
        gated = "late_leader_80_90_calm_earlygate_sameside"
        rows = snaps({0: (50030, .83, .85)})
        fired = {"gate60": {"side": "yes", "fired": ["range_3h_extreme"], "unavailable": []}}
        got = late_observation("KXBTC15M-LATE", OPEN, CLOSE, rows, fired)["strategies"]
        self.assertEqual(got["late_leader_80_90_calm"]["simulated_entry"], .85)
        self.assertEqual((got[gated]["skip_reason"], got[gated]["simulated_entry"]), ("early_filter_same_side", None))
        other = {"gate60": {"side": "no", "fired": ["range_3h_extreme"], "unavailable": []}}
        self.assertEqual(late_observation("KXBTC15M-LATE", OPEN, CLOSE, rows, other)["strategies"][gated]
                         ["simulated_entry"], .85)
        quiet = {"gate60": {"side": "yes", "fired": [], "unavailable": ["move_1h_with_entry"]}}
        self.assertEqual(late_observation("KXBTC15M-LATE", OPEN, CLOSE, rows, quiet)["strategies"][gated]
                         ["simulated_entry"], .85)  # missing filter data = trade, as live
        # No early observation: the entry is unknown, never counted as a trade.
        self.assertEqual(late_observation("KXBTC15M-LATE", OPEN, CLOSE, rows)["strategies"][gated]["skip_reason"],
                         "missing_gate")

    @staticmethod
    def minutes(entry_ts, drift):
        """7 days + 1h of 1-minute closes: +/-0.1% alternating noise, plus `drift` per minute over the last 24h."""
        end = entry_ts - 60
        closes, log_price = {}, math.log(50000)
        for k in range(TREND_VOL_MINUTES + 61):
            ts = end - (TREND_VOL_MINUTES + 60 - k) * 60
            log_price += (.001 if k % 2 else -.001) + (drift if ts > end - TREND_MINUTES * 60 else 0)
            closes[ts] = math.exp(log_price)
        return closes

    def test_trend24_strength_and_history(self):
        entry_ts = int(CLOSE.timestamp()) - 60
        up = trend24(self.minutes(entry_ts, .00004), entry_ts)
        self.assertTrue(up["up"] and up["strong"])  # ~+5.8% vs one 24h move of ~3.8%
        self.assertAlmostEqual(up["vol_1m"], .001, delta=.0002)
        flat = trend24(self.minutes(entry_ts, 0), entry_ts)
        self.assertFalse(flat["strong"])
        short = {ts: c for ts, c in self.minutes(entry_ts, 0).items() if ts > entry_ts - 2 * 86400}
        self.assertIsNone(trend24(short, entry_ts))  # under 3 days of returns
        # A missing minute carries the previous close forward.
        gap = self.minutes(entry_ts, .00004)
        del gap[entry_ts - 60]
        self.assertEqual(trend24(gap, entry_ts)["spot"], gap[entry_ts - 120])

    def test_late80_not_side60(self):
        name = "late_leader_80_90_calm_notside60"
        got = arms({0: (50030, .83, .85)})  # YES side at +60 s and YES bought: skipped
        self.assertEqual(got["late_leader_80_90_calm"]["simulated_entry"], .85)
        self.assertEqual((got[name]["skip_reason"], got[name]["side60"]), ("same_side_as_60s", "yes"))
        got = arms({0: (49990, .40, .42), 300: (50030, .83, .85)})  # NO at +60 s, later YES leader: trade
        self.assertEqual((got[name]["simulated_entry"], got[name]["side60"]), (.85, "no"))
        self.assertEqual(got[name]["entry"], got["late_leader_80_90_calm"]["entry"])
        got = arms({0: (50030, .83, .85)}, start=100)  # no snapshot within 3 s of +60 s: unknown
        self.assertEqual((got[name]["skip_reason"], got[name]["simulated_entry"]), ("missing_side60", None))
        got = arms({0: (50000, .50, .52), 300: (50030, .83, .85)})  # spot = strike at +60 s: unknown
        self.assertEqual(got[name]["skip_reason"], "missing_side60")

    def test_late80_trend4h_guard_judged_at_the_buy(self):
        guard = "late_leader_80_90_calm_trend4h_guard"
        seen = []
        buy_ts = int(OPEN.timestamp()) + 600  # the calm Late 80 buys at 600.4 s (5:00 left)

        def trend(drift):
            def at(ts, minutes):
                seen.append((ts, minutes))
                return trend24(self.minutes(buy_ts, drift), ts, minutes)
            return at

        def run(points, at):
            return late_observation("KXBTC15M-LATE", OPEN, CLOSE, snaps(points), None, at)["strategies"]
        got = run({0: (50030, .83, .85)}, trend(.0001))  # +2.4% in 4h vs one 4h move of ~1.6%
        self.assertEqual(seen, [(buy_ts, 240)])
        self.assertEqual(got["late_leader_80_90_calm"]["simulated_entry"], .85)
        self.assertEqual((got[guard]["skip_reason"], got[guard]["trend4h"]["minutes"]), ("trend4h_with_side", 240))
        self.assertEqual(run({0: (50030, .83, .85)}, trend(-.0001))[guard]["simulated_entry"], .85)  # against
        self.assertEqual(run({0: (50030, .83, .85)}, trend(.00002))[guard]["simulated_entry"], .85)  # not strong
        self.assertEqual(run({0: (50030, .83, .85)}, None)[guard]["skip_reason"], "missing_trend")

    def test_sniper_trend_guard_skips_only_with_a_strong_trend(self):
        guard = "late_sniper_gap20_60s_trend24_guard"
        up = {0: (50010, .70, .72)}  # Sniper buys YES at 72c
        down = {0: (49990, .28, .30)}  # Sniper buys NO at 1 - .28 = 72c
        entry_ts = int(CLOSE.timestamp()) - 60
        seen = []

        def trend(drift):
            def at(ts, minutes):
                seen.append((ts, minutes))
                return trend24(self.minutes(entry_ts, drift), ts, minutes)
            return at

        def run(points, at=None):
            return late_observation("KXBTC15M-LATE", OPEN, CLOSE, snaps(points), None, at)["strategies"]
        got = run(up, trend(.00004))
        self.assertEqual(seen, [(entry_ts, 1440)])  # the candle finishing at 1:00 left
        self.assertEqual(got["late_sniper_gap20_60s"]["simulated_entry"], .72)
        self.assertEqual((got[guard]["skip_reason"], got[guard]["simulated_entry"]), ("trend24_with_side", None))
        self.assertEqual(run(down, trend(.00004))[guard]["simulated_entry"], .72)  # against the trend: trade
        self.assertEqual(run(down, trend(-.00004))[guard]["skip_reason"], "trend24_with_side")
        self.assertEqual(run(up, trend(0))[guard]["simulated_entry"], .72)  # not strong: trade
        # Unknown trend (not synced / too little history): unknown, never a trade.
        got = run(up)
        self.assertEqual((got[guard]["skip_reason"], got[guard]["trend24"]), ("missing_trend", {"missing": "not_synced"}))
        got = run(up, lambda ts, minutes: {"missing": "insufficient_history"})
        self.assertEqual(got[guard]["trend24"]["missing"], "insufficient_history")
        # No Sniper entry: no trend lookup, same skip as the base.
        seen.clear()
        got = run({0: (50050, .90, .92)}, trend(.00004))
        self.assertEqual((seen, got[guard]["skip_reason"]), ([], "gap_too_wide"))

    def test_extreme48_position(self):
        entry_ts = int(CLOSE.timestamp()) - 60
        end = entry_ts - 60
        candles = {end - 60 * k: (50000.0, 50010.0, 49990.0) for k in range(2880)}
        candles[end - 60 * 100] = (50000.0, 50500.0, 49990.0)  # 48h high $500 above
        got = extreme48(candles, entry_ts)
        self.assertAlmostEqual(got["pos"], 10 / 510)  # near the 48h low
        candles[end - 60 * 2880] = (50000.0, 60000.0, 40000.0)  # just outside the window: ignored
        self.assertEqual(extreme48(candles, entry_ts)["high"], 50500.0)
        del candles[end]  # a missing last minute carries the previous close
        self.assertEqual(extreme48(candles, entry_ts)["spot"], 50000.0)
        self.assertIsNone(extreme48({ts: v for ts, v in candles.items() if ts > end - 86400}, entry_ts))

    def test_sniper_extreme48_guard_standalone_and_stacked(self):
        alone, stacked = "late_sniper_gap20_60s_extreme48_guard", "late_sniper_gap20_60s_trend24_extreme48_guard"
        up = {0: (50010, .70, .72)}  # YES
        down = {0: (49990, .28, .30)}  # NO
        entry_ts = int(CLOSE.timestamp()) - 60
        seen = []

        def at_pos(pos):
            def at(ts):
                seen.append(ts)
                return {"pos": pos}
            return at

        def weak(ts, minutes):
            return {"strong": False, "up": True}

        def strong_up(ts, minutes):
            return {"strong": True, "up": True}

        def run(points, trend_at, extreme_at=None):
            return late_observation("KXBTC15M-LATE", OPEN, CLOSE, snaps(points), None, trend_at,
                                    extreme_at)["strategies"]
        got = run(up, weak, at_pos(.85))
        self.assertEqual(seen[0], entry_ts)
        self.assertEqual((got[alone]["skip_reason"], got[stacked]["skip_reason"]),
                         ("toward_48h_extreme", "toward_48h_extreme"))
        got = run(down, weak, at_pos(.85))  # NO near the high: a bounce bet, allowed
        self.assertEqual((got[alone]["simulated_entry"], got[stacked]["simulated_entry"]), (.72, .72))
        self.assertEqual(run(down, weak, at_pos(.15))[alone]["skip_reason"], "toward_48h_extreme")
        got = run(up, strong_up, at_pos(.5))  # only the 24h guard fires
        self.assertEqual((got[alone]["simulated_entry"], got[stacked]["skip_reason"]), (.72, "trend24_with_side"))
        got = run(up, weak, at_pos(.79))
        self.assertEqual((got[alone]["simulated_entry"], got[stacked]["simulated_entry"]), (.72, .72))
        got = run(up, weak)  # 48h range unknown: unknown, never a trade
        self.assertEqual((got[alone]["skip_reason"], got[alone]["extreme48"]), ("missing_trend", {"missing": "not_synced"}))
        self.assertEqual(got[stacked]["skip_reason"], "missing_trend")

    def test_trailer_and_sniper_points(self):
        # 180 s left = 720 s: trailing NO costs 1 - .62 = 38c.
        got = arms({0: (50030, .62, .64)})
        trailer = got["late_trailer_30_45_3min"]
        self.assertEqual((trailer["direction"], trailer["simulated_entry"]), ("no", .38))
        self.assertAlmostEqual(trailer["entry"]["seconds_left"], 179.6)
        self.assertEqual(arms({0: (50030, .50, .52)})["late_trailer_30_45_3min"]["skip_reason"], "out_of_range")
        # Sniper at 60 s left (840 s): $15 gap, leader ask 70c.
        got = arms({0: (50015, .68, .70)})
        self.assertEqual((got["late_sniper_gap20_60s"]["direction"], got["late_sniper_gap20_60s"]["simulated_entry"]),
                         ("yes", .70))
        self.assertEqual(arms({0: (50020, .68, .70)})["late_sniper_gap20_60s"]["skip_reason"], "gap_too_wide")
        self.assertEqual(arms({0: (49985, .30, .52)})["late_sniper_gap20_60s"]["simulated_entry"], .70)
        self.assertEqual(arms({0: (50015, .96, .97)})["late_sniper_gap20_60s"]["skip_reason"], "out_of_range")
        # Empty side of the book and missing snapshots are recorded, never assumed.
        self.assertEqual(arms({0: (50015, .68, None)})["late_sniper_gap20_60s"]["skip_reason"], "missing_quote")
        got = arms({0: (50030, .83, .85)}, end=700)
        self.assertEqual(got["late_sniper_gap20_60s"]["skip_reason"], "missing_snapshot")
        self.assertEqual(got["late_trailer_30_45_3min"]["skip_reason"], "missing_snapshot")
        self.assertEqual(arms({0: (50030, .83, .85)}, end=590)["late_leader_80_90"]["skip_reason"],
                         "missing_snapshots")
        self.assertEqual(arms({0: (50030, .83, .85)}, known=False)["late_leader_80_90"]["skip_reason"],
                         "missing_strike")


try:
    import pgserver
    import psycopg2
except ImportError:
    pgserver = None


@unittest.skipIf(pgserver is None, "requires pgserver and psycopg2")
class LatePostgresTests(unittest.TestCase):
    def test_backfill_settled_markets_with_late_rows(self):
        from research.paper import initialize
        with tempfile.TemporaryDirectory(prefix="late-pg-") as directory:
            server = pgserver.get_server(directory, cleanup_mode="stop")
            try:
                conn = psycopg2.connect(server.get_uri())
                try:
                    with conn, conn.cursor() as cur:
                        cur.execute("""CREATE TABLE public.markets
                            (ticker text PRIMARY KEY, open_time timestamptz, close_time timestamptz, result text)""")
                        cur.execute("""CREATE TABLE public.snapshots
                            (ticker text, kind text, captured_at timestamptz, spot numeric,
                             spot_time timestamptz, strike numeric, yes_bid numeric, yes_ask numeric,
                             yes_bid_size numeric, yes_ask_size numeric, seconds_from_open numeric,
                             strike_known boolean)""")
                        markets = [("KXBTC15M-A", OPEN, "yes"), ("KXBTC15M-B", OPEN + timedelta(minutes=15), "no"),
                                   ("KXBTC15M-PENDING", OPEN + timedelta(minutes=30), None),
                                   ("KXBTC15M-NOLATE", OPEN + timedelta(minutes=45), "yes"),
                                   ("KXBTC15M-OLD", LATE_SINCE - timedelta(minutes=15), "yes")]
                        for ticker, opened, result in markets:
                            cur.execute("INSERT INTO public.markets VALUES (%s,%s,%s,%s)",
                                        (ticker, opened, opened + timedelta(minutes=15), result))
                            end = 120 if ticker == "KXBTC15M-NOLATE" else 896
                            for second, bid, ask, spot, strike, known in snaps({0: (50030, .83, .85)}, end=end):
                                cur.execute("""INSERT INTO public.snapshots(ticker,kind,captured_at,spot,strike,
                                                   yes_bid,yes_ask,seconds_from_open,strike_known)
                                               VALUES (%s,'open',%s,%s,%s,%s,%s,%s,%s)""",
                                            (ticker, opened + timedelta(seconds=second), spot, strike, bid, ask,
                                             second, known))
                    initialize(conn)
                    initialize_late(conn)
                    self.assertEqual(collect_late(conn), 2)
                    self.assertEqual(collect_late(conn), 0)
                    self.assertEqual(coverage(conn), {"settled": 3, "with_late_rows": 2, "recorded": 2})
                    stats = report_late(conn)["strategies"]["late_leader_80_90"]
                    self.assertEqual((stats["settled"], stats["wins"]), (2, 1))
                    self.assertAlmostEqual(stats["total_net"], (1 - .85 - .01) + (-.85 - .01))
                    lines = late_lines(conn)
                    self.assertIn("with_late_rows=2 recorded=2", lines[1])
                    self.assertTrue(any(line.startswith("PAPER late_sniper_gap20_60s:") for line in lines))
                    # Rows recorded before an arm existed get only that arm added; others are untouched.
                    with conn, conn.cursor() as cur:
                        cur.execute("""UPDATE research.paper_late_observations
                                       SET payload = payload #- '{strategies,late_leader_80_90_early}'
                                         #- '{strategies,late_leader_80_90_early_calm}'
                                         || jsonb_build_object('marker', 1)""")
                        cur.execute("""UPDATE research.paper_late_observations
                                       SET payload = jsonb_set(payload, '{strategies,late_leader_80_90,skip_reason}',
                                                               '"kept"')""")
                    self.assertEqual(collect_late(conn), 0)
                    with conn, conn.cursor() as cur:
                        cur.execute("""SELECT payload->'strategies'->'late_leader_80_90_early'->>'simulated_entry',
                                              payload->'strategies'->'late_leader_80_90'->>'skip_reason',
                                              payload->>'marker'
                                       FROM research.paper_late_observations ORDER BY ticker""")
                        self.assertEqual(cur.fetchall(), [("0.85", "kept", "1")] * 2)
                finally:
                    conn.close()
            finally:
                server.cleanup()
