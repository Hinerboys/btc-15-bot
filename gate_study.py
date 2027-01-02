"""Would Late entries do better if they were skipped whenever the Early skip filter fires for the market?

Read-only. The Early skip filter (streak 4, 3h range 20%, 1h trend $360, missing data = trade) is evaluated for
every market at +60 s for the side BTC is on at +60 s; if it fires, every Late entry in that market is skipped.
Run: PYTHONPATH=<shadow-wt> python gate_study.py --output <dir> --paper-code <shadow-wt>
"""
import argparse
import json
import sys
import winreg
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg2

import minute_study as ms_mod
from minute_study import PST, build, calm, fee, leader_rule, load, net, skip_filter, sniper_rule, wilson

PARTS = ("streak4", "range3h", "trend1h")
LATE_SINCE = pd.Timestamp("2026-12-29 03:30", tz="UTC").timestamp()


def gate_for(m, c, results_by_open):
    """(side at +60s, fired parts, early_locked_out, early_traded) for market m."""
    from research.paper import live_scan_arm
    i = m.near(60, 3)
    if i is None or m.leader(i) is None:
        return None, [], False, False
    side = m.leader(i)
    prev = [results_by_open.get(m.open - 900 * k) for k in range(1, 5)]
    fired = skip_filter(m, side, float(m.spot[i]), c, prev)
    arm = live_scan_arm(m.rows, 35, .69, .70, tuple(range(5, 61, 5)), 60)
    return side, fired, arm.get("skip_reason") == "locked_out", arm.get("simulated_entry") is not None


def summ(df, col):
    n = len(df)
    if not n:
        return dict(n=0)
    w = int(df.won.sum())
    lo, hi = wilson(w, n)
    return dict(n=n, win_pct=round(100 * w / n, 1), wilson=f"{lo:.0f}-{hi:.0f}",
                per=round(df[col].mean(), 2), total=round(df[col].sum(), 2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--paper-code", type=Path, required=True)
    a = ap.parse_args()
    sys.path.insert(0, str(a.paper_code))
    from btc_strategy_study import candles as build_candles, public_candles
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        conn = psycopg2.connect(winreg.QueryValueEx(k, "BTC_DB_URL")[0], connect_timeout=10)
    try:
        conn.set_session(readonly=True)
        markets, snaps, orders, hist = load(conn)
    finally:
        conn.close()
    ms = build(markets, snaps)
    first = int(min(m.open for m in ms)) - 4 * 3600
    ext, fails = public_candles(first // 60 * 60, int(max(m.open for m in ms)) + 900)
    c = build_candles([tuple(r) for r in hist] + ext)
    results_by_open = {float(op): res for _, op, res, _ in markets}
    by = {m.ticker: m for m in ms}
    gates = {m.ticker: gate_for(m, c, results_by_open) for m in ms if m.open >= LATE_SINCE - 86400}
    out = a.output
    out.mkdir(parents=True, exist_ok=True)

    # 1. live late trades
    live = []
    for t, kind, rule, d, pc, filled, pnl, created, outcome in orders:
        if kind == "opening" or float(created) < LATE_SINCE or t not in gates:
            continue
        side, fired, locked, early = gates[t]
        name = {"leader": "Late 80", "sniper": "Sniper", "leader70": "Late 70"}.get(rule, "Late (pre-label)")
        live.append(dict(ticker=t, rule=name, pst=str(pd.Timestamp(float(created), unit="s", tz=PST))[:16],
                         price_c=float(pc), contracts=float(filled), pnl=float(pnl), won=int(float(pnl) > 0),
                         per_contract_c=100 * float(pnl) / float(filled), fired=",".join(fired),
                         gate=bool(fired), early_locked_out=locked, gate60_side=side))
    live = pd.DataFrame(live)
    live.to_csv(out / "live-late-gated.csv", index=False)

    # 2. replay
    rules = {"Late 80 calm (80-90c, 5:00-2:00, 3-min < $53)": lambda m: leader_rule(m, .80, .90, cond=calm(180, 53)),
             "Sniper (|gap| < $20 at 1:00 left, 50-95c)": lambda m: sniper_rule(m)}
    rep = []
    for m in ms:
        if not m.late or m.ticker not in gates:
            continue
        side, fired, locked, early = gates[m.ticker]
        for name, f in rules.items():
            hit = f(m)
            if hit is None:
                continue
            i, s, p = hit
            rep.append(dict(ticker=m.ticker, rule=name, open=m.open, side=s, price=p, won=int(s == m.result),
                            net=net(s == m.result, p), fired=",".join(fired), gate=bool(fired),
                            early_locked_out=locked, same_side_as_60s=s == side,
                            **{p_: p_ in fired for p_ in PARTS}))
    rep = pd.DataFrame(rep)
    mid = np.median(rep.open.unique())
    rep["half"] = np.where(rep.open < mid, "first", "second")
    rep.to_csv(out / "replay-late-gated.csv", index=False)

    res = {"coverage": dict(markets_gated=len(gates), late_markets=int(sum(m.late for m in ms if m.ticker in gates)),
                            candle_failures=len(fails),
                            gate_fire_rate=round(float(np.mean([bool(g[1]) for g in gates.values()])), 3),
                            part_rate={p: round(float(np.mean([p in g[1] for g in gates.values()])), 3)
                                       for p in PARTS})}
    L = {}
    for rule, g in live.groupby("rule"):
        L[rule] = {"all": summ(g, "pnl"), "filter_fired": summ(g[g.gate], "pnl"),
                   "not_fired": summ(g[~g.gate], "pnl"),
                   "net_change_usd": round(-g[g.gate].pnl.sum(), 2),
                   "per_contract_change_c": round(-g[g.gate].per_contract_c.sum(), 1),
                   "lockout_variant": {"also_skip": summ(g[g.gate | g.early_locked_out], "pnl"),
                                       "net_change_usd": round(-g[g.gate | g.early_locked_out].pnl.sum(), 2)}}
    res["live"] = L
    res["live_losses"] = live[live.won == 0][["pst", "rule", "price_c", "contracts", "pnl", "fired",
                                             "early_locked_out"]].to_dict("records")
    R = {}
    for rule, g in rep.groupby("rule"):
        keep = g[~g.gate]
        r = {"no_gate": summ(g, "net"), "with_gate": summ(keep, "net"), "skipped": summ(g[g.gate], "net"),
             "halves": {h: {"no_gate": summ(g[g.half == h], "net"), "with_gate": summ(keep[keep.half == h], "net")}
                        for h in ("first", "second")},
             "parts_alone": {p: {"skipped": summ(g[g[p]], "net"), "kept": summ(g[~g[p]], "net")} for p in PARTS},
             "lockout_variant": {"kept": summ(g[~(g.gate | g.early_locked_out)], "net"),
                                 "lockout_only_skipped": summ(g[g.early_locked_out & ~g.gate], "net")},
             "gate_same_side": summ(g[g.gate & g.same_side_as_60s], "net"),
             "gate_other_side": summ(g[g.gate & ~g.same_side_as_60s], "net")}
        R[rule] = r
    res["replay"] = R
    (out / "gate-results.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
