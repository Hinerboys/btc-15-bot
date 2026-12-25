"""Nested chronological selection of weighted-sum and regime-switching strategies."""
import argparse
import csv
import hashlib
import json
import logging
import math
import random
import time
from collections import defaultdict
from pathlib import Path

from research.features import FEATURES, SPOT_STRIKE_DOLLARS_PER_SCORE

# Strict dollar gaps $25, $35, $50, $62.50 and $65 (score = gap / $25).
SPOT_THRESHOLD_SCORES = (1, 1.4, 2, 2.5, 2.6)


def read_rows(file):
    with Path(file).open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    numeric = FEATURES + ["open_ts", "close_ts", "decision_ts", "settlement_ts", "eligible",
                          "yes_ask", "no_ask", "spot", "strike"]
    for row in rows:
        for key in numeric:
            row[key] = float(row[key]) if row.get(key) not in ("", None) else None
    return sorted(rows, key=lambda r: (r["open_ts"], r["ticker"]))


def fee(price, contracts=1):
    """Exact order-level taker ceiling, allocated per contract (dollars)."""
    return math.ceil(round(.07 * contracts * price * (1-price) * 100, 10)) / 100 / contracts


def wilson(wins, count):
    if not count:
        return None
    z = 1.95996398454
    p = wins/count
    denominator = 1 + z*z/count
    middle = (p + z*z/(2*count))/denominator
    radius = z*math.sqrt(p*(1-p)/count + z*z/(4*count*count))/denominator
    return [middle-radius, middle+radius]


def vector(row):
    return [row[name] for name in FEATURES]


def dot(weights, values):
    return sum(w*v for w, v in zip(weights, values))


def direction(score, threshold):
    return (1 if score > 0 else -1) if abs(score) > threshold else 0


def weight_sets(trials, seed):
    rng = random.Random(seed)
    # Include understandable fixed prior-art candidates before random search.
    for name, sign in (("spot_strike", 1), ("momentum_60", 1), ("range_position_60", -1)):
        yield [sign if f == name else 0 for f in FEATURES]
    for _ in range(trials):
        weights = [rng.choice((-2, -1, 0, 0, 0, 1, 2)) for _ in FEATURES]
        norm = math.sqrt(sum(w*w for w in weights))
        if norm:
            yield [w/norm for w in weights]


def fit(train, trials, seed, min_trades, contracts):
    """Train earlier, select solely on a later INTERNAL validation block."""
    if len(train) < 2*min_trades:
        return None
    split_ts = train[int(len(train)*.75)]["decision_ts"]
    # Do not use labels not yet published when this internal validation starts.
    earlier = [r for r in train if r["decision_ts"] < split_ts
               and r["settlement_ts"] is not None and r["settlement_ts"] <= split_ts]
    validation = [r for r in train if r["decision_ts"] >= split_ts]
    if len(earlier) < min_trades or len(validation) < min_trades:
        return None
    best = None
    best_key = None
    thresholds = (0, .25, .5, .75, 1, 1.5, 2, 3)
    x_train, x_valid = [vector(r) for r in earlier], [vector(r) for r in validation]
    y_train = [1 if r["result"] == "yes" else -1 for r in earlier]
    y_valid = [1 if r["result"] == "yes" else -1 for r in validation]
    started = time.monotonic()
    last_progress = started
    for candidate, weights in enumerate(weight_sets(trials, seed)):
        if time.monotonic()-last_progress >= 15:
            logging.debug("WEIGHT SEARCH PROGRESS: candidates=%s/%s training=%s elapsed=%.1fs",
                         candidate, trials+3, len(train), time.monotonic()-started)
            last_progress = time.monotonic()
        train_scores = [dot(weights, values) for values in x_train]
        valid_scores = [dot(weights, values) for values in x_valid]
        for threshold in thresholds:
            train_trades = [(direction(s, threshold), y)
                            for s, y in zip(train_scores, y_train) if abs(s) > threshold]
            valid_trades = [(direction(s, threshold), y)
                            for s, y in zip(valid_scores, y_valid) if abs(s) > threshold]
            if min(len(train_trades), len(valid_trades)) < min_trades:
                continue
            train_accuracy = sum(d == y for d, y in train_trades)/len(train_trades)
            accuracy = sum(d == y for d, y in valid_trades)/len(valid_trades)
            if train_accuracy <= .5 + fee(.5, contracts):
                continue
            # Penalize small selected samples using an accuracy lower confidence bound.
            lower = wilson(sum(d == y for d, y in valid_trades), len(valid_trades))[0]
            key = (lower - .5 - fee(.5, contracts), accuracy, len(valid_trades))
            if best_key is None or key > best_key:
                best_key = key
                best = {"weights": weights, "threshold": threshold,
                        "validation_trades": len(valid_trades),
                        "validation_accuracy": accuracy, "validation_lower95": lower,
                        "training_trades": len(train_trades)}
    return best


def predict(model, row):
    return direction(dot(model["weights"], vector(row)), model["threshold"]) if model else 0


