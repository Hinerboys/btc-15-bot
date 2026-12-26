"""Read-only study: should spot-vs-strike follow, fade, or skip after streaks or big BTC moves?

No definition here is an approved live rule. Several explicit interpretations are compared with
the plain spot-vs-strike baseline. Every trigger uses only information available at the decision
time: earlier markets count only once settled, and BTC moves use completed Coinbase candles.
"""
import argparse
import json
import logging
import math
import os
import tempfile
from bisect import insort
from datetime import datetime, timezone
from pathlib import Path

from research.backfill import connect, iso
from research.evaluate import fee, wilson
from research.features import build_rows

STREAKS = (3, 4)
MOVE_MARKETS = (3, 4)
MOVE_DOLLARS = (100, 200, 300)
Z_95 = 1.95996398454


def side_won(direction, result):
    return (direction > 0) == (result == "yes")


def trade_value(direction, result, price):
    """Net dollars per contract for a taker buy at price (dollars)."""
    return (1 - price if side_won(direction, result) else -price) - fee(price)


def baseline_direction(row, gap):
    if not row["eligible"] or row["spot"] is None or row["strike"] is None:
        return 0
    distance = row["spot"] - row["strike"]
    return 1 if distance >= gap else (-1 if distance <= -gap else 0)


def records(db, offset, gap, latency=2):
    """One record per market with the baseline signal and causal trigger inputs."""
    rows = [r for r in build_rows(db, offset=offset, latency=latency) if r["result"] in ("yes", "no")]
    closes = {ts: close for ts, close in db.execute("SELECT ts, close FROM candles")}
    strikes = {open_ts: strike for open_ts, strike in db.execute(
        "SELECT open_ts, strike FROM markets WHERE strike IS NOT NULL")}
    rows.sort(key=lambda r: (r["open_ts"], r["ticker"]))
    for row in rows:
        row["direction"] = baseline_direction(row, gap)
        row["known_ts"] = max(row["settlement_ts"] or math.inf, row["close_ts"])
    settled = sorted(rows, key=lambda r: (r["known_ts"], r["close_ts"], r["ticker"]))
    pointer, known, known_signals = 0, [], []
    out = []
    for row in rows:
        cutoff = row["decision_ts"] - latency
        while pointer < len(settled) and settled[pointer]["known_ts"] <= cutoff:
            p = settled[pointer]
            insort(known, (p["close_ts"], p["ticker"], p["result"]))
            if p["direction"]:
                insort(known_signals, (p["close_ts"], p["ticker"], side_won(p["direction"], p["result"])))
            pointer += 1
        record = {"ticker": row["ticker"], "decision_ts": row["decision_ts"],
                  "result": row["result"], "direction": row["direction"],
                  "yes_ask": row["yes_ask"], "no_ask": row["no_ask"],
                  "previous_known": bool(known) and known[-1][0] == row["open_ts"],
                  "recent_results": [], "recent_signal_wins": [w for _, _, w in known_signals[-4:]],
                  "move": {}, "strike_drift": {}}
        # Contiguous run of settled markets ending at this market's open.
        expected = row["open_ts"]
        for close_ts, _, result in reversed(known[-max(STREAKS):]):
            if close_ts != expected:
                break
            record["recent_results"].append(result)
            expected -= 900
        if row["eligible"]:
            last_ts = row["spot_ts"] - 60
            for n in MOVE_MARKETS:
                then = closes.get(last_ts - n*900)
                if then is not None and closes.get(last_ts) is not None:
                    record["move"][n] = closes[last_ts] - then
                earlier = strikes.get(row["open_ts"] - n*900)
                if earlier is not None and row["strike"] is not None:
                    record["strike_drift"][n] = row["strike"] - earlier
        out.append(record)
    return out


def triggers():
    """Predeclared interpretations; (name, description, predicate(record) -> bool)."""
    found = []
    for n in STREAKS:
        found.append((f"signal_loss_streak_{n}",
                      f"last {n} settled hypothetical spot-vs-strike trades all lost",
                      lambda r, n=n: len(r["recent_signal_wins"]) >= n
                      and not any(r["recent_signal_wins"][-n:])))
        for relation in ("with", "against"):
            found.append((f"result_streak_{n}_signal_{relation}",
                          f"last {n} consecutive markets settled the same way; signal "
                          f"{'agrees with' if relation == 'with' else 'opposes'} that streak",
                          lambda r, n=n, relation=relation: _streak(r, n, relation)))
    for source, label in (("move", "Coinbase BTC moved"), ("strike_drift", "strike moved")):
        for n in MOVE_MARKETS:
            for dollars in MOVE_DOLLARS:
                for relation in ("with", "against"):
                    found.append((
                        f"{source}_{n}m_{dollars}_signal_{relation}",
                        f"{label} >= ${dollars} over the last {n} markets ({n*15} min); signal "
                        f"{'in the same direction' if relation == 'with' else 'in the opposite direction'}",
                        lambda r, source=source, n=n, dollars=dollars, relation=relation:
                        _move(r, source, n, dollars, relation)))
    return found


