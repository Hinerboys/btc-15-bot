"""Read-only quoted-entry EV for spot-vs-strike gap rules at several decision times.

Entry price is the historical Kalshi ask on the chosen side at the decision (YES ask for YES,
1 - YES bid for NO), from a quote candle that ended before the decision and at most 90 seconds
earlier. Markets without such a quote are counted as uncovered, never priced at 50c.
"""
import argparse
import logging
import os
import tempfile
from pathlib import Path

from research.backfill import connect, iso
from research.evaluate import fee, wilson
from research.features import build_rows

OFFSETS = (45, 70, 180, 300)
GAPS = (15, 35, 50, 65)
CAPS = (.60, .70, None)


def rule_rows(rows, gap, cap):
    """Signals use |spot - strike| >= gap, matching the live bot's inclusive rule."""
    signals = quoted = 0
    trades = []
    for row in rows:
        if not row["eligible"] or row["result"] not in ("yes", "no"):
            continue
        distance = row["spot"] - row["strike"]
        if abs(distance) < gap:
            continue
        signals += 1
        yes = distance > 0
        price = row["yes_ask"] if yes else row["no_ask"]
        if price is None or not 0 < price < 1:
            continue
        quoted += 1
        if cap is not None and price > cap + 1e-9:
            continue
        won = yes == (row["result"] == "yes")
        trades.append((won, price, (1 - price if won else -price) - fee(price)))
    count = len(trades)
    wins = sum(t[0] for t in trades)
    return {"signals": signals, "quoted": quoted, "trades": count, "wins": wins,
            "accuracy": wins/count if count else None, "wilson95": wilson(wins, count),
            "mean_price": sum(t[1] for t in trades)/count if count else None,
            "mean_fee": sum(fee(t[1]) for t in trades)/count if count else None,
            "ev": sum(t[2] for t in trades)/count if count else None,
            "total": sum(t[2] for t in trades)}


def table(db, offsets=OFFSETS, gaps=GAPS, caps=CAPS):
    markets = db.execute("SELECT COUNT(*) FROM markets WHERE result IN ('yes','no')").fetchone()[0]
    with_quotes = db.execute("SELECT COUNT(DISTINCT ticker) FROM quotes").fetchone()[0]
    span = db.execute("SELECT MIN(open_ts), MAX(close_ts) FROM markets").fetchone()
    lines = [f"# Quoted-entry EV after taker fees ({markets} settled markets, "
             f"{iso(span[0]) if span[0] else 'n/a'} to {iso(span[1]) if span[1] else 'n/a'})", "",
             f"Markets with any stored Kalshi quote candle: {with_quotes} of {markets}.", ""]
    for offset in offsets:
        rows = build_rows(db, offset=offset)
        eligible = [r for r in rows if r["eligible"] and r["result"] in ("yes", "no")]
        covered = sum(r["quote_ts"] is not None for r in eligible)
        lines += [f"## +{offset}s: {covered} of {len(eligible)} feature-complete markets have a usable quote", "",
                  "| Rule | Cap | Signals | Quoted | Traded | Accuracy (95% CI) | Mean price | "
                  "EV/contract after fee | Total (1 contract) |",
                  "|---|---|---:|---:|---:|---|---:|---:|---:|"]
        for gap in gaps:
            for cap in caps:
                m = rule_rows(rows, gap, cap)
                acc = "n/a" if m["accuracy"] is None else (
                    f"{m['accuracy']*100:.1f}% ({m['wilson95'][0]*100:.0f}-{m['wilson95'][1]*100:.0f}%)")
                price = "n/a" if m["mean_price"] is None else f"{m['mean_price']*100:.1f}c"
                ev = "n/a" if m["ev"] is None else f"{m['ev']*100:+.1f}c"
                name = "spot_vs_strike $15" if gap == 15 else f"gap ${gap}"
                lines.append(f"| {name} | {'none' if cap is None else f'{cap*100:.0f}c'} | "
                             f"{m['signals']} | {m['quoted']} | {m['trades']} | {acc} | {price} | "
                             f"{ev} | ${m['total']:+.2f} |")
        lines.append("")
    lines.append("Historical quotes are one-minute candle closes, not guaranteed fills or depth. "
                 "Coinbase spot is a proxy for BRTI. Signals use |spot - strike| >= gap.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path,
                        default=Path(os.getenv("RESEARCH_DATA_DIR", "research/data")),
                        help="Uses DATA/history.sqlite when DATABASE_URL is unset")
    parser.add_argument("--offset", type=int, action="append", help="Repeatable; default 45 70 180 300")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = None
    if os.getenv("DATABASE_URL"):
        from research.postgres import ResearchStore
        store = ResearchStore.open(os.environ["DATABASE_URL"])
    try:
        with tempfile.TemporaryDirectory(prefix="quote-ev-") as tmp:
            if store:
                db = connect(Path(tmp) / "history.sqlite")
                logging.info("QUOTE EV SNAPSHOT: %s", store.snapshot(db))
            else:
                path = args.data / "history.sqlite"
                if not path.exists():
                    parser.error(f"{path} not found and DATABASE_URL is unset")
                db = connect(path)
            try:
                print(table(db, tuple(args.offset or OFFSETS)), flush=True)
            finally:
                db.close()
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    main()
