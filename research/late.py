"""Late-entry paper arms, from the live bot's stored late snapshots. Never submits orders, sends no requests.

The live bot stores order-book + spot snapshots about every 5 s through close (CAPTURE_LATE_INTERVAL_S, deployed
2026-12-29 03:30 UTC). Once a market has settled, each arm is evaluated once from those rows and recorded in
research.paper_late_observations (the open-time observations stay immutable and untouched). Entry is the ask of the
chosen side (YES ask, or NO ask = 1 - YES bid); fees are the taker fee, as in the other paper arms. The only request
is the Sniper 24h-trend guard's public Coinbase 1-minute candles (sync_minutes), paced and outside the open blackout.
"""
import argparse
import json
import logging
import math
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from research.paper import (COINBASE_CANDLES, EXPERIMENT, SKIPF_MOVE_DOLLARS, connect, in_blackout, initialize,
                            paced_json, report_lines, stored_skip, summarize)

LATE_SINCE = datetime(2026, 12, 29, 3, 30, tzinfo=timezone.utc)
MARKET_SECONDS = 900
RANGE_SECONDS, CALM_RANGE = 180, 53.0  # 3-minute spot range (max - min of snapshot spots), calm if under $53
RANGE_MIN_ROWS, RANGE_MAX_GAP = 20, 10  # range needs >= 20 spots, the oldest within 10 s of the window start
POINT_TOLERANCE = 6
# name: (kind, parameters)
LATE_STRATEGIES = {
    "late_leader_80_90": ("leader", (.80, .90, False)),
    "late_leader_80_90_calm": ("leader", (.80, .90, True)),
    # Approved 2027-01-01 (minute study), mirroring live 3f342d8 BTC_LATE_ANTISPIKE_CENTS=15: the Late 80 calm rule,
    # but a snapshot is not bought if the leader's ask rose >= 15c since the snapshot nearest 60 s earlier
    # (within +/-10 s; none or no quote there = allowed); checked before the calm range, every snapshot.
    "late_leader_80_90_calm_antispike15": ("leader", (.80, .90, True, (120, 300), (60, .15))),
    # Approved 2027-01-01 (after live KXBTC15M-27JAN011330-30: skipped 87/84/83c spikes, then bought 80c and lost):
    # the same anti-spike check, but the first spiked snapshot ends the market - no Late 80 entry afterwards.
    "late_leader_80_90_calm_antispike15_skipmarket": ("leader", (.80, .90, True, (120, 300), (60, .15, True))),
    "late_leader_80_90_early": ("leader", (.80, .90, False, (240, 300))),
    "late_leader_80_90_early_calm": ("leader", (.80, .90, True, (240, 300))),
    "late_leader_70_80_calm": ("leader", (.70, .80, True)),
    "late_leader_70_80_early": ("leader", (.70, .80, False, (240, 300))),
    "late_leader_70_80_early_calm": ("leader", (.70, .80, True, (240, 300))),
    "late_leader_70_80_last90": ("leader", (.70, .80, False, (45, 90))),
    "late_trailer_30_45_3min": ("trailer", (180, .30, .45)),
    "late_sniper_gap20_60s": ("sniper", (60, 20.0, .50, .95)),
}
LEADER_WINDOW = (120, 300)  # seconds left to close, inclusive
# Approved 2027-01-01 (gate study "same side" idea): the base arm, but skipped when the live Early skip filter
# fired at +60 s (paper observation gate60) for the same side this Late entry buys. gated name -> base name.
LATE_GATED = {
    "late_leader_80_90_calm_earlygate_sameside": "late_leader_80_90_calm",
    "late_sniper_gap20_60s_earlygate_sameside": "late_sniper_gap20_60s",
}
# Approved 2027-01-01 (trend study): the base arm, but skipped when the side it buys agrees with a strong 24h BTC
# trend at the entry (1:00 left). Trend as in trend_study.py, from Coinbase 1-minute closes up to the candle that
# finishes at the entry: change = close / close 24h (1440 min) earlier - 1; vol = sample std of 1-minute log returns
# over the 7 days (10080 returns) ending there, at least 3 days (4320) present; strong = |change| > vol*sqrt(1440);
# "with" = YES in an up move (change > 0), NO otherwise. Unknown trend = missing_trend (unknown, not a trade).
# name -> (base, trend minutes, payload key). Sniper: judged at 1:00 left. Late 80 4h guard (approved 2027-01-01):
# judged at the buy snapshot (the last candle finished by then), strong = |4h change| > vol*sqrt(240).
LATE_TREND = {"late_sniper_gap20_60s_trend24_guard": ("late_sniper_gap20_60s", 1440, "trend24"),
              "late_leader_80_90_calm_trend4h_guard": ("late_leader_80_90_calm", 240, "trend4h")}
