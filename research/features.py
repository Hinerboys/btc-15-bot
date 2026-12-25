"""Build one causal feature row per market from cached SQLite history."""
import argparse
import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from research.backfill import connect

WINDOWS = (5, 10, 15, 30, 60, 240, 1440)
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
    candles = {c["ts"]: c for c in db.execute("SELECT * FROM candles")}
    quotes = {}
    for q in db.execute("SELECT * FROM quotes ORDER BY end_ts"):
        quotes.setdefault(q["ticker"], []).append(q)
    settled = sorted((m for m in markets if m["settlement_ts"] is not None),
                     key=lambda m: (m["settlement_ts"], m["close_ts"], m["ticker"]))
    available = []
    pointer = 0
    rows = []
    for m in markets:
        decision = m["open_ts"] + offset
        cutoff = decision - latency
        while pointer < len(settled) and settled[pointer]["settlement_ts"] <= cutoff:
            available.append(settled[pointer])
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
        history = [candles.get(ts) for ts in range(last_ts - 1440 * 60, last_ts + 1, 60)]
        if any(c is None for c in history):
            row["missing"] = "incomplete_24h_candles"
            rows.append(row)
            continue
        if any(not all(c[k] is not None and math.isfinite(c[k]) for k in ("close", "high", "low"))
               or c["close"] <= 0 or c["low"] <= 0 or c["high"] < c["low"] for c in history):
            row["missing"] = "invalid_candles"
            rows.append(row)
            continue
        spot = history[-1]["close"]
        changes = {w: spot - history[-1-w]["close"] for w in WINDOWS}
        last60 = history[-60:]
        range_pct = (max(c["high"] for c in last60) - min(c["low"] for c in last60)) / spot * 100
        path = sum(abs(history[i]["close"] - history[i-1]["close"])
                   for i in range(len(history)-60, len(history)))
        efficiency = abs(changes[60]) / path if path else 0
        previous = sorted((p for p in available if p["close_ts"] <= cutoff
                           and p["ticker"] != m["ticker"]),
                          key=lambda p: (p["close_ts"], p["ticker"]), reverse=True)[:100]
        results = [p["result"] for p in previous]
        row.update(eligible=1, spot=spot, bias=1, spot_strike=clamp((spot-m["strike"])/25),
                   volatility_60=clamp(range_pct/.3), trend_efficiency=efficiency,
                   previous_result=(1 if results[0] == "yes" else -1) if results else 0,
                   reversal=clamp(reversal_points(results)), history_count=len(results),
                   mastermind=mastermind(changes, range_pct, results), quote_edge=0)
        for w in WINDOWS:
            row[f"momentum_{w}"] = clamp(changes[w]/50)
        for w in (30, 60, 240, 1440):
            window = history[-w:]
            low, high = min(c["low"] for c in window), max(c["high"] for c in window)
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
    return rows


def write_features(data, offset=0, latency=2):
    data = Path(data)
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
