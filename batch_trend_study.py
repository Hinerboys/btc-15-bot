"""Batch trend study (read-only): 1h trend with 3h/4h agreement, position in the 24h/48h high-low range, and both.

Reuses trend_study.py's data and trade construction (Early / Late 80 / Sniper; year-long proxies plus actual-price
paper entries since Dec 24/28). Definitions are fixed before looking at outcomes:
  * Trend direction over h (1h, 3h, 4h): sign of the Coinbase 1-minute close change over h, at the decision time
    (Early +60 s, Late 80 4:00 left, Sniper 1:00 left).
  * Aligned: 1h, 3h and 4h all point the same way. Mixed: 1h disagrees with 3h or 4h.
  * Trade vs 1h: "with" when the side bought is the 1h direction (YES in a 1h rise, NO in a 1h fall).
  * Range position over 24h / 48h: (close - low) / (high - low) of 1-minute candles. Seen from the trade side:
    pos_side = pos for YES, 1 - pos for NO, so pos_side >= 0.8 means "already near the extreme we're betting toward"
    and <= 0.2 means "betting away from the nearby extreme" (a reversal off the high/low). 0.9 / 0.1 also reported.
  * Source "best": the actual-price paper entry where one exists for that market and strategy, else the proxy.
Run: python batch_trend_study.py --output <dir> --paper-code <this folder>
"""
import argparse
import json
import math
import pickle
import sys
import winreg
from datetime import timedelta, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import psycopg2

import trend_study as ts

PST = timezone(timedelta(hours=-8), "PST")
ts.HORIZONS.update({"3h": 180, "48h": 2880})
OFFSET = {"Early": 60, "Late 80": 660, "Sniper": 840}
STRATS = ("Early", "Late 80", "Sniper")


def load_all(out, paper_code):
    cache = out / "batch-cache.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    sys.path.insert(0, str(paper_code))
    from btc_strategy_study import public_candles
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        conn = psycopg2.connect(winreg.QueryValueEx(k, "BTC_DB_URL")[0], connect_timeout=10)
    try:
        conn.set_session(readonly=True)
        markets, quotes, candles, paper, late_price, fails = ts.load(conn, public_candles)
    finally:
        conn.close()
    data = (markets, quotes, candles, paper, late_price, fails)
    cache.write_bytes(pickle.dumps(data))
    return data


def summ(g, base=None):
    n = len(g)
    if not n:
        return dict(n=0)
    w = int(g.won.sum())
    lo, hi = ts.wilson(w, n)
    d = dict(n=n, win=round(100 * w / n, 1), lo=round(lo, 1), hi=round(hi, 1), per=round(g.net.mean(), 2),
             total=int(g.net.sum()))
    for half in ("first", "second"):
        y = g[g.half == half]
        d[f"{half}_n"], d[f"{half}_per"] = len(y), (round(y.net.mean(), 2) if len(y) else None)
    if base is not None:
        months = g.groupby("month").net.mean()
        bm = base.groupby("month").net.mean()
        both = months.index.intersection(bm.index)
        big = [m for m in both if (g.month == m).sum() >= 10]
        d["months"] = len(big)
        d["months_better"] = int(sum(months[m] > bm[m] for m in big))
    return d


def features(trades, S):
    trades = trades.copy()
    trades["ts"] = trades.open.astype(int) + trades.strategy.map(OFFSET)
    for name, minutes in (("24h", 1440), ("48h", 2880)):
        trades[f"pos_{name}"] = [S.range_pos(int(t), minutes) for t in trades.ts]
        p = trades[f"pos_{name}"].astype(float)
        trades[f"side_{name}"] = np.where(trades.side == "yes", p, 1 - p)
    up1 = trades.r_1h > 0
    trades["with1h"] = np.where(trades.r_1h.isna() | (trades.r_1h == 0), "n/a",
                                np.where((trades.side == "yes") == up1, "with", "against"))
    s1, s3, s4 = (np.sign(trades[f"r_{h}"]) for h in ("1h", "3h", "4h"))
    trades["agree"] = np.where(s1.isna() | s3.isna() | s4.isna(), "n/a",
                               np.where((s1 == s3) & (s1 == s4) & (s1 != 0), "aligned", "mixed"))
    trades["month"] = pd.to_datetime(trades.open, unit="s", utc=True).dt.tz_convert(PST).dt.strftime("%Y-%m")
    return trades


