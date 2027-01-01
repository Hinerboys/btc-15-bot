"""Read-only repricing of the 16 archived model-era strategies with raw Kalshi quotes.

Rebuilds research/features.py rows from research.market_history, candle_history and the
*raw* opening-quote candles (the stored yes_bid/yes_ask were divided by 100 twice), then
re-runs research/evaluate.py's walk-forward (30-day expanding train, 7-day unseen folds)
and the fixed rules from partial.py and the removed Mastermind score.
Run: python legacy_models_study.py --output <session files folder>
"""
import argparse
import json
import math
import winreg
from datetime import timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg2

PST = timezone(timedelta(hours=-8), "PST")
WINDOWS = (5, 10, 15, 30, 60, 240, 1440)
FEATURES = (["bias", "spot_strike"] + [f"momentum_{w}" for w in WINDOWS]
            + [f"range_position_{w}" for w in (30, 60, 240, 1440)]
            + ["volatility_60", "trend_efficiency", "previous_result", "share_10",
               "share_20", "share_50", "share_100", "reversal", "quote_edge",
               "hour_sin", "hour_cos", "weekday_sin", "weekday_cos"])
THRESHOLDS = (0, .25, .5, .75, 1, 1.5, 2, 3)
SPOT_THRESHOLD_SCORES = (1, 1.4, 2, 2.5, 2.6)
MODELS = (["always_yes", "spot_vs_strike", "low_bullish_high_bearish", "weighted",
           "regime_weighted", "trend_chop_rule", "mastermind"]
          + [f"spot_threshold_{s}" for s in SPOT_THRESHOLD_SCORES]
          + ["spot_gap_15", "spot_gap_25", "spot_gap_50", "spot_gap_minus_15"])
Z = 1.959963984540054


def fee_cents(p):
    return math.ceil(7 * p * (1 - p) - 1e-10)


def wilson(w, n):
    if not n:
        return np.nan, np.nan
    p = w / n
    d = 1 + Z * Z / n
    mid = (p + Z * Z / (2 * n)) / d
    r = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / d
    return 100 * (mid - r), 100 * (mid + r)


def raw_price(node):
    """research/backfill.py quote_price: decimal strings are dollars, integers are cents."""
    if not node:
        return np.nan
    if node.get("close_dollars") is not None:
        return float(node["close_dollars"])
    v = node.get("close")
    if v is None:
        return np.nan
    if isinstance(v, str):
        return float(v) if "." in v else float(v) / 100
    return float(v) if isinstance(v, float) and not v.is_integer() else float(v) / 100


def clamp(x, lim=3):
    return max(-lim, min(lim, x))


def share_points(results, n):
    w = results[:n]
    if len(w) < n:
        return 0
    ups = sum(r == "yes" for r in w)
    share = max(ups, n - ups) / n
    pts = 3 if share >= .8 else 2 if share >= .75 else 1 if share >= .7 else 0
    return -pts if ups > n - ups else pts


def reversal_points(results):
    if not results:
        return 0
    run = 0
    for r in results:
        if r != results[0]:
            break
        run += 1
    pts = 7 if run >= 4 else 4 if run == 3 else 0
    return -pts if results[0] == "yes" else pts


def move_points(change, scale=1):
    size = abs(change)
    if size < 10 * scale:
        return 0
    return (1 if size < 25 * scale else 2 if size < 100 * scale else -3) * (1 if change > 0 else -1)


def mastermind(ch, range_pct, results):
    parts = [move_points(ch[5], .25) * -2, move_points(ch[15]) * -.5,
             move_points(ch[30]) * 2, move_points(ch[60])]
    adj = range_pct / .5
    vol = 3 if adj >= .5 else 2 if adj >= .3 else 1 if adj >= .15 else 0
    parts.append(-vol * (1 if ch[5] > 0 else -1 if ch[5] < 0 else 0))
    parts.extend(share_points(results, n) for n in (10, 20, 50, 100))
    parts.append(reversal_points(results))
    return sum(clamp(p) for p in parts)