# Approved 2027-01-01 (post hoc, live Late 80 fills): the base arm, but skipped when it buys the side BTC was on vs the
# strike at +60 s (snapshot nearest +60 s within 3 s, as gate_study.py). Unknown side or spot = strike: missing_side60.
LATE_SIDE60 = {"late_leader_80_90_calm_notside60": "late_leader_80_90_calm"}
SIDE60_TOLERANCE = 3
# Approved 2027-01-01 (batch trend study): skip a Sniper buy toward a nearby 48h extreme - position in the 48h range
# pos = (close - low) / (high - low) over the 2880 1-minute candles ending with the one finished at 1:00 left (1-minute
# highs/lows; high = low = pos .5 when flat); YES with pos >= .8 or NO with pos <= .2. name -> base arm: standalone on
# the Sniper, and stacked on the 24h trend guard (skipped if either fires; unknown 24h trend stays unknown).
LATE_EXTREME = {"late_sniper_gap20_60s_extreme48_guard": "late_sniper_gap20_60s",
                "late_sniper_gap20_60s_trend24_extreme48_guard": "late_sniper_gap20_60s_trend24_guard"}
EXTREME_MINUTES, EXTREME_EDGE = 2880, .2
TREND_MINUTES, TREND_VOL_MINUTES, TREND_VOL_MIN = 1440, 10080, 4320
MINUTES_SEED_DAYS = 8  # candle_history seed before LATE_SINCE (7-day volatility + margin)

DDL = """
CREATE TABLE IF NOT EXISTS research.paper_late_observations (
  experiment text NOT NULL REFERENCES research.paper_experiments(id),
  ticker text NOT NULL, open_time timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  payload jsonb NOT NULL, PRIMARY KEY (experiment, ticker)
);
CREATE TABLE IF NOT EXISTS research.paper_btc_minutes (
  ts bigint PRIMARY KEY, close double precision NOT NULL, source text NOT NULL
);
ALTER TABLE research.paper_btc_minutes ADD COLUMN IF NOT EXISTS high double precision,
  ADD COLUMN IF NOT EXISTS low double precision;
"""

LATE_MARKETS_SQL = """
SELECT m.ticker, m.open_time, m.close_time FROM public.markets m
WHERE m.ticker LIKE 'KXBTC15M-%%' AND m.open_time >= %s AND m.result IN ('yes','no')
  AND EXISTS (SELECT 1 FROM public.snapshots s WHERE s.ticker=m.ticker AND s.kind='open'
              AND s.seconds_from_open > 125)
  AND NOT EXISTS (SELECT 1 FROM research.paper_late_observations o
                  WHERE o.experiment=%s AND o.ticker=m.ticker)
ORDER BY m.open_time, m.ticker
LIMIT 500
"""

LATE_SNAPSHOTS_SQL = """
SELECT seconds_from_open, yes_bid, yes_ask, spot, strike, strike_known
FROM public.snapshots
WHERE ticker=%s AND kind='open' AND seconds_from_open >= 0 AND seconds_from_open <= %s
ORDER BY seconds_from_open
"""

COVERAGE_SQL = """
SELECT COUNT(*),
       COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM public.snapshots s WHERE s.ticker=m.ticker
                                      AND s.kind='open' AND s.seconds_from_open > 125)),
       COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM research.paper_late_observations o
                                      WHERE o.experiment=%s AND o.ticker=m.ticker))
FROM public.markets m
WHERE m.ticker LIKE 'KXBTC15M-%%' AND m.open_time >= %s AND m.result IN ('yes','no')
"""


def number(value):
    if value is None:
        return None
    value = float(value)
    return value if value == value and abs(value) != float("inf") else None


def parse(snapshots):
    """(seconds, yes_bid, yes_ask, spot) rows with a spot, and the market's strike (first known, > 0)."""
    rows, strike = [], None
    for at, bid, ask, spot, row_strike, known in snapshots or []:
        at, bid, ask, spot, row_strike = map(number, (at, bid, ask, spot, row_strike))
        if strike is None and known and row_strike and row_strike > 0:
            strike = row_strike
        if at is None or not spot or spot <= 0:
            continue
        bid = bid if bid is not None and 0 < bid < 1 else None
        ask = ask if ask is not None and 0 < ask < 1 else None
        rows.append((at, bid, ask, spot))
    return rows, strike


