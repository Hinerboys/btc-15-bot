"""Walk-forward backtest of short-horizon, long-only BTC spot strategies under Robinhood-style round-trip costs.

Usage: python research/backtest.py CANDLES.parquet OUT_DIR

Signals use only data up to the close of a 5-minute bar; entries and exits fill at the next bar's open.
One position at a time, fully invested, no leverage, no shorting (Robinhood spot can't short).
Parameters are chosen on each 6-month training window and applied unchanged to the following 3-month test window.
"""
import itertools
import json
import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

BAR = "5min"
BARS_PER_HOUR = 12
# Round-trip costs as a fraction of notional (see report for sources).
COSTS = {
    "gross (0%)": 0.0,
    "lowest tier (0.08%)": 0.0008,  # v2 exchange routing, $25M+ tier: 0.03% taker/side + ~0.01% spread/slippage/side
    "best case (0.22%)": 0.0022,   # v2 exchange routing, $1M-$5M tier: 0.10% taker/side + ~0.01% half-spread/side
    "realistic (0.55%)": 0.0055,   # v2 exchange routing, $50K-$250K tier: 0.25% taker/side + ~0.02% spread/slippage
    "pessimistic (2.0%)": 0.020,   # market-maker routing / v1 API or tier-1 taker: ~0.96%/side + slippage
}
TRAIN_MONTHS, TEST_MONTHS, MIN_TRAIN_TRADES = 6, 3, 20


