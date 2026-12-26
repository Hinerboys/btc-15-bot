"""One-shot or daily Railway research worker; no trading code or production SQL."""
import argparse
import hashlib
import json
import logging
import os
import time
from pathlib import Path

from research.backfill import KALSHI, PublicClient, collect, connect, iso, repair_quotes
from research.evaluate import evaluate
from research.features import DECISION_OFFSETS, write_features
from research.postgres import ResearchStore
from research.report import write_report


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    if value.lower() not in ("0", "1", "false", "true"):
        raise ValueError(f"{name} must be 0/1 or false/true")
    return value.lower() in ("1", "true")


def synthetic_history(data, days=14):
    """Deterministic smoke fixture, not BRTI or evidence about real-market skill."""
    import math
    import random
    data = Path(data)
    data.mkdir(parents=True, exist_ok=True)
    marker = data / "SYNTHETIC"
    if (data / "history.sqlite").exists():
        if not marker.exists():
            raise ValueError("Refusing to replace real history with a synthetic fixture")
        return
    marker.write_text("Synthetic fixture only. Never use these results as real-market evidence.\n")
    db = connect(data / "history.sqlite")
    rng = random.Random(17)
    start = 1735689600
    prices = {}
    price = 100000.0
    with db:
        for minute in range(-1450, days*1440+1):
            opening = price
            price += rng.gauss(0, 12) + 2*math.sin(minute/150)
            ts = start + minute*60
            prices[ts] = price
            db.execute("INSERT INTO candles VALUES (?,?,?,?,?,?)",
                       (ts, min(price, opening)-3, max(price, opening)+3, opening, price, 1))
        for index in range(days*96):
            opening = start+index*900
            closing = opening+900
            strike = prices[opening-60]
            expiration = prices[closing-60]
            ticker = f"KXBTC15M-SYNTHETIC-{index:06d}"
            db.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?)",
                       (ticker, opening, closing, strike, expiration,
                        "yes" if expiration >= strike else "no", closing+60, "synthetic", "{}"))
            if index % 3:
                db.execute("INSERT INTO quotes VALUES (?,?,?,?,?)",
                           (ticker, opening+60, .48, .52, "{}"))
    db.close()