def load(conn):
    cur = conn.cursor()
    cur.execute("""SELECT ticker,(payload->>'open_ts')::bigint,(payload->>'close_ts')::bigint,
                   payload->>'result',(payload->>'strike')::float,(payload->>'settlement_ts')::bigint
                   FROM research.market_history WHERE ticker LIKE 'KXBTC15M-%'
                   AND payload->>'result' IN ('yes','no') ORDER BY 2""")
    markets = pd.DataFrame(cur.fetchall(), columns="ticker open close result strike settled".split())
    cur.execute("""SELECT ts,(payload->>'low')::float,(payload->>'high')::float,(payload->>'close')::float
                   FROM research.candle_history ORDER BY ts""")
    candles = pd.DataFrame(cur.fetchall(), columns="t lo hi close".split())
    cur.execute("""SELECT q.ticker,q.end_ts-(m.payload->>'open_ts')::bigint,q.payload->>'raw'
                   FROM research.opening_quotes q JOIN research.market_history m USING(ticker)
                   WHERE q.ticker LIKE 'KXBTC15M-%'
                   AND q.end_ts-(m.payload->>'open_ts')::bigint IN (60,120)""")
    quotes = {}
    for ticker, sec, raw in cur.fetchall():
        r = json.loads(raw) if raw else {}
        quotes[(ticker, int(sec))] = (raw_price(r.get("yes_bid")), raw_price(r.get("yes_ask")))
    cur.execute("""SELECT count(*) FILTER (WHERE (payload->>'yes_ask')::float < .05),count(*)
                   FROM research.opening_quotes WHERE ticker LIKE 'KXBTC15M-%'""")
    stored_bug = cur.fetchone()
    return markets, candles, quotes, stored_bug


def build(markets, candles, quotes, sec, latency=2):
    c = candles.drop_duplicates("t", keep="last").set_index("t").sort_index()
    c = c.reindex(range(int(c.index.min()), int(c.index.max()) + 60, 60))
    valid = (c.close > 0) & (c.lo > 0) & (c.hi >= c.lo)
    nvalid = valid.astype(int).rolling(1441).sum()
    ext = {w: (c.lo.rolling(w, min_periods=1).min(), c.hi.rolling(w, min_periods=1).max())
           for w in (30, 60, 240, 1440)}
    path = c.close.diff().abs().rolling(59).sum()
    close = c.close.to_dict()
    settled = markets.assign(avail=np.maximum(markets.settled.fillna(np.inf), markets.close))
    settled = settled.sort_values(["avail", "ticker"])
    s_av, s_close, s_res = settled.avail.to_numpy(), settled.close.to_numpy(), settled.result.to_numpy()
    s_tick = settled.ticker.to_numpy()
    rows, ptr, available = [], 0, []
    for m in markets.itertuples(index=False):
        decision = m.open + sec + latency
        cutoff = decision - latency
        while ptr < len(s_av) and s_av[ptr] <= cutoff:
            available.append((s_close[ptr], s_tick[ptr], s_res[ptr]))
            ptr += 1
            if len(available) > 400:
                available = sorted(available)[-200:]
        last = (cutoff - 60) // 60 * 60
        if not m.strike or last not in c.index or nvalid.get(last, 0) != 1441:
            continue
        spot = close[last]
        ch = {w: spot - close[last - w * 60] for w in WINDOWS}
        lo60, hi60 = ext[60][0][last], ext[60][1][last]
        range_pct = (hi60 - lo60) / spot * 100
        p = path[last]
        eff = abs(ch[60]) / p if p else 0
        results = [r for _, t, r in sorted(available, reverse=True) if t != m.ticker][:100]
        bid, ask = quotes.get((m.ticker, sec), (np.nan, np.nan))
        ok = 0 < bid <= ask < 1
        when = pd.Timestamp(decision, unit="s", tz="America/Los_Angeles")
        hour = when.hour + when.minute / 60
        row = dict(ticker=m.ticker, open=m.open, decision=decision, settled=m.settled, result=m.result,
                   gap=spot - m.strike, spot=spot, bid=bid if ok else np.nan, ask=ask if ok else np.nan,
                   range_pct=range_pct, bias=1, spot_strike=clamp((spot - m.strike) / 25),
                   volatility_60=clamp(range_pct / .3), trend_efficiency=eff,
                   previous_result=(1 if results[0] == "yes" else -1) if results else 0,
                   reversal=clamp(reversal_points(results)),
                   quote_edge=2 * ((ask + bid) / 2 - .5) if ok else 0,
                   hour_sin=math.sin(2 * math.pi * hour / 24), hour_cos=math.cos(2 * math.pi * hour / 24),
                   weekday_sin=math.sin(2 * math.pi * when.weekday() / 7),
                   weekday_cos=math.cos(2 * math.pi * when.weekday() / 7),
                   mastermind=mastermind(ch, range_pct, results))
        for w in WINDOWS:
            row[f"momentum_{w}"] = clamp(ch[w] / 50)
        for w in (30, 60, 240, 1440):
            lo, hi = ext[w][0][last], ext[w][1][last]
            row[f"range_position_{w}"] = 2 * (spot - lo) / (hi - lo) - 1 if hi > lo else 0
        for n in (10, 20, 50, 100):
            row[f"share_{n}"] = share_points(results, n)
        pos = row["range_position_60"]
        row["regime"] = (("trend" if eff >= .3 else "chop") + ":" + ("highvol" if range_pct >= .3 else "lowvol")
                         + ":" + ("high" if pos >= .6 else "low" if pos <= -.6 else "middle"))
        rows.append(row)
    return pd.DataFrame(rows).sort_values(["decision", "ticker"]).reset_index(drop=True)


