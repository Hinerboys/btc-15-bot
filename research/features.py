"""Build one causal feature row per market from cached SQLite history."""
import argparse
import csv
import json
import logging
import math
import time
from array import array
from bisect import insort
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from research.backfill import connect

WINDOWS = (5, 10, 15, 30, 60, 240, 1440)
SPOT_STRIKE_DOLLARS_PER_SCORE = 25
FEATURES = (["bias", "spot_strike"] + [f"momentum_{w}" for w in WINDOWS]
            + [f"range_position_{w}" for w in (30, 60, 240, 1440)]
            + ["volatility_60", "trend_efficiency", "previous_result", "share_10",
               "share_20", "share_50", "share_100", "reversal", "quote_edge",
               "hour_sin", "hour_cos", "weekday_sin", "weekday_cos"])


def clamp(value, limit=3):
    return max(-limit, min(limit, value))


def move_points(change, scale=1):
    # Same dollar buckets as scoring.py, kept offline with no production import.
    size = abs(change)
    if size < 10 * scale:
        return 0
    return (1 if size < 25 * scale else 2 if size < 100 * scale else -3) * (
        1 if change > 0 else -1)


def share_points(results, n):
    window = results[:n]
    if len(window) < n:
        return 0
    ups = sum(r == "yes" for r in window)
    share = max(ups, n - ups) / n
    points = 3 if share >= .8 else 2 if share >= .75 else 1 if share >= .7 else 0
    return -points if ups > n - ups else points


def reversal_points(results):
    if not results:
        return 0
    run = 0
    for result in results:
        if result != results[0]:
            break
        run += 1
    points = 7 if run >= 4 else 4 if run == 3 else 0
    return -points if results[0] == "yes" else points


def mastermind(changes, range_pct, results):
    parts = [move_points(changes[5], .25) * -2, move_points(changes[15]) * -.5,
             move_points(changes[30]) * 2, move_points(changes[60])]
    adjusted_range = range_pct / .5
    vol = 3 if adjusted_range >= .5 else 2 if adjusted_range >= .3 else (
        1 if adjusted_range >= .15 else 0)
    parts.append(-vol * (1 if changes[5] > 0 else -1 if changes[5] < 0 else 0))
    parts.extend(share_points(results, n) for n in (10, 20, 50, 100))
    parts.append(reversal_points(results))
    return sum(clamp(part) for part in parts)