def metrics(records, denominator, contracts=1):
    traded = [(r, d) for r, d in records if d]
    wins = sum((r["result"] == "yes") == (d == 1) for r, d in traded)
    actual = []
    quote_sides = {"yes": 0, "no": 0}
    day_profit = defaultdict(list)
    for row, d in traded:
        won = (row["result"] == "yes") == (d == 1)
        day_profit[int(row["decision_ts"])//86400].append(int(won)-.5-fee(.5, contracts))
        price = row["yes_ask"] if d == 1 else row["no_ask"]
        if price is not None and math.isfinite(price) and 0 < price < 1:
            actual.append((int(won)-price-fee(price, contracts), int(won)-price, price, won))
            quote_sides["yes" if d == 1 else "no"] += 1
    bootstrap = []
    days = [(sum(values), len(values)) for values in day_profit.values()]
    if len(days) >= 5:
        rng = random.Random(917)
        for _ in range(500):
            sample = [rng.choice(days) for _ in days]
            bootstrap.append(sum(day[0] for day in sample)/sum(day[1] for day in sample))
        bootstrap.sort()
    n = len(traded)
    accuracy = wins/n if n else None
    quoted_wins = sum(a[3] for a in actual)
    return {"markets": denominator, "trades": n, "coverage": n/denominator if denominator else 0,
            "accuracy": accuracy, "accuracy_wilson95": wilson(wins, n),
            "ev_50_taker": accuracy-.5-fee(.5, contracts) if n else None,
            "ev_50_maker_conditional": accuracy-.5 if n else None,
            "ev_50_day_bootstrap95": [bootstrap[12], bootstrap[487]] if bootstrap else None,
            "quoted_trades": len(actual), "quoted_trade_share": len(actual)/n if n else 0,
            "quoted_ev_taker": sum(a[0] for a in actual)/len(actual) if actual else None,
            "quoted_ev_maker_conditional": sum(a[1] for a in actual)/len(actual) if actual else None,
            "quoted_wins": quoted_wins,
            "quoted_accuracy": quoted_wins/len(actual) if actual else None,
            "quoted_accuracy_wilson95": wilson(quoted_wins, len(actual)),
            "quoted_gross_ev": sum(a[1] for a in actual)/len(actual) if actual else None,
            "quoted_mean_fee": sum(fee(a[2], contracts) for a in actual)/len(actual) if actual else None,
            "quoted_mean_price": sum(a[2] for a in actual)/len(actual) if actual else None,
            "quoted_min_price": min((a[2] for a in actual), default=None),
            "quoted_max_price": max((a[2] for a in actual), default=None),
            "quoted_yes_trades": quote_sides["yes"], "quoted_no_trades": quote_sides["no"]}


def fold_progress(fold, count):
    """True on the folds that complete each quarter, so INFO logs stay short."""
    return any(fold+1 == -(-count*q//4) for q in (1, 2, 3, 4))


def walk_forward(rows, train_days=30, test_days=7, trials=512, seed=15,
                 min_trades=40, contracts=1):
    if not rows:
        raise ValueError("Empty feature table")
    if train_days < 1 or test_days < 1 or trials < 0 or min_trades < 1 or contracts < 1:
        raise ValueError("Invalid evaluation configuration")
    start = rows[0]["decision_ts"]
    end = rows[-1]["decision_ts"] + 1
    first_test = start + train_days*86400
    if first_test >= end:
        raise ValueError(f"Need more than {train_days} days for out-of-sample evaluation")
    names = ["always_yes", "spot_vs_strike", "low_bullish_high_bearish",
             "weighted", "regime_weighted", "trend_chop_rule"]
    names += [f"spot_threshold_{threshold}" for threshold in SPOT_THRESHOLD_SCORES]
    records = {name: [] for name in names}
    fold_records = []
    folds = []
    total_test = 0
    eligible_test = 0
    started = time.monotonic()
    fold_count = len(range(int(first_test), int(end), test_days*86400))
    for fold, left in enumerate(range(int(first_test), int(end), test_days*86400)):
        right = left + test_days*86400
        # Expanding train: no current or future fold labels enter fit().
        train = [r for r in rows if r["eligible"] and r["decision_ts"] < left
                 and r["settlement_ts"] is not None and r["settlement_ts"] < left]
        test_all = [r for r in rows if left <= r["decision_ts"] < right]
        test = [r for r in test_all if r["eligible"]]
        total_test += len(test_all)
        eligible_test += len(test)
        logging.debug("WALK-FORWARD FOLD: %s/%s training=%s test=%s eligible_test=%s elapsed=%.1fs",
                      fold+1, fold_count, len(train), len(test_all), len(test), time.monotonic()-started)
        model = fit(train, trials, seed+fold, min_trades, contracts) if test else None
        regime_models = {}
        for regime in sorted({r["regime"] for r in train} if test else set()):
            subset = [r for r in train if r["regime"] == regime]
            fitted = fit(subset, trials, seed+fold, min_trades, contracts)
            if fitted:
                regime_models[regime] = fitted
            logging.debug("WALK-FORWARD REGIME: fold=%s/%s regime=%s training=%s fitted=%s",
                          fold+1, fold_count, regime, len(subset), fitted is not None)
        if fold_progress(fold, fold_count):
            logging.info("WALK-FORWARD PROGRESS: folds=%s/%s (%d%%) training=%s elapsed=%.1fs",
                         fold+1, fold_count, (fold+1)*100//fold_count, len(train),
                         time.monotonic()-started)
        folds.append({"start_ts": left, "end_ts": right, "training_markets": len(train),
                      "test_markets": len(test_all), "eligible_test": len(test),
                      "weighted": model, "regime_models": regime_models})
        local = {name: [] for name in names}
        for row in test:
            pos = row["range_position_60"]
            reversal = -1 if pos >= .6 else 1 if pos <= -.6 else 0
            predictions = {"always_yes": 1, "spot_vs_strike": direction(row["spot_strike"], .6),
                           "low_bullish_high_bearish": reversal,
                           "weighted": predict(model, row),
                           "regime_weighted": predict(regime_models.get(row["regime"], model), row),
                           "trend_chop_rule": direction(row["momentum_60"], .25)
                           if row["regime"].startswith("trend") else reversal}
            for threshold in SPOT_THRESHOLD_SCORES:
                predictions[f"spot_threshold_{threshold}"] = direction(row["spot_strike"], threshold)
            for name, d in predictions.items():
                local[name].append((row, d))
                records[name].append((row, d))
        fold_records.append({name: metrics(local[name], len(test_all), contracts) for name in names})
    summaries = {name: metrics(records[name], total_test, contracts) for name in names}
    regimes = {}
    test_rows = [r for r in rows if r["decision_ts"] >= first_test]
    for regime in sorted({r["regime"] for r in test_rows if r["eligible"]}):
        denominator = sum(r["regime"] == regime for r in test_rows)
        regimes[regime] = {name: metrics([(r, d) for r, d in records[name]
                                         if r["regime"] == regime], denominator, contracts)
                           for name in names}
    # This is an exploratory 75% check, not selection for live trading.
    subsets75 = {name: m for name, m in summaries.items()
                 if m["accuracy"] is not None and m["accuracy"] >= .75 and m["trades"] >= 100}
    confirmed75 = {name: m for name, m in subsets75.items()
                   if m["accuracy_wilson95"][0] >= .75}
    return {"configuration": {"train_days": train_days, "test_days": test_days, "trials": trials,
                               "seed": seed, "min_trades": min_trades, "contracts": contracts,
                               "thresholds": [0, .25, .5, .75, 1, 1.5, 2, 3],
                       "spot_threshold_gap_dollars": {
                           f"spot_threshold_{score}": score*SPOT_STRIKE_DOLLARS_PER_SCORE
                           for score in SPOT_THRESHOLD_SCORES},
                               "regime_fallback": "global weights; STAY if unavailable"},
            "total_markets": len(rows), "oos_markets": total_test,
            "eligible_oos_markets": eligible_test, "strategies": summaries,
            "folds": folds, "fold_metrics": fold_records, "regimes": regimes,
            "exploratory_75pct_subsets_min100": subsets75, "wilson_lower75pct_subsets": confirmed75,
            "warnings": [
                "Random search and many regimes create multiple-testing risk; CIs are not multiplicity-adjusted.",
                "OOS strategy comparisons are exploratory. Freeze one rule before any new untouched test.",
                "Wilson assumes independent markets; adjacent markets are dependent. EV also has a day-block CI.",
                "Coinbase completed candles are a delayed proxy, not BRTI or exact live spot.",
                "50c EV assumes fills. Maker EV conditions on fills and ignores adverse selection.",
                "Candle-close asks are observable historical snapshots, not executable guaranteed fills.",
                "Quoted EV uses only quote-covered trades, a potentially biased subset.",
                "Missing settlement timestamps exclude training labels and previous-result features.",
                "Historical strike is assumed known at open; archive metadata cannot prove publication time.",
                "Fixed regime cutoffs and feature scales are research hypotheses, not validated live rules."]}


def evaluate(data, **kwargs):
    data = Path(data)
    file = data / "features.csv"
    result = walk_forward(read_rows(file), **kwargs)
    result["feature_sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()
    (data / "evaluation.json").write_text(json.dumps(result, indent=2, allow_nan=False))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("research/data"))
    parser.add_argument("--train-days", type=int, default=30)
    parser.add_argument("--test-days", type=int, default=7)
    parser.add_argument("--trials", type=int, default=512)
    parser.add_argument("--min-trades", type=int, default=40)
    parser.add_argument("--seed", type=int, default=15)
    parser.add_argument("--contracts", type=int, default=1)
    args = vars(parser.parse_args())
    data = args.pop("data")
    result = evaluate(data, **args)
    print(json.dumps(result["strategies"], indent=2))


if __name__ == "__main__":
    main()