def sign_th(score, th):
    return np.where(np.abs(score) > th, np.sign(score), 0).astype(int)


def weight_sets(trials, seed):
    f = len(FEATURES)
    fixed = []
    for name, s in (("spot_strike", 1), ("momentum_60", 1), ("range_position_60", -1)):
        w = np.zeros(f)
        w[FEATURES.index(name)] = s
        fixed.append(w)
    rng = np.random.default_rng(seed)
    rand = rng.choice([-2, -1, 0, 0, 0, 1, 2], size=(trials, f)).astype(float)
    norm = np.linalg.norm(rand, axis=1)
    rand = rand[norm > 0] / norm[norm > 0, None]
    return np.vstack([fixed, rand])


def wilson_lower(w, n):
    n = np.maximum(n, 1)
    p = w / n
    d = 1 + Z * Z / n
    return (p + Z * Z / (2 * n) - Z * np.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n))) / d


def fit(train, W, min_trades=40):
    """research/evaluate.py fit(): earlier 75% trains, later internal 25% selects (accuracy vs 50c)."""
    if len(train) < 2 * min_trades:
        return None
    split = train.decision.iloc[int(len(train) * .75)]
    early = train[(train.decision < split) & (train.settled <= split)]
    valid = train[train.decision >= split]
    if len(early) < min_trades or len(valid) < min_trades:
        return None
    X1, X2 = early[FEATURES].to_numpy(float), valid[FEATURES].to_numpy(float)
    y1 = np.where(early.result.eq("yes"), 1, -1)[:, None]
    y2 = np.where(valid.result.eq("yes"), 1, -1)[:, None]
    S1, S2 = X1 @ W.T, X2 @ W.T
    best, key = None, None
    for th in THRESHOLDS:
        m1, m2 = np.abs(S1) > th, np.abs(S2) > th
        n1, n2 = m1.sum(0), m2.sum(0)
        w1 = ((np.sign(S1) == y1) & m1).sum(0)
        w2 = ((np.sign(S2) == y2) & m2).sum(0)
        ok = (np.minimum(n1, n2) >= min_trades) & (w1 / np.maximum(n1, 1) > .52)
        if not ok.any():
            continue
        lower = wilson_lower(w2, n2) - .52
        acc = w2 / np.maximum(n2, 1)
        for k in np.flatnonzero(ok):
            cand = (lower[k], acc[k], n2[k])
            if key is None or cand > key:
                key, best = cand, (W[k], th)
    return best


def walk_forward(rows, trials=512, seed=15, train_days=30, test_days=7):
    start, end = rows.decision.min(), rows.decision.max() + 1
    first = start + train_days * 86400
    preds, folds = [], []
    X = rows[FEATURES].to_numpy(float)
    for fold, left in enumerate(range(int(first), int(end), test_days * 86400)):
        right = left + test_days * 86400
        test = rows[(rows.decision >= left) & (rows.decision < right)]
        if test.empty:
            continue
        train = rows[(rows.decision < left) & (rows.settled < left)]
        W = weight_sets(trials, seed + fold)
        model = fit(train, W)
        regime_models = {r: fit(g, W) for r, g in train.groupby("regime")}
        Xt = X[test.index]
        out = pd.DataFrame(index=test.index)
        out["fold"] = fold
        out["weighted"] = sign_th(Xt @ model[0], model[1]) if model else 0
        rw = np.zeros(len(test), int)
        for i, r in enumerate(test.regime):
            mdl = regime_models.get(r) or model
            if mdl:
                rw[i] = int(sign_th(np.array([Xt[i] @ mdl[0]]), mdl[1])[0])
        out["regime_weighted"] = rw
        preds.append(out)
        folds.append(dict(fold=fold, start=left, train=len(train), test=len(test), fitted=model is not None,
                          regimes_fitted=sum(v is not None for v in regime_models.values())))
    return pd.concat(preds), pd.DataFrame(folds), first