def side_ask(row, side):
    """Ask for `side`; None when that side of the book is empty."""
    _, bid, ask, _ = row
    if side == "yes":
        return ask
    return None if bid is None else round(1 - bid, 6)


def spot_range(rows, at):
    """Max - min snapshot spot over the RANGE_SECONDS before `at`, or None without enough rows."""
    spots = [(s, spot) for s, _, _, spot in rows if at - RANGE_SECONDS <= s <= at]
    if len(spots) < RANGE_MIN_ROWS or spots[0][0] > at - RANGE_SECONDS + RANGE_MAX_GAP:
        return None
    values = [spot for _, spot in spots]
    return max(values) - min(values)


def entry(row, strike, side, price, rows):
    at, bid, ask, spot = row
    return {"second": at, "seconds_left": round(MARKET_SECONDS - at, 3), "spot": spot, "strike": strike,
            "gap": spot - strike, "side": side, "price": price, "yes_bid": bid, "yes_ask": ask,
            "range_3m": spot_range(rows, at)}


def arm(direction=None, price=None, reason=None, detail=None):
    return {"direction": direction, "observed_ask": price,
            "simulated_entry": price if direction and reason is None else None,
            "skip_reason": reason, "entry": detail}


def within(price, low, high):
    return price is not None and low - 1e-9 <= price <= high + 1e-9


def price_before(rows, at, side, back, tolerance=10):
    """`side` ask at the snapshot nearest `back` s before `at` (within `tolerance` s, as live's late anti-spike),
    else None (also when that snapshot has no usable quote)."""
    near = [row for row in rows if abs(row[0] - (at - back)) <= tolerance]
    row = min(near, key=lambda item: (abs(item[0] - (at - back)), item[0])) if near else None
    return None if row is None else side_ask(row, side)


def leader_arm(rows, strike, low, high, calm, window_left=LEADER_WINDOW, spike=None):
    """First snapshot with `window_left` (default 300-120) s left where the leader's ask is in [low, high]
    (and, if calm, range < $53; if spike=(back, rise), the ask did not rise >= rise over `back` s)."""
    first, last = MARKET_SECONDS - window_left[1], MARKET_SECONDS - window_left[0]
    window = [row for row in rows if first <= row[0] <= last]
    if not window:
        return arm(reason="missing_snapshots")
    range_missing, spiked = False, 0
    for row in window:
        if row[3] == strike:
            continue  # no leader at this snapshot
        side = "yes" if row[3] > strike else "no"
        price = side_ask(row, side)
        if not within(price, low, high):
            continue
        change = None
        if spike:  # before the calm check, as live (late_entry._leader_in_window)
            before = price_before(rows, row[0], side, spike[0])
            change = None if before is None else round(price - before, 6)
            if change is not None and change >= spike[1] - 1e-9:
                spiked += 1
                if len(spike) > 2 and spike[2]:  # "skip the market": no entry after the first spike
                    return arm(reason="late_antispike_market",
                               detail=dict(entry(row, strike, side, price, rows), price_change=change))
                continue
        if calm:
            width = spot_range(rows, row[0])
            if width is None:
                range_missing = True
                continue
            if width >= CALM_RANGE:
                continue
        detail = entry(row, strike, side, price, rows)
        if spike:
            detail.update(price_change=change, spike_seconds=spike[0], spike_limit=spike[1], spikes_skipped=spiked)
        return arm(side, price, None, detail)
    if spiked:
        return arm(reason="late_antispike", detail={"spikes_skipped": spiked})
    return arm(reason="missing_range" if range_missing else "no_trigger")


def point(rows, seconds_left):
    target = MARKET_SECONDS - seconds_left
    near = [row for row in rows if abs(row[0] - target) <= POINT_TOLERANCE]
    return min(near, key=lambda row: (abs(row[0] - target), row[0])) if near else None


def trailer_arm(rows, strike, seconds_left, low, high):
    row = point(rows, seconds_left)
    if row is None:
        return arm(reason="missing_snapshot")
    if row[3] == strike:
        return arm(reason="no_leader")
    side = "no" if row[3] > strike else "yes"
    price = side_ask(row, side)
    detail = entry(row, strike, side, price, rows)
    if price is None:
        return arm(side, None, "missing_quote", detail)
    return arm(side, price, None if within(price, low, high) else "out_of_range", detail)