def best_source(trades):
    actual = trades[trades.source == "actual"]
    have = set(zip(actual.ticker, actual.strategy))
    proxy = trades[(trades.source == "proxy") & ~pd.Series(list(zip(trades.ticker, trades.strategy)),
                                                           index=trades.index).isin(have)]
    best = pd.concat([proxy, actual]).assign(source="best")
    return best


def add_halves(df):
    df = df.copy()
    df["half"] = ""
    for key, g in df.groupby(["strategy", "source"]):
        mid = g.open.median()
        df.loc[g.index, "half"] = np.where(g.open < mid, "first", "second")
    return df


def pos_bucket(x, lo=.2, hi=.8):
    return np.where(pd.isna(x), "n/a", np.where(x >= hi, "near extreme bet toward",
                                                np.where(x <= lo, "near extreme bet away", "middle")))


def tables(df):
    rows = []
    for (strategy, source), g in df.groupby(["strategy", "source"]):
        base = g
        def add(test, cell, x):
            rows.append(dict(strategy=strategy, source=source, test=test, cell=cell, **summ(x, base)))
        add("0 baseline", "all trades", g)
        # 1. 1h with 3h/4h agreement
        for w in ("with", "against"):
            add("1 trend agreement", f"{w} 1h (any 3h/4h)", g[g.with1h == w])
            add("1 trend agreement", f"{w} 1h, 3h+4h agree", g[(g.with1h == w) & (g.agree == "aligned")])
            add("1 trend agreement", f"{w} 1h, 3h/4h disagree", g[(g.with1h == w) & (g.agree == "mixed")])
        add("1 trend agreement", "no 1h trend data", g[g.with1h == "n/a"])
        # 2. position in 24h/48h range x with/against 1h
        for rng in ("24h", "48h"):
            for lo, hi in ((.2, .8), (.1, .9)):
                b = pos_bucket(g[f"side_{rng}"], lo, hi)
                tag = f"{rng} {int(lo * 100)}/{int(hi * 100)}"
                for bucket in ("near extreme bet toward", "middle", "near extreme bet away"):
                    add("2 range position", f"{tag}: {bucket}", g[b == bucket])
                    for w in ("with", "against"):
                        add("2 range position", f"{tag}: {bucket}, {w} 1h", g[(b == bucket) & (g.with1h == w)])
        # 3. combined: aligned + with 1h + near a 24h or 48h extreme (20%)
        al = (g.agree == "aligned") & (g.with1h == "with")
        for rng in ("24h", "48h"):
            b = pos_bucket(g[f"side_{rng}"])
            add("3 combined", f"aligned with 1h + {rng} near extreme bet toward", g[al & (b == "near extreme bet toward")])
            add("3 combined", f"aligned with 1h + {rng} near extreme bet away", g[al & (b == "near extreme bet away")])
            add("3 combined", f"aligned with 1h + {rng} middle", g[al & (b == "middle")])
            alag = (g.agree == "aligned") & (g.with1h == "against")
            add("3 combined", f"aligned AGAINST 1h + {rng} near extreme bet away",
                g[alag & (b == "near extreme bet away")])
            add("3 combined", f"aligned AGAINST 1h + {rng} near extreme bet toward",
                g[alag & (b == "near extreme bet toward")])
    return pd.DataFrame(rows)