def predictions(rows):
    pos = rows.range_position_60.to_numpy()
    rev = np.where(pos >= .6, -1, np.where(pos <= -.6, 1, 0))
    gap = rows.gap.to_numpy()
    p = {"always_yes": np.ones(len(rows), int),
         "spot_vs_strike": sign_th(rows.spot_strike.to_numpy(), .6),
         "low_bullish_high_bearish": rev,
         "trend_chop_rule": np.where(rows.regime.str.startswith("trend"),
                                     sign_th(rows.momentum_60.to_numpy(), .25), rev),
         "mastermind": sign_th(rows.mastermind.to_numpy(), 6),
         "spot_gap_15": sign_th(gap, 15), "spot_gap_25": sign_th(gap, 25),
         "spot_gap_50": sign_th(gap, 50), "spot_gap_minus_15": -sign_th(gap, 15)}
    for s in SPOT_THRESHOLD_SCORES:
        p[f"spot_threshold_{s}"] = sign_th(rows.spot_strike.to_numpy(), s)
    return p


def trades(rows, sec, preds):
    out = []
    for name, d in preds.items():
        sel = rows[d != 0].copy()
        dd = d[d != 0]
        sel["model"], sel["side"], sel["offset"] = name, np.where(dd == 1, "yes", "no"), sec
        sel["price"] = np.where(dd == 1, sel.ask, 1 - sel.bid)
        sel["won"] = (sel.result == sel.side).astype(int)
        out.append(sel)
    t = pd.concat(out, ignore_index=True)
    t = t[np.isfinite(t.price) & (t.price > 0) & (t.price < 1)].copy()
    for b in (0, 2):
        px = np.minimum(np.round(t.price * 100) + b, 99) / 100
        t[f"net{b}"] = 100 * (t.won - px) - [fee_cents(x) for x in px]
    return t


def summarize(g, boot_days=True):
    n = len(g)
    if not n:
        return {}
    w = int(g.won.sum())
    lo, hi = wilson(w, n)
    res = dict(n=n, win_pct=100 * w / n, wilson_lo=lo, wilson_hi=hi, avg_price_c=100 * g.price.mean(),
               net_c=g.net0.mean(), net_c_buf2=g.net2.mean(), total_dollars=g.net0.sum() / 100,
               first_n=int((g.half == "first").sum()), first_net_c=g.net0[g.half == "first"].mean(),
               second_n=int((g.half == "second").sum()), second_net_c=g.net0[g.half == "second"].mean(),
               days=g.day.nunique())
    if boot_days and g.day.nunique() >= 10:
        d = g.groupby("day").net0.agg(["sum", "size"])
        rng = np.random.default_rng(917)
        idx = rng.integers(len(d), size=(2000, len(d)))
        v = d["sum"].to_numpy()[idx].sum(1) / d["size"].to_numpy()[idx].sum(1)
        res.update(boot_lo=np.quantile(v, .025), boot_hi=np.quantile(v, .975),
                   boot_lo_bonf=np.quantile(v, .05 / (2 * len(MODELS) * 2)))
        f = g.groupby("fold").net0.sum()
        res["pos_fold_pct"] = 100 * (f > 0).mean()
    return res