def build_rows(db, offset=0, latency=2):
    if not 0 <= offset <= 180 or latency < 0:
        raise ValueError("Decision offset must be 0..180 seconds; latency must be nonnegative")
    markets = db.execute("SELECT * FROM markets ORDER BY open_ts,ticker").fetchall()
    if not markets:
        raise ValueError("No markets in history.sqlite; run research.backfill first")
    started = time.monotonic()
    logging.info("FEATURES START: offset=%ss markets=%s; preparing candle windows", offset, len(markets))
    candles = {c["ts"]: c for c in db.execute("SELECT * FROM candles ORDER BY ts")}
    times = list(candles)
    indexes = {ts: index for index, ts in enumerate(times)}
    invalid = array("L", [0])
    path_total = array("d", [0.0])
    extrema = {w: (array("d"), array("d")) for w in (30, 60, 240, 1440)}
    highs = {w: deque() for w in (30, 60, 240, 1440)}
    lows = {w: deque() for w in highs}
    for i, ts in enumerate(times):
        c = candles[ts]
        valid = all(c[k] is not None and math.isfinite(c[k]) for k in ("close", "high", "low"))
        valid = valid and c["close"] > 0 and c["low"] > 0 and c["high"] >= c["low"]
        invalid.append(invalid[-1] + int(not valid))
        previous = candles[times[i-1]]["close"] if i else None
        move = abs(c["close"]-previous) if previous is not None and c["close"] is not None else 0
        path_total.append(path_total[-1] + (move if math.isfinite(move) else 0))
        for w in highs:
            high, low = highs[w], lows[w]
            while high and high[0][0] <= i-w:
                high.popleft()
            while low and low[0][0] <= i-w:
                low.popleft()
            if valid:
                while high and high[-1][1] <= c["high"]:
                    high.pop()
                while low and low[-1][1] >= c["low"]:
                    low.pop()
                high.append((i, c["high"]))
                low.append((i, c["low"]))
            extrema[w][0].append(low[0][1] if low else 0)
            extrema[w][1].append(high[0][1] if high else 0)
    logging.info("FEATURES WINDOWS READY: offset=%ss candles=%s elapsed=%.1fs",
                 offset, len(candles), time.monotonic()-started)
    quotes = {}
    for q in db.execute("SELECT * FROM quotes ORDER BY end_ts"):
        quotes.setdefault(q["ticker"], []).append(q)
    settled = sorted((m for m in markets if m["settlement_ts"] is not None),
                     key=lambda m: (max(m["settlement_ts"], m["close_ts"]), m["ticker"]))
    available = []
    pointer = 0
    rows = []
    for market_index, m in enumerate(markets):
        if market_index % 1000 == 0:
            logging.info("FEATURES PROGRESS: offset=%ss markets=%s/%s elapsed=%.1fs",
                         offset, market_index, len(markets), time.monotonic()-started)
        decision = m["open_ts"] + offset
        cutoff = decision - latency
        while pointer < len(settled) and max(
                settled[pointer]["settlement_ts"], settled[pointer]["close_ts"]) <= cutoff:
            p = settled[pointer]
            insort(available, (p["close_ts"], p["ticker"], p["result"]))
            if len(available) > 101:
                available.pop(0)
            pointer += 1
        # Candle timestamp labels its START; high/low/close become usable only after its END.
        last_ts = (cutoff - 60) // 60 * 60
        row = {"ticker": m["ticker"], "open_ts": m["open_ts"], "close_ts": m["close_ts"],
               "decision_ts": decision, "settlement_ts": m["settlement_ts"],
               "result": m["result"], "eligible": 0, "missing": "",
               "strike": m["strike"], "expiration_value": m["expiration_value"],
               "yes_ask": None, "no_ask": None, "quote_ts": None,
               "spot": None, "spot_ts": last_ts + 60, "regime": "missing",
               "history_count": 0, "mastermind": None}
        row.update({name: None for name in FEATURES})
        if decision >= m["close_ts"]:
            row["missing"] = "decision_after_close"
            rows.append(row)
            continue
        if m["strike"] is None:
            row["missing"] = "missing_strike"
            rows.append(row)
            continue
        first_index = indexes.get(last_ts - 1440*60)
        last_index = indexes.get(last_ts)
        if first_index is None or last_index is None or last_index-first_index != 1440:
            row["missing"] = "incomplete_24h_candles"
            rows.append(row)
            continue
        if invalid[last_index+1] != invalid[first_index]:
            row["missing"] = "invalid_candles"
            rows.append(row)
            continue
        spot = candles[last_ts]["close"]
        changes = {w: spot - candles[last_ts-w*60]["close"] for w in WINDOWS}
        low60, high60 = extrema[60][0][last_index], extrema[60][1][last_index]
        range_pct = (high60-low60) / spot * 100
        path = path_total[last_index+1]-path_total[last_index-59]
        efficiency = abs(changes[60]) / path if path else 0
        results = [p[2] for p in reversed(available) if p[1] != m["ticker"]][:100]
        row.update(eligible=1, spot=spot, bias=1,
                   spot_strike=clamp((spot-m["strike"])/SPOT_STRIKE_DOLLARS_PER_SCORE),
                   volatility_60=clamp(range_pct/.3), trend_efficiency=efficiency,
                   previous_result=(1 if results[0] == "yes" else -1) if results else 0,
                   reversal=clamp(reversal_points(results)), history_count=len(results),
                   mastermind=mastermind(changes, range_pct, results), quote_edge=0)
        for w in WINDOWS:
            row[f"momentum_{w}"] = clamp(changes[w]/50)
        for w in (30, 60, 240, 1440):
            low, high = extrema[w][0][last_index], extrema[w][1][last_index]
            row[f"range_position_{w}"] = 2 * (spot-low)/(high-low) - 1 if high > low else 0
        for n in (10, 20, 50, 100):
            # Fixed buckets encode the owner's reversal idea, not an assumed predictor.
            row[f"share_{n}"] = share_points(results, n)
        usable = [q for q in quotes.get(m["ticker"], [])
                  if m["open_ts"] <= q["end_ts"] <= cutoff
                  and decision - q["end_ts"] <= 90
                  and q["yes_bid"] is not None and q["yes_ask"] is not None
                  and 0 < q["yes_bid"] <= q["yes_ask"] < 1]
        if usable:
            q = usable[-1]
            row.update(yes_ask=q["yes_ask"], no_ask=1-q["yes_bid"], quote_ts=q["end_ts"],
                       quote_edge=2*((q["yes_ask"] + q["yes_bid"])/2-.5))
        when = datetime.fromtimestamp(decision, timezone.utc).astimezone(
            ZoneInfo("America/Los_Angeles"))
        hour = when.hour + when.minute/60
        row.update(hour_sin=math.sin(2*math.pi*hour/24), hour_cos=math.cos(2*math.pi*hour/24),
                   weekday_sin=math.sin(2*math.pi*when.weekday()/7),
                   weekday_cos=math.cos(2*math.pi*when.weekday()/7))
        extreme = "high" if row["range_position_60"] >= .6 else (
            "low" if row["range_position_60"] <= -.6 else "middle")
        row["regime"] = ("trend" if efficiency >= .3 else "chop") + ":" + (
            "highvol" if range_pct >= .3 else "lowvol") + ":" + extreme
        rows.append(row)
    logging.info("FEATURES COMPLETE: offset=%ss eligible=%s/%s elapsed=%.1fs",
                 offset, sum(r["eligible"] for r in rows), len(rows), time.monotonic()-started)
    return rows


def write_features(data, offset=0, latency=2, rows=None):
    data = Path(data)
    if rows is None:
        db = connect(data / "history.sqlite")
        try:
            rows = build_rows(db, offset, latency)
        finally:
            db.close()
    with (data / "features.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = {"markets": len(rows), "eligible": sum(r["eligible"] for r in rows),
               "opening_quotes": sum(r["yes_ask"] is not None for r in rows),
               "offset_seconds": offset, "assumed_publication_latency_seconds": latency}
    (data / "feature_summary.json").write_text(json.dumps(summary, indent=2))
    return rows, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("research/data"))
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--latency", type=int, default=2)
    args = parser.parse_args()
    _, summary = write_features(args.data, args.offset, args.latency)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