def direction_rule(markets, quotes, S):
    """Part 4: as an Early direction rule at +60 s, on every market with a Kalshi +60 s quote."""
    rows = []
    for t, m in markets.items():
        op, res, strike = int(m["open"]), m["result"], m["strike"]
        q = quotes.get(t)
        spot = S.spot(op + 60)
        reg = S.regime(op + 60)
        if not (q and spot and strike and all(h in reg for h in ("1h", "3h", "4h"))):
            continue
        (ask, _, _), (bid, _, _) = q
        if not (ask and bid and 0 < bid < ask < 1):
            continue
        s = [np.sign(reg[h][0]) for h in ("1h", "3h", "4h")]
        aligned = s[0] != 0 and s[0] == s[1] == s[2]
        trend_side = ("yes" if s[0] > 0 else "no") if s[0] != 0 else None
        pos = S.range_pos(op + 60, 1440)
        gap = spot - strike
        gap_side = ("yes" if gap > 0 else "no") if abs(gap) >= 35 else None
        rows.append(dict(ticker=t, open=op, result=res, aligned=aligned, trend_side=trend_side, pos24=pos,
                         gap_side=gap_side, yes_ask=ask, no_ask=round(1 - bid, 2)))
    d = pd.DataFrame(rows)
    d["month"] = pd.to_datetime(d.open, unit="s", utc=True).dt.tz_convert(PST).dt.strftime("%Y-%m")
    d["half"] = np.where(d.open < d.open.median(), "first", "second")

    def score(mask, side_col_or_fn, name):
        x = d[mask].copy()
        side = side_col_or_fn(x) if callable(side_col_or_fn) else x[side_col_or_fn]
        x = x.assign(side=side).dropna(subset=["side"])
        x["won"] = (x.side == x.result).astype(int)
        x["price"] = np.where(x.side == "yes", x.yes_ask, x.no_ask)
        x = x[(x.price >= .05) & (x.price <= .95)]
        x["net"] = [ts.net(w, p) for w, p in zip(x.won, x.price)]
        out = dict(rule=name, n=len(x), win=round(100 * x.won.mean(), 1) if len(x) else None,
                   per=round(x.net.mean(), 2) if len(x) else None)
        for half in ("first", "second"):
            y = x[x.half == half]
            out[f"{half}_win"], out[f"{half}_per"] = (round(100 * y.won.mean(), 1) if len(y) else None,
                                                       round(y.net.mean(), 2) if len(y) else None)
        mw = x.groupby("month").won.mean()
        out["months_over_50"] = f"{int((mw > .5).sum())}/{len(mw)}"
        return out

    flip = lambda x: x.trend_side.map({"yes": "no", "no": "yes"})
    near_hi = lambda x: ((x.trend_side == "yes") & (x.pos24 >= .8)) | ((x.trend_side == "no") & (x.pos24 <= .2))
    out = [
        score(d.trend_side.notna(), "trend_side", "bet with 1h (alone)"),
        score(d.aligned, "trend_side", "bet with 1h when 3h+4h agree"),
        score(d.trend_side.notna() & ~d.aligned, "trend_side", "bet with 1h when 3h/4h disagree"),
        score(d.aligned & near_hi(d), "trend_side", "aligned, near 24h extreme in trend direction: bet with"),
        score(d.aligned & near_hi(d), flip, "aligned, near 24h extreme in trend direction: bet reversal"),
        score(d.aligned & ~near_hi(d), "trend_side", "aligned, not near that extreme: bet with"),
        score(d.gap_side.notna(), "gap_side", "gap rule $35 (spot side), any price"),
        score(d.gap_side.notna() & d.aligned, "gap_side", "gap rule on markets where aligned signal also fires"),
        score(d.gap_side.notna() & d.aligned, "trend_side", "aligned signal on those same markets"),
        score(d.gap_side.notna() & d.aligned & (d.gap_side == d.trend_side), "gap_side",
              "gap rule when it agrees with aligned signal"),
        score(d.gap_side.notna() & d.aligned & (d.gap_side != d.trend_side), "gap_side",
              "gap rule when it disagrees with aligned signal"),
    ]
    return pd.DataFrame(out), d


def charts(tab, out):
    paths = []
    # 1: trend agreement, best source
    t = tab[(tab.source == "best") & (tab.test == "1 trend agreement") & (tab.cell != "no 1h trend data")]
    cells = ["with 1h, 3h+4h agree", "with 1h, 3h/4h disagree", "against 1h, 3h+4h agree", "against 1h, 3h/4h disagree"]
    fig, ax = plt.subplots(figsize=(9, 4.5))
    wdt = .2
    for i, c in enumerate(cells):
        vals = [t[(t.strategy == s) & (t.cell == c)].per.iloc[0] if len(t[(t.strategy == s) & (t.cell == c)]) else 0
                for s in STRATS]
        base = [tab[(tab.source == "best") & (tab.strategy == s) & (tab.test == "0 baseline")].per.iloc[0]
                for s in STRATS]
        ax.bar(np.arange(3) + (i - 1.5) * wdt, np.array(vals) - np.array(base), wdt, label=c)
    ax.axhline(0, color="k", lw=.8)
    ax.set_xticks(range(3), STRATS)
    ax.set_ylabel("¢ per contract vs strategy average")
    ax.set_title("1h trend, with or without 3h/4h agreement (vs each strategy's average)")
    ax.legend(fontsize=8)
    fig.tight_layout()
    p = out / "chart1-trend-agreement.png"
    fig.savefig(p, dpi=130)
    plt.close(fig)
    paths.append(p)
    # 2: range position x with/against 1h heatmap, 24h 20/80, best source
    fig, axes = plt.subplots(1, 3, figsize=(12, 3.8))
    fig.subplots_adjust(wspace=.08)
    for ax, s in zip(axes, STRATS):
        base = tab[(tab.source == "best") & (tab.strategy == s) & (tab.test == "0 baseline")].per.iloc[0]
        grid = np.full((2, 3), np.nan)
        ns = np.zeros((2, 3), int)
        for i, w in enumerate(("with", "against")):
            for j, b in enumerate(("near extreme bet away", "middle", "near extreme bet toward")):
                r = tab[(tab.source == "best") & (tab.strategy == s) & (tab.cell == f"24h 20/80: {b}, {w} 1h")]
                if len(r) and r.n.iloc[0]:
                    grid[i, j], ns[i, j] = r.per.iloc[0] - base, r.n.iloc[0]
        im = ax.imshow(grid, cmap="RdYlGn", vmin=-8, vmax=8)
        for i in range(2):
            for j in range(3):
                if np.isfinite(grid[i, j]):
                    ax.text(j, i, f"{grid[i, j]:+.1f}\nn={ns[i, j]}", ha="center", va="center", fontsize=8)
        ax.set_xticks(range(3), ["away from\nnear extreme", "middle", "toward\nnear extreme"], fontsize=8)
        ax.set_yticks(range(2), ["with 1h", "against 1h"] if s == STRATS[0] else ["", ""])
        ax.set_title(s)
    fig.suptitle("Position in the 24h range (top/bottom 20%) × 1h trend: ¢ vs strategy average")
    fig.colorbar(im, ax=axes, shrink=.8)
    p = out / "chart2-range-position.png"
    fig.savefig(p, dpi=130, bbox_inches="tight")
    plt.close(fig)
    paths.append(p)
    return paths