def run_once(args, store=None, refresh=False, feature_rows=None):
    data = args.data
    if args.demo:
        synthetic_history(data)
    db = connect(data / "history.sqlite")
    try:
        repair_quotes(db)
        if store and not args.offline and not args.demo:
            # Migrate progress from SQLite databases created by older collector versions.
            store.save_history(db)
        if not args.offline and not args.demo:
            client = PublicClient(data / "cache", args.delay, before=args.before, after=args.after,
                                  store=store)
            counts = collect(db, client, args.kalshi_base, refresh,
                             args.skip_quotes, args.retry_missing_quotes)
            logging.info("History counts: %s", counts)
        if store and not args.offline:
            store.save_history(db)
        span = db.execute("SELECT MIN(open_ts),MAX(close_ts),COUNT(*) FROM markets").fetchone()
        if not span[2]:
            raise ValueError("No real history available. Run public backfill on Railway first.")
    finally:
        db.close()
    completed = []
    for offset in args.offset:
        rows, summary = write_features(data, offset=offset,
                                       rows=(feature_rows or {}).get(offset))
        logging.info("WALK-FORWARD START: offset=%ss eligible=%s trials=%s",
                     offset, summary["eligible"], args.trials)
        result = evaluate(data, train_days=args.train_days, test_days=args.test_days,
                          trials=args.trials, min_trades=args.min_trades,
                          seed=args.seed, contracts=args.contracts)
        result["feature_summary"] = summary
        result["synthetic"] = args.demo
        result["implementation_revision"] = os.getenv("RAILWAY_GIT_COMMIT_SHA", "unavailable")
        result["data_span"] = {"start": iso(span[0]), "end": iso(span[1]), "markets": span[2]}
        identity = json.dumps({"features": result["feature_sha256"],
                               "configuration": result["configuration"],
                               "summary": summary, "synthetic": args.demo,
                               "revision": result["implementation_revision"]}, sort_keys=True)
        run_id = hashlib.sha256(identity.encode()).hexdigest()
        result["run_id"] = run_id
        destination = data / "reports" / f"offset_{offset}"
        headline, files = write_report(result, rows, destination, args.charts, args.demo)
        evaluation_file = destination / "evaluation.json"
        evaluation_file.write_text(json.dumps(result, indent=2, allow_nan=False))
        files.append(("evaluation.json", "application/json", evaluation_file))
        if store:
            store.save_results(run_id, rows, result, files)
        logging.info("RESEARCH COMPLETE: offset=%ss; %s; %s markets from %s to %s; run=%s",
                     offset, headline, span[2], iso(span[0]), iso(span[1]), run_id)
        for name, m in result["strategies"].items():
            logging.info("%s: trades=%s coverage=%.1f%% accuracy=%s EV/contract at 50c=%s "
                         "quote trades=%s quote accuracy=%s mean price=%s price range=%s..%s "
                         "gross EV=%s mean fee=%s quote EV=%s",
                         name, m["trades"], m["coverage"]*100, m["accuracy"], m["ev_50_taker"],
                         m["quoted_trades"], m["quoted_accuracy"], m["quoted_mean_price"],
                         m["quoted_min_price"], m["quoted_max_price"], m["quoted_gross_ev"],
                         m["quoted_mean_fee"], m["quoted_ev_taker"])
        completed.append(run_id)
    return completed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path,
                        default=Path(os.getenv("RESEARCH_DATA_DIR", "research/data")))
    parser.add_argument("--kalshi-base", choices=[KALSHI, "https://api.elections.kalshi.com/trade-api/v2"],
                        default=os.getenv("RESEARCH_KALSHI_BASE", KALSHI))
    parser.add_argument("--offline", action="store_true", help="Use existing local cached history")
    parser.add_argument("--demo", action="store_true", help="Synthetic tests only; refuses real databases")
    parser.add_argument("--offset", type=int, action="append", help="Repeatable; default evaluates %s seconds" % (DECISION_OFFSETS,))
    parser.add_argument("--train-days", type=int, default=int(os.getenv("RESEARCH_TRAIN_DAYS", "30")))
    parser.add_argument("--test-days", type=int, default=int(os.getenv("RESEARCH_TEST_DAYS", "7")))
    parser.add_argument("--trials", type=int, default=int(os.getenv("RESEARCH_TRIALS", "512")))
    parser.add_argument("--min-trades", type=int, default=int(os.getenv("RESEARCH_MIN_TRADES", "40")))
    parser.add_argument("--contracts", type=int, default=int(os.getenv("RESEARCH_CONTRACTS", "1")))
    parser.add_argument("--seed", type=int, default=15)
    parser.add_argument("--delay", type=float, default=float(os.getenv("RESEARCH_MIN_REQUEST_SECONDS", "2")))
    parser.add_argument("--before", type=int, default=int(os.getenv("RESEARCH_PAUSE_BEFORE_SECONDS", "30")))
    parser.add_argument("--after", type=int, default=int(os.getenv("RESEARCH_PAUSE_AFTER_SECONDS", "210")))
    parser.add_argument("--skip-quotes", action="store_true", default=env_bool("RESEARCH_SKIP_QUOTES"))
    parser.add_argument("--retry-missing-quotes", action="store_true")
    parser.add_argument("--no-charts", dest="charts", action="store_false",
                        default=env_bool("RESEARCH_CHARTS", True))
    parser.add_argument("--daily", action="store_true", default=env_bool("RESEARCH_REFRESH_DAILY"))
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    args.offset = args.offset or list(DECISION_OFFSETS)
    if args.demo and (args.daily or os.getenv("DATABASE_URL")):
        parser.error("Synthetic demo must not write to Railway Postgres or run daily")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.data.mkdir(parents=True, exist_ok=True)
    if not args.demo and (args.data / "SYNTHETIC").exists():
        parser.error("Synthetic data directory cannot be used for a real run")
    store = ResearchStore.open(os.environ["DATABASE_URL"]) if os.getenv("DATABASE_URL") else None
    try:
        refresh = args.refresh or args.daily
        while True:
            run_once(args, store, refresh)
            if not args.daily:
                break
            logging.info("Daily research mode: sleeping 24 hours before refresh")
            time.sleep(86400)
            refresh = True
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    main()
