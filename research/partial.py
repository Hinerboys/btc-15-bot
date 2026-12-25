"""Continuously evaluate available history without HTTP requests or trading."""
import argparse
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path

from research.backfill import connect, iso
from research.evaluate import direction, metrics
from research.postgres import ResearchStore
from research.run import env_bool, run_once


def captured_test(raw_rows, min_holdout=10):
    """Fixed, predeclared strategies on the newest 30% of captured settled markets."""
    if raw_rows is None:
        return None
    raw_rows = sorted(raw_rows, key=lambda row: (row[1], row[0]))
    count = len(raw_rows)
    if count < 2:
        return None
    split = int(count * .7)
    # Keep simultaneous openings together and do not claim a holdout for an empty prefix.
    while 0 < split < count and raw_rows[split-1][1] == raw_rows[split][1]:
        split -= 1
    if split == 0 or count-split < min_holdout:
        return None
    test = raw_rows[split:]
    records = {name: [] for name in ("always_yes", "spot_gap_15", "spot_gap_25",
                                      "spot_gap_50", "spot_gap_minus_15")}
    valid_count = 0
    for (ticker, opened, closed, result, captured, spot, strike, bid, ask,
         spot_time, age) in test:
        row = {"ticker": ticker, "decision_ts": (captured or opened).timestamp(),
               "result": result, "yes_ask": None, "no_ask": None}
        valid = all(value is not None for value in (captured, spot, strike, spot_time, age))
        if valid:
            valid = (opened <= captured < closed and (captured-opened).total_seconds() <= 180
                     and spot_time <= captured and 0 <= float(age) <= 10)
        if valid:
            valid_count += 1
            gap = float(spot) - float(strike)
            if bid is not None and ask is not None and 0 < float(bid) <= float(ask) < 1:
                row["yes_ask"] = float(ask)
                row["no_ask"] = 1-float(bid)
            scores = {"always_yes": 1, "spot_gap_15": direction(gap, 15),
                      "spot_gap_25": direction(gap, 25), "spot_gap_50": direction(gap, 50),
                      "spot_gap_minus_15": -direction(gap, 15)}
        else:
            scores = {name: 0 for name in records}
        for name, score in scores.items():
            records[name].append((row, score))
    if not valid_count:
        return None
    result = {"source": "public live open snapshots, read-only",
              "settled_markets": count, "earlier_markets": split,
              "holdout_markets": len(test), "usable_snapshots": valid_count,
              "holdout_start": iso(test[0][1].timestamp()), "holdout_end": iso(test[-1][2].timestamp()),
              "strategies": {name: metrics(values, len(test)) for name, values in records.items()},
              "limitations": [
                  "Predeclared rules; newest 30% used as an exploratory chronological holdout.",
                  "Small and repeated holdouts, correlated markets, missing snapshots and comparisons can mislead.",
                  "Wilson confidence intervals assume independent trials and are not adjusted for multiple comparisons.",
                  "First eligible open snapshot may be up to 180 seconds after open, not necessarily at open.",
                  "Historical ask is a snapshot, not an actual or guaranteed fill; one-contract taker fee assumed.",
                  "Missing or stale spot/strike snapshots count in the denominator and result in STAY.",
                  "Not a live signal, a trading recommendation, or evidence of a 75% win rate."]}
    identity = json.dumps(result, sort_keys=True, allow_nan=False)
    result["run_id"] = hashlib.sha256(identity.encode()).hexdigest()
    return result