def self_test():
    assert raw_price({"close": "0.4900"}) == .49 and raw_price({"close": 49}) == .49
    assert raw_price({"close_dollars": "0.6100"}) == .61
    assert fee_cents(.5) == 2 and fee_cents(.9) == 1 and fee_cents(.7) == 2
    assert mastermind({5: 0, 15: 0, 30: 0, 60: 0}, 0, []) == 0
    assert list(sign_th(np.array([-16, 14, 16]), 15)) == [-1, 0, 1]
    assert share_points(["yes"] * 8 + ["no"] * 2, 10) == -3 and reversal_points(["no"] * 4) == 7


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", type=Path)
    ap.add_argument("--trials", type=int, default=512)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    self_test()
    if a.self_test:
        print("self-test ok")
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        url = winreg.QueryValueEx(k, "BTC_DB_URL")[0]
    conn = psycopg2.connect(url, connect_timeout=10)
    try:
        conn.set_session(readonly=True)
        markets, candles, quotes, stored_bug = load(conn)
    finally:
        conn.close()
    all_t, coverage = [], dict(markets=len(markets), stored_quotes_below_5c=stored_bug[0],
                              stored_quotes=stored_bug[1], offsets={})
    for sec in (60, 120):
        rows = build(markets, candles, quotes, sec)
        wf, folds, first = walk_forward(rows, a.trials)
        oos = rows[rows.decision >= first].assign(fold=wf.fold)
        p = predictions(oos)
        p["weighted"] = wf.loc[oos.index, "weighted"].to_numpy()
        p["regime_weighted"] = wf.loc[oos.index, "regime_weighted"].to_numpy()
        t = trades(oos, sec, p)
        all_t.append(t)
        coverage["offsets"][sec] = dict(feature_rows=len(rows), oos_rows=len(oos),
                                        oos_quoted=int(oos.ask.notna().sum()),
                                        folds=len(folds), folds_fitted=int(folds.fitted.sum()),
                                        oos_start_pst=str(pd.Timestamp(first, unit="s", tz=PST)),
                                        oos_end_pst=str(pd.Timestamp(oos.decision.max(), unit="s", tz=PST)))
        print(sec, coverage["offsets"][sec], flush=True)
    t = pd.concat(all_t, ignore_index=True)
    ts = pd.to_datetime(t.decision, unit="s", utc=True).dt.tz_convert(PST)
    t["day"] = ts.dt.strftime("%Y-%m-%d")
    t["weekday"] = ts.dt.strftime("%a")
    t["block"] = (ts.dt.hour // 4 * 4).map(lambda h: f"{h:02d}-{h + 4:02d}")
    t["hour"] = ts.dt.hour
    mid = {s: g.decision.median() for s, g in t.groupby("offset")}
    t["half"] = np.where(t.decision < t.offset.map(mid), "first", "second")
    cuts_v = t.groupby("offset").range_pct.quantile([1/3, 2/3]).unstack()
    t["vol60"] = [("low" if r <= cuts_v.loc[o, 1/3] else "mid" if r <= cuts_v.loc[o, 2/3] else "high")
                  for r, o in zip(t.range_pct, t.offset)]
    t["trend"] = np.where(t.regime.str.startswith("trend"), "trend", "chop")
    t["price_band"] = pd.cut(t.price * 100, [0, 40, 50, 60, 65, 70, 75, 80, 90, 100], right=False).astype(str)
    t["gap_band"] = pd.cut(t.gap.abs(), [0, 15, 25, 35, 50, 75, 100, np.inf], right=False).astype(str)
    out = []
    for (m, o), g in t.groupby(["model", "offset"]):
        out.append(dict(model=m, offset=o, cut="all", value="all", **summarize(g)))
        for cut in ("weekday", "block", "vol60", "trend", "regime", "price_band", "gap_band", "half"):
            for v, gg in g.groupby(cut):
                out.append(dict(model=m, offset=o, cut=cut, value=v, **summarize(gg, False)))
    res = pd.DataFrame(out)
    a.output.mkdir(parents=True, exist_ok=True)
    res.to_csv(a.output / "legacy-model-repriced.csv", index=False)
    t[["ticker", "model", "offset", "side", "price", "won", "net0", "net2", "day", "weekday", "block",
       "vol60", "trend", "regime", "price_band", "gap_band", "half", "fold"]].to_csv(
        a.output / "legacy-model-trades.csv.gz", index=False, compression="gzip")
    (a.output / "legacy-model-coverage.json").write_text(json.dumps(coverage, indent=2, default=str))
    print(res[res.cut == "all"].round(2).to_string(index=False))
    chart(res, a.output / "legacy-models.png")


def chart(res, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    cols = [("all", "all", "All"), ("vol60", "low", "Calm 1h"), ("vol60", "mid", "Mid 1h"),
            ("vol60", "high", "Wild 1h"), ("trend", "chop", "Chop"), ("trend", "trend", "Trend")]
    cols += [("block", b, f"{b} PST") for b in ("00-04", "04-08", "08-12", "12-16", "16-20", "20-24")]
    fig, axes = plt.subplots(1, 2, figsize=(16, 8), sharey=True)
    for ax, off in zip(axes, (60, 120)):
        g = res[res.offset == off]
        m = pd.DataFrame({lab: g[(g.cut == c) & (g.value == v)].set_index("model").net_c
                          for c, v, lab in cols}).reindex(MODELS)
        im = ax.imshow(m.to_numpy(float), cmap="RdYlGn", vmin=-5, vmax=5, aspect="auto")
        ax.set_xticks(range(len(cols)), m.columns, rotation=45, ha="right")
        ax.set_yticks(range(len(MODELS)), MODELS)
        for (i, j), v in np.ndenumerate(m.to_numpy(float)):
            if np.isfinite(v):
                ax.text(j, i, f"{v:+.1f}", ha="center", va="center", fontsize=7)
        ax.set_title(f"Buy at +{off}s")
    fig.colorbar(im, ax=axes, shrink=.6, label="Net ¢/contract after fee")
    fig.suptitle("Legacy models repriced at raw Kalshi asks, unseen weekly folds Jan–Dec 2026")
    fig.savefig(path, dpi=110, bbox_inches="tight")


if __name__ == "__main__":
    main()