def sniper_arm(rows, strike, seconds_left, max_gap, low, high):
    row = point(rows, seconds_left)
    if row is None:
        return arm(reason="missing_snapshot")
    if row[3] == strike:
        return arm(reason="no_leader")
    side = "yes" if row[3] > strike else "no"
    price = side_ask(row, side)
    detail = entry(row, strike, side, price, rows)
    if abs(row[3] - strike) >= max_gap:
        return arm(None, None, "gap_too_wide", detail)
    if price is None:
        return arm(side, None, "missing_quote", detail)
    return arm(side, price, None if within(price, low, high) else "out_of_range", detail)


def trend24(closes, at_ts, minutes=TREND_MINUTES):
    """Trend over `minutes` (default 24h) at the Coinbase 1-minute candle finishing at `at_ts`. `closes` maps candle start ts -> close
    (missing minutes carry the previous close forward). None without that candle, the close `minutes` earlier, or
    3 days of returns."""
    end = at_ts - 60
    start = end - TREND_VOL_MINUTES * 60
    seed = [ts for ts in closes if ts < start]
    last = closes[max(seed)] if seed else None
    series = []
    for k in range(TREND_VOL_MINUTES + 1):
        last = closes.get(start + 60 * k, last)
        series.append(last)
    now, before = series[-1], series[-1 - minutes]
    if not now or not before:
        return None
    returns = [math.log(b / a) for a, b in zip(series, series[1:]) if a and b]
    if len(returns) < TREND_VOL_MIN:
        return None
    mean = sum(returns) / len(returns)
    vol = math.sqrt(sum((x - mean) ** 2 for x in returns) / (len(returns) - 1))
    change = now / before - 1
    z = abs(change) / (vol * math.sqrt(minutes)) if vol > 0 else None
    if z is None:
        return None
    return {"at": at_ts, "spot": now, "spot_before": before, "minutes": minutes, "change": change, "move": now - before, "vol_1m": vol,
            "z": z, "strong": z > 1, "up": change > 0, "returns": len(returns)}


def trend_arm(base, trend, key="trend24"):
    """`base` unless its side agrees with a strong trend (then skipped). Unknown trend = missing_trend."""
    out = dict(base)
    if base.get("simulated_entry") is None:
        return out
    if not trend or trend.get("missing"):
        out.update(simulated_entry=None, skip_reason="missing_trend",
                   **{key: {"missing": (trend or {}).get("missing", "not_synced")}})
        return out
    out[key] = trend
    with_trend = trend["up"] if base.get("direction") == "yes" else not trend["up"]
    if trend["strong"] and with_trend:
        out.update(simulated_entry=None, skip_reason=f"{key}_with_side")
    return out


def trend_source(cur):
    """trend_at(at_ts) from research.paper_btc_minutes: a trend24 dict, or {"missing": reason}."""
    cur.execute("SELECT max(ts) FROM research.paper_btc_minutes")
    synced = cur.fetchone()[0]

    def trend_at(at_ts, minutes=TREND_MINUTES):
        end = at_ts - 60
        if synced is None or synced < end:
            return {"missing": "not_synced"}
        cur.execute("SELECT ts, close FROM research.paper_btc_minutes WHERE ts BETWEEN %s AND %s",
                    (end - TREND_VOL_MINUTES * 60 - 3600, end))
        return trend24({int(ts): float(close) for ts, close in cur.fetchall()}, at_ts, minutes) \
            or {"missing": "insufficient_history"}
    return trend_at


def extreme48(candles, at_ts, minutes=EXTREME_MINUTES):
    """Position in the `minutes` high-low range at the candle finishing at `at_ts`. `candles` maps start ts ->
    (close, high, low); a missing last minute carries the previous close. None without enough history."""
    end = at_ts - 60
    start = end - (minutes - 1) * 60
    prior = [ts for ts in candles if ts <= end]
    if not prior or min(candles) > start + 3600:
        return None
    close = candles[max(prior)][0]
    inside = [candles[ts] for ts in candles if start <= ts <= end]
    high = max([c if h is None else h for c, h, _ in inside] + [close])
    low = min([c if lo is None else lo for c, _, lo in inside] + [close])
    pos = (close - low) / (high - low) if high > low else .5
    return {"at": at_ts, "spot": close, "high": high, "low": low, "pos": pos, "minutes": minutes,
            "candles": len(inside)}