def _streak(record, n, relation):
    results = record["recent_results"]
    if len(results) < n or len(set(results[:n])) != 1:
        return False
    streak = 1 if results[0] == "yes" else -1
    return (record["direction"] == streak) == (relation == "with")


def _move(record, source, n, dollars, relation):
    change = record[source].get(n)
    if change is None or abs(change) < dollars:
        return False
    return (record["direction"] == (1 if change > 0 else -1)) == (relation == "with")


def summarize(trades):
    """trades: list of (direction, record). Accuracy and per-contract EV at 50c and at quotes."""
    count = len(trades)
    wins = sum(side_won(d, r["result"]) for d, r in trades)
    quoted = [(d, r, r["yes_ask"] if d > 0 else r["no_ask"]) for d, r in trades]
    quoted = [(d, r, p) for d, r, p in quoted if p is not None and 0 < p < 1]
    return {"trades": count, "wins": wins,
            "accuracy": wins/count if count else None,
            "wilson95": wilson(wins, count),
            "ev_50c": sum(trade_value(d, r["result"], .5) for d, r in trades)/count if count else None,
            "total_50c": sum(trade_value(d, r["result"], .5) for d, r in trades),
            "quoted_trades": len(quoted),
            "ev_quote": sum(trade_value(d, r["result"], p) for d, r, p in quoted)/len(quoted)
            if quoted else None}