def chart3(direction, out):
    d = direction.set_index("rule")
    keep = ["bet with 1h (alone)", "bet with 1h when 3h+4h agree", "bet with 1h when 3h/4h disagree",
            "aligned, near 24h extreme in trend direction: bet with",
            "aligned, near 24h extreme in trend direction: bet reversal", "gap rule $35 (spot side), any price",
            "gap rule on markets where aligned signal also fires", "aligned signal on those same markets"]
    short = ["1h alone", "1h + 3h/4h agree", "1h, 3h/4h disagree", "agree + near extreme: with",
             "agree + near extreme: reversal", "gap rule ($35)", "gap rule (both fire)", "trend signal (both fire)"]
    fig, ax = plt.subplots(figsize=(9, 4.5))
    vals = [d.loc[k, "win"] for k in keep]
    ax.barh(range(len(keep)), vals, color=["#8aa" if "gap" not in s else "#2a7" for s in short])
    for i, (v, k) in enumerate(zip(vals, keep)):
        ax.text(v + .3, i, f"{v:.1f}%  (n={d.loc[k, 'n']:,})", va="center", fontsize=8)
    ax.axvline(50, color="k", lw=.8)
    ax.set_yticks(range(len(keep)), short)
    ax.invert_yaxis()
    ax.set_xlim(40, 100)
    ax.set_xlabel("% of markets where the chosen side won (Early, +60 s)")
    ax.set_title("As an Early direction rule: trend signals vs the $35 gap rule")
    fig.tight_layout()
    p = out / "chart3-direction-rule.png"
    fig.savefig(p, dpi=130)
    plt.close(fig)
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--paper-code", type=Path, required=True)
    a = ap.parse_args()
    out = a.output
    out.mkdir(parents=True, exist_ok=True)
    markets, quotes, candles, paper, late_price, fails = load_all(out, a.paper_code)
    S = ts.Series(candles)
    trades, _ = ts.build(markets, quotes, S, paper, late_price)
    trades = features(trades, S)
    df = add_halves(pd.concat([trades, best_source(trades)], ignore_index=True))
    tab = tables(df)
    tab.to_csv(out / "batch-tables.csv", index=False)
    direction, d = direction_rule(markets, quotes, S)
    direction.to_csv(out / "batch-direction.csv", index=False)
    charts(tab, out)
    chart3(direction, out)
    cov = dict(candle_failures=fails, trades={f"{s}|{src}": int(n) for (s, src), n in
                                              df.groupby(["strategy", "source"]).size().items()},
               first_pst=str(pd.Timestamp(df.open.min(), unit="s", tz=PST)),
               last_pst=str(pd.Timestamp(df.open.max(), unit="s", tz=PST)),
               direction_markets=len(d), cells_tested=int((tab.test != "0 baseline").sum()))
    (out / "batch-coverage.json").write_text(json.dumps(cov, indent=1))
    print(json.dumps(cov, indent=1))


if __name__ == "__main__":
    main()