def extreme_arm(base, extreme):
    """`base` unless it buys toward a nearby 48h extreme (then skipped). Unknown = missing_trend."""
    out = dict(base)
    if base.get("simulated_entry") is None:
        return out
    if not extreme or extreme.get("missing"):
        out.update(simulated_entry=None, skip_reason="missing_trend",
                   extreme48={"missing": (extreme or {}).get("missing", "not_synced")})
        return out
    out["extreme48"] = extreme
    side_pos = extreme["pos"] if base.get("direction") == "yes" else 1 - extreme["pos"]
    if side_pos >= 1 - EXTREME_EDGE:
        out.update(simulated_entry=None, skip_reason="toward_48h_extreme")
    return out


def extreme_source(cur):
    """extreme_at(at_ts) from research.paper_btc_minutes: an extreme48 dict, or {"missing": reason}."""
    cur.execute("SELECT max(ts) FROM research.paper_btc_minutes")
    synced = cur.fetchone()[0]

    def extreme_at(at_ts):
        end = at_ts - 60
        if synced is None or synced < end:
            return {"missing": "not_synced"}
        cur.execute("SELECT ts, close, high, low FROM research.paper_btc_minutes WHERE ts BETWEEN %s AND %s",
                    (end - EXTREME_MINUTES * 60 - 3600, end))
        rows = cur.fetchall()
        if any(high is None or low is None for ts, _, high, low in rows if ts > end - EXTREME_MINUTES * 60):
            return {"missing": "not_synced"}  # highs/lows not repaired yet
        return extreme48({int(ts): (float(c), float(h), float(lo)) for ts, c, h, lo in rows}, at_ts) \
            or {"missing": "insufficient_history"}
    return extreme_at


def coinbase_minutes(start_ts, end_ts):
    """Coinbase 1-minute (start_ts, close, high, low) candles from start_ts to end_ts inclusive (at most 300)."""
    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"granularity": 60, "start": iso(start_ts), "end": iso(end_ts)})
    return [(int(row[0]), float(row[4]), float(row[2]), float(row[1]))
            for row in paced_json(f"{COINBASE_CANDLES}?{query}")]


def sync_minutes(conn, fetch=coinbase_minutes, now=None, max_requests=20):
    """Keep research.paper_btc_minutes current for the trend / 48h-extreme guards: seeded once from
    research.candle_history, then public Coinbase 1-minute candles up to the last finished minute, outside the open
    blackout, paced. Rows stored before highs/lows were kept are repaired (candle_history in the database, the rest
    re-fetched) within the same request budget. Returns candles added or repaired."""
    now_ts = int(now if now is not None else time.time())
    if in_blackout(now_ts):
        return 0
    added = 0
    with conn, conn.cursor() as cur:
        cur.execute("SELECT max(ts) FROM research.paper_btc_minutes")
        last = cur.fetchone()[0]
        if last is None:
            seed = int(LATE_SINCE.timestamp()) - MINUTES_SEED_DAYS * 86400
            cur.execute("""INSERT INTO research.paper_btc_minutes(ts, close, high, low, source)
                           SELECT ts, (payload->>'close')::float8, (payload->>'high')::float8,
                                  (payload->>'low')::float8, 'candle_history' FROM research.candle_history
                           WHERE ts >= %s AND payload ? 'close' ON CONFLICT DO NOTHING""", (seed,))
            added += cur.rowcount
            cur.execute("SELECT max(ts) FROM research.paper_btc_minutes")
            last = cur.fetchone()[0] or seed - 60
        cur.execute("""UPDATE research.paper_btc_minutes b SET high = (h.payload->>'high')::float8,
                              low = (h.payload->>'low')::float8
                       FROM research.candle_history h
                       WHERE b.source = 'candle_history' AND b.high IS NULL AND h.ts = b.ts""")
        added += cur.rowcount
    requests = 0
    while requests < max_requests:  # repair highs/lows of earlier Coinbase rows
        with conn, conn.cursor() as cur:
            cur.execute("SELECT min(ts) FROM research.paper_btc_minutes WHERE high IS NULL OR low IS NULL")
            first = cur.fetchone()[0]
        if first is None:
            break
        end = first + 299 * 60
        try:
            rows = fetch(first, end)
        except Exception as exc:  # public endpoint; retried next loop
            logging.warning("PAPER MINUTES repair unavailable: %s", exc)
            return added
        requests += 1
        with conn, conn.cursor() as cur:
            cur.executemany("""UPDATE research.paper_btc_minutes SET high=%s, low=%s
                               WHERE ts=%s AND (high IS NULL OR low IS NULL)""",
                            [(high, low, ts) for ts, _, high, low in rows if first <= ts <= end])
            added += max(cur.rowcount, 0)
            cur.execute("""UPDATE research.paper_btc_minutes SET high=coalesce(high, close), low=coalesce(low, close)
                           WHERE ts BETWEEN %s AND %s AND (high IS NULL OR low IS NULL)""", (first, end))
    newest = now_ts // 60 * 60 - 120  # the candle starting here finished at least a minute ago
    while requests < max_requests:
        if last >= newest:
            break
        end = min(last + 300 * 60, newest)
        try:
            rows = [row for row in fetch(last + 60, end) if last < row[0] <= end and row[1] > 0]
        except Exception as exc:  # public endpoint; retried next loop
            logging.warning("PAPER MINUTES unavailable: %s", exc)
            break
        requests += 1
        if not rows:
            break
        with conn, conn.cursor() as cur:
            cur.executemany("""INSERT INTO research.paper_btc_minutes(ts, close, high, low, source)
                               VALUES (%s,%s,%s,%s,'coinbase') ON CONFLICT DO NOTHING""", rows)
        added += len(rows)
        last = max(row[0] for row in rows)
    return added