def save_captured(store, result, destination):
    lines = ["# Preliminary captured-market paper test", "",
             "**Exploratory only. No trades were placed.** This report uses already-captured "
             "live observations and settled results, not full Coinbase history.", "",
             f"Settled markets: {result['settled_markets']}; earlier split: {result['earlier_markets']}; "
             f"holdout: {result['holdout_markets']}; usable snapshots: {result['usable_snapshots']}.",
             f"Holdout: {result['holdout_start']} to {result['holdout_end']}.", "",
             "| Fixed strategy | Trades | Coverage | Accuracy (95% Wilson) | EV at 50c after taker fee | "
             "Quote-priced trades | Quote EV after taker fee |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    def value(number, scale, suffix):
        return "unavailable" if number is None else f"{number*scale:.1f}{suffix}"
    for name, m in result["strategies"].items():
        interval = m["accuracy_wilson95"]
        accuracy = value(m["accuracy"], 100, "%")
        if interval:
            accuracy += f" ({value(interval[0],100,'%')}-{value(interval[1],100,'%')})"
        lines.append(f"| {name} | {m['trades']} | {value(m['coverage'],100,'%')} | "
                     f"{accuracy} | {value(m['ev_50_taker'],100,'c')} | "
                     f"{m['quoted_trades']} | {value(m['quoted_ev_taker'],100,'c')} |")
    lines += ["", "## Limitations", ""]
    lines.extend("- " + item for item in result["limitations"])
    destination.mkdir(parents=True, exist_ok=True)
    report = destination / "REPORT.md"
    report.write_text("\n".join(lines)+"\n")
    data = destination / "evaluation.json"
    data.write_text(json.dumps(result, indent=2, allow_nan=False))
    store.save_results(result["run_id"], [], {"strategies": result["strategies"],
                                               "regimes": {}, **result},
                       [("REPORT.md", "text/markdown", report),
                        ("evaluation.json", "application/json", data)])
    logging.info("CAPTURED PAPER TEST COMPLETE: %s settled, %s holdout, %s usable snapshots, run=%s",
                 result["settled_markets"], result["holdout_markets"],
                 result["usable_snapshots"], result["run_id"])
    for name, m in result["strategies"].items():
        logging.info("%s: trades=%s coverage=%.1f%% accuracy=%s 50c_taker_ev=%s quote_ev=%s",
                     name, m["trades"], 100*m["coverage"], m["accuracy"],
                     m["ev_50_taker"], m["quoted_ev_taker"])


def run_partial(store, args):
    # Read a point-in-time copy. The collector can continue committing new chunks.
    captured = captured_test(store.captured_markets(), args.min_holdout)
    with tempfile.TemporaryDirectory(prefix="partial-", dir=args.data) as tmp:
        path = Path(tmp)
        db = connect(path / "history.sqlite")
        try:
            counts = store.snapshot(db)
        finally:
            db.close()
        logging.info("Partial backfill snapshot: %s", counts)
        if captured:
            save_captured(store, captured, path / "captured")
        else:
            logging.warning("Captured paper test waiting: snapshots unavailable, no usable snapshots, "
                            "or fewer than %s chronological holdout markets", args.min_holdout)
        history_db = connect(path / "history.sqlite")
        try:
            span = history_db.execute("SELECT MIN(open_ts), MAX(open_ts) FROM markets").fetchone()
        finally:
            history_db.close()
        if span[0] is None or span[1]-span[0] < args.train_days*86400:
            logging.warning("Walk-forward test waiting: less than %s days of market history",
                            args.train_days)
            return bool(captured)
        # Refuse to publish a report when no feature-complete OOS market exists.
        from research.features import DECISION_OFFSETS, build_rows
        history_db = connect(path / "history.sqlite")
        try:
            eligible = build_rows(history_db, offset=0)
        finally:
            history_db.close()
        oos = [row for row in eligible if row["eligible"]
               and row["decision_ts"] >= span[0] + args.train_days*86400]
        if len(oos) < args.min_holdout:
            logging.warning("Walk-forward test waiting: %s complete OOS markets; need %s. "
                            "Candles require a full prior 24h.", len(oos), args.min_holdout)
            return bool(captured)
        options = argparse.Namespace(data=path, demo=False, offline=True, offset=list(DECISION_OFFSETS),
                                     train_days=args.train_days, test_days=args.test_days,
                                     trials=args.trials, min_trades=args.min_trades,
                                     seed=15, contracts=1, charts=args.charts)
        run_once(options, store, feature_rows={0: eligible})
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path(os.getenv("RESEARCH_DATA_DIR", "research/data")))
    parser.add_argument("--train-days", type=int, default=int(os.getenv("PARTIAL_TRAIN_DAYS", "3")))
    parser.add_argument("--test-days", type=int, default=int(os.getenv("PARTIAL_TEST_DAYS", "1")))
    parser.add_argument("--min-trades", type=int, default=int(os.getenv("PARTIAL_MIN_TRADES", "10")))
    parser.add_argument("--min-holdout", type=int, default=int(os.getenv("PARTIAL_MIN_HOLDOUT", "10")))
    parser.add_argument("--trials", type=int, default=int(os.getenv("PARTIAL_TRIALS", "64")))
    parser.add_argument("--interval", type=int, default=int(os.getenv("PARTIAL_INTERVAL_SECONDS", "21600")))
    parser.add_argument("--once", action="store_true", default=env_bool("PARTIAL_ONCE"))
    parser.add_argument("--no-charts", dest="charts", action="store_false")
    args = parser.parse_args()
    if not os.getenv("DATABASE_URL"):
        parser.error("DATABASE_URL must reference the shared Postgres service")
    if min(args.train_days, args.test_days, args.min_trades, args.min_holdout) < 1 or args.trials < 0:
        parser.error("Days and minimums must be positive, and trials nonnegative")
    if args.interval < 300:
        parser.error("Interval must be at least 300 seconds")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.data.mkdir(parents=True, exist_ok=True)
    store = ResearchStore.open(os.environ["DATABASE_URL"])
    try:
        while True:
            run_partial(store, args)
            if args.once:
                break
            logging.info("Partial analysis sleeps %s seconds while backfill can continue; next check=%s",
                         args.interval, iso(time.time()+args.interval))
            time.sleep(args.interval)
    finally:
        store.close()


if __name__ == "__main__":
    main()