def load_bars(path):
    m = pd.read_parquet(path).set_index("time").sort_index()
    bars = m.resample(BAR, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    return bars


def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


# --- strategies: each returns (entry_signal_bool, exit_signal_bool_or_None, max_hold_bars) -----------------------
def breakout(b, lookback, hold):
    prior_high = b["high"].shift(1).rolling(lookback).max()
    return (b["close"] > prior_high).values, None, hold


def momentum(b, lookback, k, hold):
    r = np.log(b["close"]).diff()
    vol = r.rolling(288).std() * np.sqrt(lookback)  # 1-day vol scaled to the lookback
    past = np.log(b["close"]).diff(lookback)
    return (past > k * vol).values, None, hold


def zscore_rev(b, n, z0, hold):
    sma = b["close"].rolling(n).mean()
    sd = b["close"].rolling(n).std()
    z = (b["close"] - sma) / sd
    return (z < -z0).values, (z >= 0).values, hold


def rsi_rev(b, level, hold):
    r = rsi(b["close"])
    return (r < level).values, (r >= 50).values, hold


def time_of_day(b, hour, hold_h):
    # Signal on the bar that closes at hour:00 UTC, so the entry fills at hour:00.
    end = b.index + pd.Timedelta(BAR)
    sig = (end.hour == hour) & (end.minute == 0)
    return np.asarray(sig), None, hold_h * BARS_PER_HOUR


STRATEGIES = {
    "Breakout (N-bar high)": (breakout, {"lookback": [12, 48, 96, 288], "hold": [6, 12, 48]}),
    "Momentum (vol-scaled)": (momentum, {"lookback": [6, 12, 48], "k": [0.5, 1.0, 1.5], "hold": [6, 12, 48]}),
    "Mean reversion (z-score)": (zscore_rev, {"n": [24, 48, 96], "z0": [2.0, 2.5, 3.0], "hold": [12, 48]}),
    "Mean reversion (RSI-14)": (rsi_rev, {"level": [15, 20, 25, 30], "hold": [12, 48]}),
    "Time of day (UTC hour)": (time_of_day, {"hour": list(range(24)), "hold_h": [1, 2, 4]}),
}


def simulate(b_open, entry, exit_, hold, lo, hi):
    """Trades whose signal bar is in [lo, hi). Returns list of (entry_idx, exit_idx, gross_return)."""
    n = len(b_open)
    sig_idx = np.flatnonzero(entry[lo:hi]) + lo
    ex_idx = np.flatnonzero(exit_) if exit_ is not None else None
    trades, free = [], lo
    k = 0
    while k < len(sig_idx):
        i = sig_idx[k]
        if i < free:
            k = np.searchsorted(sig_idx, free)
            continue
        e_in = i + 1
        e_out = i + 1 + hold
        if ex_idx is not None:
            j = np.searchsorted(ex_idx, i + 1)
            if j < len(ex_idx) and ex_idx[j] + 1 < e_out:
                e_out = ex_idx[j] + 1
        e_out = min(e_out, hi, n - 1)  # force-close at the end of the window
        if e_in >= e_out:
            break
        trades.append((e_in, e_out, b_open[e_out] / b_open[e_in] - 1))
        free = e_out
        k += 1
    return trades


def net(gross, cost):
    return (1 + gross) * (1 - cost / 2) / (1 + cost / 2) - 1


def stats(rets):
    rets = np.asarray(rets, dtype=float)
    if len(rets) == 0:
        return {"trades": 0, "win_pct": np.nan, "avg_net_pct": np.nan, "total_pct": 0.0, "max_dd_pct": 0.0}
    eq = np.cumprod(1 + rets)
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return {"trades": int(len(rets)), "win_pct": float((rets > 0).mean() * 100), "avg_net_pct": float(rets.mean() * 100),
            "total_pct": float((eq[-1] - 1) * 100), "max_dd_pct": float(((eq / peak) - 1).min() * 100)}


def main(path, out):
    os.makedirs(out, exist_ok=True)
    b = load_bars(path)
    idx, op = b.index, b["open"].values
    print("bars", len(b), idx[0], idx[-1])
    start = idx[0].normalize()
    windows = []
    t = start
    while True:
        tr0, tr1 = t, t + pd.DateOffset(months=TRAIN_MONTHS)
        te1 = tr1 + pd.DateOffset(months=TEST_MONTHS)
        if tr1 >= idx[-1]:
            break
        windows.append((tr0, tr1, min(te1, idx[-1] + pd.Timedelta(BAR))))
        t = t + pd.DateOffset(months=TEST_MONTHS)
    pos = lambda ts: int(np.searchsorted(idx, ts))

    # Precompute signals for every parameter set.
    cache = {}
    for name, (fn, grid) in STRATEGIES.items():
        for combo in itertools.product(*grid.values()):
            params = dict(zip(grid.keys(), combo))
            cache[(name, combo)] = (params, fn(b, **params))

    results, curves, chosen, gross_full = {}, {}, {}, {}
    # Full-period gross trade returns for every parameter set (in-sample, for context only).
    for (name, combo), (params, (en, ex, hold)) in cache.items():
        tr = simulate(op, en, ex, hold, 0, len(b) - 1)
        g = np.array([x[2] for x in tr])
        gross_full[(name, combo)] = (params, len(g), float(g.mean() * 100) if len(g) else np.nan)

    for cname, cost in COSTS.items():
        for name, (fn, grid) in STRATEGIES.items():
            test_trades, picks = [], []
            for tr0, tr1, te1 in windows:
                best, best_score = None, -np.inf
                for combo in itertools.product(*grid.values()):
                    params, (en, ex, hold) = cache[(name, combo)]
                    tr = simulate(op, en, ex, hold, pos(tr0), pos(tr1))
                    if len(tr) < MIN_TRAIN_TRADES:
                        continue
                    score = np.log1p([net(x[2], cost) for x in tr]).sum()
                    if score > best_score:
                        best, best_score = combo, score
                if best is None:
                    continue
                params, (en, ex, hold) = cache[(name, best)]
                tr = simulate(op, en, ex, hold, pos(tr1), pos(te1))
                picks.append({"train": f"{tr0:%Y-%m}..{tr1:%Y-%m}", "test": f"{tr1:%Y-%m}..{te1:%Y-%m}", **params,
                              **{k: round(v, 3) if isinstance(v, float) else v
                                 for k, v in stats([net(x[2], cost) for x in tr]).items()}})
                test_trades.extend(tr)
            rets = [net(x[2], cost) for x in test_trades]
            s = stats(rets)
            s["avg_gross_pct"] = float(np.mean([x[2] for x in test_trades]) * 100) if test_trades else np.nan
            s["windows_positive"] = sum(p["total_pct"] > 0 for p in picks)
            s["windows"] = len(picks)
            results[(cname, name)] = s
            chosen[(cname, name)] = picks
            curves[(cname, name)] = ([idx[x[1]] for x in test_trades], np.cumprod(1 + np.array(rets)) if rets else [])

        # Buy-and-hold over the same out-of-sample span: one round trip.
        t0, t1 = pos(windows[0][1]), len(b) - 1
        g = op[t1] / op[t0] - 1
        s = stats([net(g, cost)])
        s["avg_gross_pct"] = g * 100
        s["windows_positive"], s["windows"] = None, None
        results[(cname, "Buy and hold")] = s
        curves[(cname, "Buy and hold")] = (list(idx[t0:t1 + 1:288]),
                                           op[t0:t1 + 1:288] / op[t0] * (1 - cost / 2) / (1 + cost / 2))

    # Simple fixed holdout as a second check: tune on the first 12 months, test on the rest.
    split = idx[0].normalize() + pd.DateOffset(months=12)
    holdout = {}
    for cname, cost in COSTS.items():
        for name, (fn, grid) in STRATEGIES.items():
            best, best_score = None, -np.inf
            for combo in itertools.product(*grid.values()):
                params, (en, ex, hold) = cache[(name, combo)]
                tr = simulate(op, en, ex, hold, 0, pos(split))
                if len(tr) < MIN_TRAIN_TRADES:
                    continue
                score = np.log1p([net(x[2], cost) for x in tr]).sum()
                if score > best_score:
                    best, best_score = combo, score
            params, (en, ex, hold) = cache[(name, best)]
            tr_in = simulate(op, en, ex, hold, 0, pos(split))
            tr_out = simulate(op, en, ex, hold, pos(split), len(b) - 1)
            holdout[(cname, name)] = {"params": params,
                                      "train": stats([net(x[2], cost) for x in tr_in]),
                                      "test": stats([net(x[2], cost) for x in tr_out])}

    # --- outputs ---------------------------------------------------------------------------------------------
    rows = [{"cost": c, "strategy": s, **v} for (c, s), v in results.items()]
    df = pd.DataFrame(rows)
    df.to_csv(os.path.join(out, "walkforward_results.csv"), index=False)
    hrows = [{"cost": c, "strategy": s, "params": json.dumps(v["params"]),
              **{"train_" + k: x for k, x in v["train"].items()}, **{"test_" + k: x for k, x in v["test"].items()}}
             for (c, s), v in holdout.items()]
    pd.DataFrame(hrows).to_csv(os.path.join(out, "holdout_results.csv"), index=False)
    prow = [{"cost": c, "strategy": s, **p} for (c, s), ps in chosen.items() for p in ps]
    pd.DataFrame(prow).to_csv(os.path.join(out, "walkforward_windows.csv"), index=False)
    grows = [{"strategy": n, "params": json.dumps(p), "trades": t, "avg_gross_pct": a}
             for (n, _), (p, t, a) in gross_full.items()]
    gdf = pd.DataFrame(grows).sort_values("avg_gross_pct", ascending=False)
    gdf.to_csv(os.path.join(out, "all_params_gross_insample.csv"), index=False)

    fig, axes = plt.subplots(3, 2, figsize=(14, 12), sharex=True)
    axes.flat[-1].axis("off")
    for ax, cname in zip(axes.flat, COSTS):
        for name in list(STRATEGIES) + ["Buy and hold"]:
            x, y = curves[(cname, name)]
            if len(y):
                ax.plot(x, (np.asarray(y) - 1) * 100, label=name, lw=1.6 if name == "Buy and hold" else 1,
                        color="black" if name == "Buy and hold" else None)
        ax.axhline(0, color="grey", lw=0.5)
        ax.set_title(f"Walk-forward out-of-sample equity, cost {cname}")
        ax.set_ylabel("Cumulative return %")
    axes.flat[0].legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "equity_curves.png"), dpi=110)

    fig, ax = plt.subplots(figsize=(10, 5))
    names = list(STRATEGIES)
    g = [results[("gross (0%)", n)]["avg_gross_pct"] for n in names]
    ax.barh(names, g, color="steelblue", label="Avg gross return per trade (out of sample)")
    for cname, cost in COSTS.items():
        if cost:
            ax.axvline(cost * 100, ls="--", lw=1, label=f"Round-trip cost: {cname}",
                       color={0.0008: "teal", 0.0022: "green", 0.0055: "orange", 0.02: "red"}[cost])
    ax.axvline(0, color="black", lw=0.5)
    ax.set_xlabel("% per trade")
    ax.set_title("Out-of-sample gross edge per trade vs Robinhood round-trip cost")
    ax.legend(fontsize=8, loc="lower right")
    fig.tight_layout()
    fig.savefig(os.path.join(out, "edge_vs_cost.png"), dpi=110)

    pd.set_option("display.width", 200)
    print(df.round(3).to_string(index=False))
    print(pd.DataFrame(hrows).drop(columns=["train_max_dd_pct"]).round(3).to_string(index=False))
    print(gdf.head(15).round(4).to_string(index=False))


if __name__ == "__main__":
    main(*sys.argv[1:3])