def late_observation(ticker, opened, closed, snapshots, early=None, trend_at=None, extreme_at=None):
    rows, strike = parse(snapshots)
    result = {"ticker": ticker, "open_time": opened.isoformat(), "close_time": closed.isoformat(),
              "strike": strike, "late_rows": sum(row[0] > 125 for row in rows), "strategies": {}}
    for name, (kind, params) in LATE_STRATEGIES.items():
        if strike is None:
            result["strategies"][name] = arm(reason="missing_strike")
        elif kind == "leader":
            result["strategies"][name] = leader_arm(rows, strike, *params)
        elif kind == "trailer":
            result["strategies"][name] = trailer_arm(rows, strike, *params)
        else:
            result["strategies"][name] = sniper_arm(rows, strike, *params)
    gate = early_gate(early, rows)
    for name, base in LATE_GATED.items():
        result["strategies"][name] = gated_arm(result["strategies"][base], gate)
    for name, (base, minutes, key) in LATE_TREND.items():
        base_arm = result["strategies"][base]
        if LATE_STRATEGIES[base][0] == "sniper":
            entry_ts = int(opened.timestamp()) + MARKET_SECONDS - 60
        else:  # the last 1-minute candle finished by the buy snapshot
            second = (base_arm.get("entry") or {}).get("second") or 0
            entry_ts = int(opened.timestamp()) + int(second // 60) * 60
        has_entry = base_arm.get("simulated_entry") is not None
        trend = trend_at(entry_ts, minutes) if trend_at and has_entry else None
        result["strategies"][name] = trend_arm(base_arm, trend, key)
    for name, base in LATE_EXTREME.items():
        base_arm = result["strategies"][base]
        has_entry = base_arm.get("simulated_entry") is not None
        entry_ts = int(opened.timestamp()) + MARKET_SECONDS - 60
        extreme = extreme_at(entry_ts) if extreme_at and has_entry else None
        result["strategies"][name] = extreme_arm(base_arm, extreme)
    for name, base in LATE_SIDE60.items():
        result["strategies"][name] = side60_arm(result["strategies"][base], side60(rows, strike))
    return result


def side60(rows, strike):
    """Side BTC was on vs the strike at +60 s (snapshot nearest +60 s within 3 s), or None."""
    near = [row for row in rows if abs(row[0] - 60) <= SIDE60_TOLERANCE]
    if not near or not strike:
        return None
    spot = min(near, key=lambda row: abs(row[0] - 60))[3]
    return None if spot == strike else ("yes" if spot > strike else "no")


def side60_arm(base, side):
    """`base` unless it buys the +60 s side (then skipped). Unknown +60 s side = missing_side60 (unknown)."""
    out = dict(base)
    if base.get("simulated_entry") is None:
        return out
    out["side60"] = side
    if side is None:
        out.update(simulated_entry=None, skip_reason="missing_side60")
    elif side == base.get("direction"):
        out.update(simulated_entry=None, skip_reason="same_side_as_60s")
    return out


def early_gate(early, rows):
    """The Early skip filter at +60 s for the +60 s side: the early observation's gate60, else rebuilt from a
    sibling arm's stored 3h range / 1h move (replay of markets recorded before gate60 existed), else None."""
    if not early:
        return None
    if early.get("gate60") is not None:
        return dict(early["gate60"], source="gate60")
    near = [row for row in rows if abs(row[0] - 60) <= 3 and row[3] and early.get("strike")]
    strike = early.get("strike")
    if not near or not strike:
        return None
    spot = min(near, key=lambda row: abs(row[0] - 60))[3]
    if spot == strike:
        return None
    side = "yes" if spot > strike else "no"
    detail = stored_skip(early, side, spot, early.get("prior_results_4"), SKIPF_MOVE_DOLLARS)
    return None if detail is None else dict(detail, side=side, spot=spot)


def gated_arm(base, gate):
    """`base` unless the Early filter fired at +60 s for the same side this entry buys (then skipped).
    An entry whose gate is unknown is recorded as missing_gate (unknown, not a trade)."""
    out = dict(base)
    if base.get("simulated_entry") is None:
        return out
    if gate is None:
        out.update(simulated_entry=None, skip_reason="missing_gate")
        return out
    out["early_gate"] = {"side": gate.get("side"), "fired": gate.get("fired", []),
                         "unavailable": gate.get("unavailable", []), "source": gate.get("source", "sibling")}
    if gate.get("fired") and gate.get("side") == base.get("direction"):
        out.update(simulated_entry=None, skip_reason="early_filter_same_side")
    return out


def early_payload(cur, ticker):
    cur.execute("SELECT payload FROM research.paper_observations WHERE experiment=%s AND ticker=%s",
                (EXPERIMENT, ticker))
    row = cur.fetchone()
    return row[0] if row else None


def initialize_late(conn):
    with conn, conn.cursor() as cur:
        cur.execute(DDL)


def collect_late(conn):
    """Record every settled market since LATE_SINCE with late rows that is not recorded yet. Database reads only."""
    recorded = 0
    while True:
        with conn, conn.cursor() as cur:
            cur.execute(LATE_MARKETS_SQL, (LATE_SINCE, EXPERIMENT))
            markets = cur.fetchall()
            trend_at, extreme_at = trend_source(cur), extreme_source(cur)
            for ticker, opened, closed in markets:
                cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
                snapshots = cur.fetchall()
                data = late_observation(ticker, opened, closed, snapshots, early_payload(cur, ticker), trend_at,
                                        extreme_at)
                cur.execute("""INSERT INTO research.paper_late_observations(experiment,ticker,open_time,payload)
                               VALUES (%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                            (EXPERIMENT, ticker, opened, json.dumps(data, allow_nan=False)))
                recorded += cur.rowcount
        if len(markets) < 500:
            add_missing_arms(conn)
            return recorded


def add_missing_arms(conn):
    """Add arms introduced after a market was recorded, from the same stored snapshots.

    Late arms are always evaluated after settlement from stored rows, so adding one later gives the same
    result as recording it at the time. Arms already present are never changed. Returns rows updated."""
    names = list(LATE_STRATEGIES) + list(LATE_GATED) + list(LATE_TREND) + list(LATE_EXTREME) + list(LATE_SIDE60)
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT o.ticker, o.open_time, m.close_time, o.payload->'strategies'
                       FROM research.paper_late_observations o JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s AND NOT (o.payload->'strategies' ?& %s)""", (EXPERIMENT, names))
        rows = cur.fetchall()
        trend_at, extreme_at = (trend_source(cur), extreme_source(cur)) if rows else (None, None)
        for ticker, opened, closed, present in rows:
            cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
            snapshots = cur.fetchall()
            fresh = late_observation(ticker, opened, closed, snapshots, early_payload(cur, ticker),
                                     trend_at, extreme_at)["strategies"]
            missing = {name: arm for name, arm in fresh.items() if name not in present}
            cur.execute("""UPDATE research.paper_late_observations
                           SET payload = jsonb_set(payload, '{strategies}', (payload->'strategies') || %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(missing, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER LATE ARMS ADDED to %s recorded markets", updated)
    return updated + regate(conn) + retrend(conn)


def retrend(conn):
    """Re-evaluate trend-guard arms recorded as missing_trend / not_synced once the minute table covers their entry
    (the worker's candle sync runs behind the recorded markets at first). Nothing else changes. Returns rows."""
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("SELECT max(ts) FROM research.paper_btc_minutes")
        synced = cur.fetchone()[0]
        if synced is None:
            return 0
        cur.execute("""SELECT o.ticker, o.open_time, m.close_time, o.payload->'strategies'
                       FROM research.paper_late_observations o JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s AND extract(epoch from o.open_time) + %s <= %s
                         AND EXISTS (SELECT 1 FROM jsonb_each(o.payload->'strategies') s
                                     WHERE s.key = ANY(%s) AND s.value->>'skip_reason' = 'missing_trend'
                                       AND coalesce(s.value->'trend24', s.value->'trend4h', s.value->'extreme48')->>'missing'
                                           = 'not_synced')""",
                    (EXPERIMENT, MARKET_SECONDS - 120, synced, list(LATE_TREND) + list(LATE_EXTREME)))
        rows = cur.fetchall()
        trend_at, extreme_at = trend_source(cur), extreme_source(cur)
        for ticker, opened, closed, present in rows:
            cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
            fresh = late_observation(ticker, opened, closed, cur.fetchall(), early_payload(cur, ticker),
                                     trend_at, extreme_at)["strategies"]
            redo = {name: dict(fresh[name], retrended=True) for name in list(LATE_TREND) + list(LATE_EXTREME)
                    if (present.get(name) or {}).get("skip_reason") == "missing_trend"}
            cur.execute("""UPDATE research.paper_late_observations
                           SET payload = jsonb_set(payload, '{strategies}', (payload->'strategies') || %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(redo, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER LATE TREND GUARD re-evaluated on %s markets", updated)
    return updated


def regate(conn):
    """Re-evaluate Early-gate arms recorded as missing_gate once the early observation has gate60 (backfilled
    replay input). Only missing_gate arms change; everything else is untouched. Returns rows updated."""
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT o.ticker, o.open_time, m.close_time, e.payload
                       FROM research.paper_late_observations o JOIN public.markets m ON m.ticker=o.ticker
                       JOIN research.paper_observations e ON e.experiment=o.experiment AND e.ticker=o.ticker
                       WHERE o.experiment=%s AND e.payload ? 'gate60' AND jsonb_typeof(e.payload->'gate60')='object'
                         AND EXISTS (SELECT 1 FROM jsonb_each(o.payload->'strategies') s
                                     WHERE s.key = ANY(%s) AND s.value->>'skip_reason' = 'missing_gate')""",
                    (EXPERIMENT, list(LATE_GATED)))
        for ticker, opened, closed, early in cur.fetchall():
            cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
            fresh = late_observation(ticker, opened, closed, cur.fetchall(), early)["strategies"]
            cur.execute("SELECT payload->'strategies' FROM research.paper_late_observations WHERE experiment=%s "
                        "AND ticker=%s", (EXPERIMENT, ticker))
            present = cur.fetchone()[0]
            redo = {name: dict(fresh[name], regated=True) for name in LATE_GATED
                    if (present.get(name) or {}).get("skip_reason") == "missing_gate"}
            cur.execute("""UPDATE research.paper_late_observations
                           SET payload = jsonb_set(payload, '{strategies}', (payload->'strategies') || %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(redo, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER LATE EARLY-GATE re-evaluated on %s markets", updated)
    return updated


def coverage(conn):
    with conn, conn.cursor() as cur:
        cur.execute(COVERAGE_SQL, (EXPERIMENT, LATE_SINCE))
        settled, with_late, recorded = cur.fetchone()
    return {"settled": settled, "with_late_rows": with_late, "recorded": recorded}


def report_late(conn):
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT o.payload, m.result FROM research.paper_late_observations o
                       LEFT JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s ORDER BY o.open_time, o.ticker""", (EXPERIMENT,))
        return summarize(cur.fetchall(), LATE_SINCE, f"{EXPERIMENT}_late", tuple(LATE_STRATEGIES))


def late_lines(conn):
    count = coverage(conn)
    lines = report_lines(report_late(conn))
    lines.insert(1, f"PAPER LATE COVERAGE since={LATE_SINCE.isoformat()} settled={count['settled']} "
                    f"with_late_rows={count['with_late_rows']} recorded={count['recorded']}")
    return lines


def main():
    parser = argparse.ArgumentParser(description="Backfill and report the late-entry paper arms (no requests).")
    parser.add_argument("--json", action="store_true", help="Print the full JSON report")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = connect()
    try:
        initialize(conn)
        initialize_late(conn)
        logging.info("PAPER LATE BACKFILL recorded=%s", collect_late(conn))
        if args.json:
            print(json.dumps({"coverage": coverage(conn), "report": report_late(conn)}, indent=2), flush=True)
        for line in late_lines(conn):
            print(line, flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