def study(rows, multiple_tests=None):
    signalled = [r for r in rows if r["direction"]]
    baseline = summarize([(r["direction"], r) for r in signalled])
    middle = sorted(r["decision_ts"] for r in rows)[len(rows)//2] if rows else 0
    found = triggers()
    tests = multiple_tests or len(found)
    # Two-sided Bonferroni critical z across all predeclared interpretations.
    z_bonferroni = _normal_quantile(1 - .05/(2*tests))
    results = []
    p0 = baseline["accuracy"]
    for name, description, predicate in found:
        hit = [r for r in signalled if predicate(r)]
        rest = [r for r in signalled if not predicate(r)]
        follow = summarize([(r["direction"], r) for r in hit])
        fade = summarize([(-r["direction"], r) for r in hit])
        halves = [summarize([(r["direction"], r) for r in hit if (r["decision_ts"] < middle) == first])
                  for first in (True, False)]
        z = ((follow["accuracy"] - p0) / math.sqrt(p0*(1-p0)/follow["trades"])
             if follow["trades"] and p0 not in (None, 0, 1) else None)
        results.append({
            "name": name, "definition": description,
            "triggered": len(hit), "share_of_signals": len(hit)/len(signalled) if signalled else None,
            "follow": follow, "fade": fade,
            "follow_first_half_accuracy": halves[0]["accuracy"], "first_half_trades": halves[0]["trades"],
            "follow_second_half_accuracy": halves[1]["accuracy"], "second_half_trades": halves[1]["trades"],
            "z_vs_baseline": z,
            "survives_multiple_testing": z is not None and abs(z) >= z_bonferroni,
            "policy_stay_out": summarize([(r["direction"], r) for r in rest]),
            "policy_fade": summarize([(r["direction"], r) for r in rest]
                                     + [(-r["direction"], r) for r in hit]),
        })
    return {"markets": len(rows), "signals": len(signalled), "baseline": baseline,
            "previous_market_settled_by_decision": (
                sum(r["previous_known"] for r in rows)/len(rows) if rows else None),
            "interpretations_tested": tests, "bonferroni_z": z_bonferroni, "triggers": results}


def _normal_quantile(p):
    low, high = 0.0, 10.0
    for _ in range(100):
        mid = (low + high)/2
        if .5*(1 + math.erf(mid/math.sqrt(2))) < p:
            low = mid
        else:
            high = mid
    return (low + high)/2


def live_trades(store):
    """Actual live bot trades (read-only). Returns streak follow-ups or None if unavailable."""
    with store.connection:
        with store.connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor.execute("SELECT to_regclass('public.trader_orders')")
            if not cursor.fetchone()[0]:
                return None
            cursor.execute("""SELECT ticker, close_time, pnl FROM public.trader_orders
                              WHERE mode='live' AND filled > 0 AND pnl IS NOT NULL
                              ORDER BY close_time, ticker""")
            rows = cursor.fetchall()
    return live_streaks([float(pnl) for _, _, pnl in rows])


def live_streaks(pnls):
    out = {"settled_live_trades": len(pnls), "losses": sum(p < 0 for p in pnls)}
    for n in STREAKS:
        after = []
        run = 0
        for index, pnl in enumerate(pnls):
            run = run + 1 if pnl < 0 else 0
            if run >= n and index + 1 < len(pnls):
                after.append(pnls[index + 1] > 0)
        out[f"next_trade_after_{n}_losses"] = {"cases": len(after), "next_won": sum(after)}
    return out


def pct(value):
    return "n/a" if value is None else f"{value*100:.1f}%"


def cents(value):
    return "n/a" if value is None else f"{value*100:+.1f}c"


def interval(values):
    return "n/a" if not values else f"{values[0]*100:.0f}-{values[1]*100:.0f}%"


def report(result):
    base = result["baseline"]
    lines = [
        f"# Reversal study at +{result['offset']}s, spot-vs-strike gap >= ${result['gap']:g}",
        "",
        f"History: {result['markets']} settled markets {result['span']}; "
        f"{result['signals']} baseline signals.",
        f"Baseline: accuracy {pct(base['accuracy'])} ({interval(base['wilson95'])}), "
        f"EV at 50c {cents(base['ev_50c'])}/contract (total ${base['total_50c']:+.2f} over "
        f"all trades, 1 contract each), quote EV {cents(base['ev_quote'])} "
        f"on {base['quoted_trades']} quoted trades.",
        f"Previous market already settled at decision time: "
        f"{pct(result['previous_market_settled_by_decision'])}.",
        f"{result['interpretations_tested']} interpretations tested; |z| >= "
        f"{result['bonferroni_z']:.2f} needed to survive multiple testing.",
        "",
        "| Interpretation | Triggered | Follow acc (95% CI) | Fade acc | Follow EV 50c | Fade EV 50c "
        "| 1st/2nd half follow | Stay out: change in total | Fade: change in total | Differs from baseline after multiple testing? |",
        "|---|---:|---|---:|---:|---:|---|---:|---:|---|",
    ]
    for t in result["triggers"]:
        f, d = t["follow"], t["fade"]
        stay = t["policy_stay_out"]["total_50c"] - base["total_50c"]
        flip = t["policy_fade"]["total_50c"] - base["total_50c"]
        lines.append(
            f"| {t['name']} | {t['triggered']} | {pct(f['accuracy'])} ({interval(f['wilson95'])}) "
            f"| {pct(d['accuracy'])} | {cents(f['ev_50c'])} | {cents(d['ev_50c'])} "
            f"| {pct(t['follow_first_half_accuracy'])}/{pct(t['follow_second_half_accuracy'])} "
            f"| ${stay:+.2f} | ${flip:+.2f} | {'yes' if t['survives_multiple_testing'] else 'no'} |")
    lines += ["", "Definitions:"]
    lines += [f"- {t['name']}: {t['definition']}." for t in result["triggers"]]
    lines += ["", "Hypothetical trades only: historical losses are what spot-vs-strike would have "
              "done, not the live bot's actual fills. Coinbase spot is a proxy for BRTI. EV at "
              "50c assumes a 50c taker fill plus fee; quote EV uses the historical ask at the "
              "decision when available. Fade means buying the opposite side of the signal. 'Change in "
              "total' is the whole-history 50c P&L (1 contract per trade) of applying that action "
              "to triggered markets, minus the baseline."]
    live = result.get("live")
    if live:
        lines += ["", f"Actual live trades: {live['settled_live_trades']} settled, "
                  f"{live['losses']} losses."]
        for n in STREAKS:
            case = live[f"next_trade_after_{n}_losses"]
            lines.append(f"- After {n}+ live losses in a row: {case['cases']} cases, "
                         f"next trade won {case['next_won']}.")
    return "\n".join(lines)


def analyse(db, offset, gap, store=None):
    rows = records(db, offset, gap)
    result = study(rows)
    span = db.execute("SELECT MIN(open_ts), MAX(close_ts) FROM markets").fetchone()
    result.update(offset=offset, gap=gap,
                  span=f"from {iso(span[0])} to {iso(span[1])}" if span[0] else "")
    if store:
        try:
            result["live"] = live_trades(store)
        except Exception as exc:  # live table optional; never fail the history study
            logging.warning("Live trade summary unavailable: %s", exc)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path,
                        default=Path(os.getenv("RESEARCH_DATA_DIR", "research/data")),
                        help="Uses DATA/history.sqlite when DATABASE_URL is unset")
    parser.add_argument("--offset", type=int, action="append",
                        help="Decision seconds after open; repeatable (default 70)")
    parser.add_argument("--gap", type=float, default=15, help="Baseline spot-vs-strike gap in dollars")
    parser.add_argument("--json", action="store_true", help="Also print full JSON")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    offsets = args.offset or [70]
    store = None
    if os.getenv("DATABASE_URL"):
        from research.postgres import ResearchStore
        store = ResearchStore.open(os.environ["DATABASE_URL"])
    try:
        with tempfile.TemporaryDirectory(prefix="reversal-") as tmp:
            if store:
                path = Path(tmp) / "history.sqlite"
                db = connect(path)
                logging.info("REVERSAL SNAPSHOT: %s", store.snapshot(db))
            else:
                path = args.data / "history.sqlite"
                if not path.exists():
                    parser.error(f"{path} not found and DATABASE_URL is unset")
                db = connect(path)
            try:
                for offset in offsets:
                    result = analyse(db, offset, args.gap, store)
                    result["generated_at"] = datetime.now(timezone.utc).isoformat()
                    print(report(result), flush=True)
                    if args.json:
                        print(json.dumps(result, separators=(",", ":"), default=str), flush=True)
            finally:
                db.close()
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    main()
