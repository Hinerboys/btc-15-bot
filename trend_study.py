"""Does the bigger BTC trend (1h .. 7 days) tell us when Early / Late 80 / Sniper win more? Read-only.

Data
  * Coinbase 1-minute candles: research.candle_history (Dec 2025 ->) plus the public endpoint to now.
  * KXBTC15M markets: research.market_history (raw Kalshi market, ~1 year) plus public.markets (recent).
  * Early proxy (whole year): research.opening_quotes, the Kalshi 1-minute quote candle ending at +60 s.
  * Late 80 / Sniper proxies (whole year): Coinbase spot vs strike at 4:00 / 1:00 left; price estimated from our
    own late snapshots (average leader ask by gap band at that time), flagged as an estimate.
  * Actual-price paper replays (Dec 24 / Dec 28 ->): research.paper_observations / paper_late_observations.
Regimes are fixed before looking at outcomes: trend = % change of spot over the horizon (up/down), strength =
|change| / (1-minute volatility over the prior 7 days * sqrt(horizon minutes)) > 1 = strong.
Run: PYTHONPATH=<shadow-wt> python trend_study.py --output <dir> --paper-code <shadow-wt>
"""
import argparse
import json
import math
import sys
import winreg
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg2

PST = timezone(timedelta(hours=-8), "PST")
HORIZONS = {"1h": 60, "4h": 240, "12h": 720, "24h": 1440, "3d": 4320, "7d": 10080}
LATE_PRICE_BANDS = {  # seconds left -> (gap band edges $, average leader ask per band) filled from snapshots
}


def fee(p):
    return math.ceil(round(7 * p * (1 - p), 9))


def net(won, p):
    return (100 if won else 0) - round(p * 100) - fee(p)


def wilson(w, n, z=1.96):
    if not n:
        return (np.nan, np.nan)
    p = w / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return 100 * (c - h), 100 * (c + h)


def num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def quote_close(q, key):
    q = q or {}
    return num(q.get("close_dollars", q.get("close"))), num(q.get("high_dollars", q.get("high"))), \
        num(q.get("low_dollars", q.get("low")))


# ---------------------------------------------------------------- loading
def load(conn, public_candles):
    cur = conn.cursor()
    markets = {}
    cur.execute("SELECT ticker, payload FROM research.market_history WHERE ticker LIKE 'KXBTC15M-%'")
    for t, p in cur.fetchall():
        raw = json.loads(p["raw"]) if isinstance(p.get("raw"), str) else p
        if raw.get("result") not in ("yes", "no") or not raw.get("open_time"):
            continue
        markets[t] = dict(open=datetime.fromisoformat(raw["open_time"].replace("Z", "+00:00")).timestamp(),
                          result=raw["result"], strike=num(raw.get("floor_strike")))
    cur.execute("""SELECT ticker, extract(epoch from open_time), result, target_price FROM public.markets
                   WHERE ticker LIKE 'KXBTC15M-%' AND result IN ('yes','no')""")
    for t, op, res, strike in cur.fetchall():
        markets.setdefault(t, dict(open=float(op), result=res, strike=num(strike)))
        if markets[t]["strike"] is None:
            markets[t]["strike"] = num(strike)
    cur.execute("SELECT ticker, end_ts, payload FROM research.opening_quotes")
    quotes = {}
    for t, end, p in cur.fetchall():
        m = markets.get(t)
        if m is None or int(end) - int(m["open"]) != 60:
            continue
        raw = json.loads(p["raw"]) if isinstance(p.get("raw"), str) else p
        quotes[t] = (quote_close(raw.get("yes_ask"), "ask"), quote_close(raw.get("yes_bid"), "bid"))
    cur.execute("SELECT ts, payload FROM research.candle_history ORDER BY ts")
    candles = {int(ts): (num(p.get("close")), num(p.get("high")), num(p.get("low"))) for ts, p in cur.fetchall()}
    last = max(candles)
    ext, fails = public_candles(last + 60, int(datetime.now(timezone.utc).timestamp()) // 60 * 60 - 60)
    for row in ext:
        ts, low, high, close = int(row[0]), num(row[1]), num(row[2]), num(row[3])
        candles.setdefault(ts, (close, high, low))
    paper = {}
    cur.execute("""SELECT o.ticker, o.payload->'strategies'->'early_frozen_20261231_cap69' FROM research.paper_observations o""")
    for t, a in cur.fetchall():
        if a and a.get("simulated_entry") is not None:
            paper.setdefault(t, {})["Early"] = (a["direction"], float(a["simulated_entry"]))
    cur.execute("""SELECT o.ticker, o.payload->'strategies'->'late_leader_80_90_calm',
                          o.payload->'strategies'->'late_sniper_gap20_60s' FROM research.paper_late_observations o""")
    for t, a, b in cur.fetchall():
        for name, x in (("Late 80", a), ("Sniper", b)):
            if x and x.get("simulated_entry") is not None:
                paper.setdefault(t, {})[name] = (x["direction"], float(x["simulated_entry"]))
    late_price = {}
    for left, edges in ((240, [0, 10, 20, 30, 45, 60, 80, 120, 1e9]), (60, [0, 5, 10, 15, 20, 1e9])):
        cur.execute(f"""SELECT width_bucket(abs(spot-strike), %s::float8[]), avg(CASE WHEN spot>strike THEN yes_ask
                           ELSE 1-yes_bid END) FROM public.snapshots WHERE kind='open'
                          AND seconds_from_open BETWEEN {900 - left - 5} AND {900 - left + 5}
                          AND spot>0 AND strike>0 AND yes_bid>0 AND yes_ask<1 AND yes_bid<yes_ask GROUP BY 1""",
                    (edges,))
        late_price[left] = (edges, {int(b): float(v) for b, v in cur.fetchall()})
    return markets, quotes, candles, paper, late_price, len(fails)


# ---------------------------------------------------------------- price series
class Series:
    def __init__(self, candles):
        start, end = min(candles), max(candles)
        n = (end - start) // 60 + 1
        self.start = start
        close = np.full(n, np.nan)
        high, low = np.full(n, np.nan), np.full(n, np.nan)
        for ts, (c, h, l) in candles.items():
            i = (ts - start) // 60
            close[i], high[i], low[i] = c, h if h else c, l if l else c
        self.close = pd.Series(close).ffill().to_numpy()
        self.high = pd.Series(high).fillna(pd.Series(self.close)).to_numpy()
        self.low = pd.Series(low).fillna(pd.Series(self.close)).to_numpy()
        lr = np.diff(np.log(self.close), prepend=np.nan)
        self.vol7d = pd.Series(lr).rolling(7 * 1440, min_periods=3 * 1440).std().to_numpy()
        self.n = n

    def idx(self, ts):
        """Index of the candle that finishes at `ts` (starts at ts - 60)."""
        i = int((ts - 60 - self.start) // 60)
        return i if 0 <= i < self.n else None

    def spot(self, ts):
        i = self.idx(ts)
        return None if i is None else self.close[i]

    def regime(self, ts):
        i = self.idx(ts)
        out = {}
        if i is None:
            return out
        s, v = self.close[i], self.vol7d[i]
        for name, h in HORIZONS.items():
            if i - h < 0 or not np.isfinite(self.close[i - h]):
                continue
            r = s / self.close[i - h] - 1
            z = abs(r) / (v * math.sqrt(h)) if v and np.isfinite(v) and v > 0 else np.nan
            out[name] = (r, z)
        return out

    def range_pos(self, ts, minutes=180):
        i = self.idx(ts)
        if i is None or i - minutes < 0:
            return None
        lo, hi = np.nanmin(self.low[i - minutes + 1:i + 1]), np.nanmax(self.high[i - minutes + 1:i + 1])
        return (self.close[i] - lo) / (hi - lo) if hi > lo else .5

    def width(self, ts, minutes):
        i = self.idx(ts)
        if i is None or i - minutes < 0:
            return None
        return np.nanmax(self.high[i - minutes + 1:i + 1]) - np.nanmin(self.low[i - minutes + 1:i + 1])


# ---------------------------------------------------------------- trades
def est_price(late_price, left, gap):
    edges, table = late_price[left]
    b = int(np.searchsorted(edges, gap, side="right"))
    return table.get(b)


def build(markets, quotes, S, paper, late_price):
    by_open = {int(m["open"]): m["result"] for m in markets.values()}
    rows, allm = [], []
    for t, m in markets.items():
        op, res, strike = int(m["open"]), m["result"], m["strike"]
        if not strike:
            continue
        reg60 = S.regime(op + 60)
        if not reg60:
            continue
        allm.append(dict(ticker=t, open=op, result=res, **{f"r_{k}": v[0] for k, v in reg60.items()}))
        prev = [by_open.get(op - 900 * k) for k in range(1, 5)]

        def add(strategy, source, side, p, ts, reg, extra=None):
            d = dict(ticker=t, open=op, strategy=strategy, source=source, side=side, price=p,
                     won=int(side == res), net=net(side == res, p))
            for k, (r, z) in reg.items():
                d[f"r_{k}"], d[f"z_{k}"] = r, z
            d.update(extra or {})
            rows.append(d)

        # Early proxy (Kalshi quote candle ending at +60 s)
        q = quotes.get(t)
        spot = S.spot(op + 60)
        if q and spot:
            (ask, ask_hi, _), (bid, _, bid_lo) = q
            side = "yes" if spot > strike else "no" if spot < strike else None
            if side and ask and bid and 0 < bid < ask < 1:
                p = ask if side == "yes" else round(1 - bid, 2)
                peak = ask_hi if side == "yes" else (1 - bid_lo if bid_lo else None)
                if abs(spot - strike) >= 35 and .40 <= p <= .69:
                    fired = []
                    if len(prev) == 4 and all(x == side for x in prev):
                        fired.append("streak4")
                    pos = S.range_pos(op + 60)
                    if pos is not None and (side == "yes" and pos >= .8 or side == "no" and pos <= .2):
                        fired.append("range3h")
                    r1 = reg60.get("1h")
                    if r1 and (side == "yes" and spot - spot / (1 + r1[0]) > 360
                               or side == "no" and spot - spot / (1 + r1[0]) < -360):
                        fired.append("trend1h")
                    locked = peak is not None and peak > .70 + 1e-9
                    if not fired and not locked:
                        add("Early", "proxy", side, round(p, 2), op + 60, reg60)
        # Late 80 proxy: leader at 4:00 left, |gap| $30-60, calm 3-min Coinbase range < $53
        ts = op + 900 - 240
        s = S.spot(ts)
        if s and s != strike:
            gap = abs(s - strike)
            w = S.width(ts, 3)
            if 30 <= gap < 60 and w is not None and w < 53:
                p = est_price(late_price, 240, gap)
                if p:
                    add("Late 80", "proxy", "yes" if s > strike else "no", round(p, 2), ts, S.regime(ts))
        # Sniper proxy: leader at 1:00 left, |gap| < $20
        ts = op + 900 - 60
        s = S.spot(ts)
        if s and s != strike and abs(s - strike) < 20:
            p = est_price(late_price, 60, abs(s - strike))
            if p and .5 <= p <= .95:
                add("Sniper", "proxy", "yes" if s > strike else "no", round(p, 2), ts, S.regime(ts))
        for strategy, (side, p) in (paper.get(t) or {}).items():
            at = op + 60 if strategy == "Early" else op + 900 - (240 if strategy == "Late 80" else 60)
            add(strategy, "actual", side, p, at, S.regime(at))
    return pd.DataFrame(rows), pd.DataFrame(allm)


def summ(g):
    n = len(g)
    if not n:
        return dict(n=0)
    w = int(g.won.sum())
    lo, hi = wilson(w, n)
    return dict(n=n, win=round(100 * w / n, 1), lo=round(lo, 1), hi=round(hi, 1),
                per=round(g.net.mean(), 2), total=int(g.net.sum()))


def label(df, h):
    r, z = df[f"r_{h}"], df[f"z_{h}"]
    up = r > 0
    withd = np.where(df.side == "yes", up, ~up)
    strong = z > 1
    return pd.Series(np.where(r.isna(), "n/a", np.where(withd, "with", "against")), index=df.index), strong


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--paper-code", type=Path, required=True)
    a = ap.parse_args()
    sys.path.insert(0, str(a.paper_code))
    from btc_strategy_study import public_candles
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        conn = psycopg2.connect(winreg.QueryValueEx(k, "BTC_DB_URL")[0], connect_timeout=10)
    try:
        conn.set_session(readonly=True)
        markets, quotes, candles, paper, late_price, fails = load(conn, public_candles)
    finally:
        conn.close()
    S = Series(candles)
    trades, allm = build(markets, quotes, S, paper, late_price)
    out = a.output
    out.mkdir(parents=True, exist_ok=True)
    trades.to_csv(out / "trend-trades.csv.gz", index=False, compression="gzip")
    allm.to_csv(out / "trend-markets.csv.gz", index=False, compression="gzip")
    res = {"coverage": dict(markets=len(allm), candle_minutes=len(candles), candle_failures=fails,
                            first_pst=str(pd.Timestamp(allm.open.min(), unit="s", tz=PST)),
                            last_pst=str(pd.Timestamp(allm.open.max(), unit="s", tz=PST)),
                            trades={f"{s}|{src}": int(n) for (s, src), n in
                                    trades.groupby(["strategy", "source"]).size().items()},
                            late_price_table={str(k): v[1] for k, v in late_price.items()})}

    # halves by time within each strategy/source
    trades["half"] = ""
    for key, g in trades.groupby(["strategy", "source"]):
        mid = g.open.median()
        trades.loc[g.index, "half"] = np.where(g.open < mid, "first", "second")

    table = []
    for (strategy, source), g in trades.groupby(["strategy", "source"]):
        base = summ(g)
        for h in HORIZONS:
            lab, strong = label(g, h)
            for side_lab in ("with", "against"):
                for st_name, mask in (("any", np.ones(len(g), bool)), ("strong", strong.to_numpy()),
                                      ("weak", ~strong.to_numpy())):
                    x = g[(lab == side_lab).to_numpy() & mask]
                    row = dict(strategy=strategy, source=source, horizon=h, trend=side_lab, strength=st_name,
                               **summ(x))
                    for half in ("first", "second"):
                        y = x[x.half == half]
                        row[f"{half}_n"], row[f"{half}_per"] = len(y), round(y.net.mean(), 2) if len(y) else None
                    table.append(row)
        res.setdefault("base", {})[f"{strategy}|{source}"] = base
    table = pd.DataFrame(table)
    table.to_csv(out / "trend-regimes.csv", index=False)

    # P(yes) given the trend at the open, for the next k markets
    allm = allm.sort_values("open").reset_index(drop=True)
    y = (allm.result == "yes").astype(float).to_numpy()
    pyes = []
    for h in HORIZONS:
        up = (allm[f"r_{h}"] > 0).to_numpy()
        ok = allm[f"r_{h}"].notna().to_numpy()
        for k in (1, 4, 16, 48, 96, 288):
            fut = pd.Series(y[::-1]).rolling(k, min_periods=k).mean().to_numpy()[::-1]  # mean of markets t..t+k-1
            m_up, m_dn = ok & up & np.isfinite(fut), ok & ~up & np.isfinite(fut)
            pyes.append(dict(horizon=h, next_k=k, yes_after_up=round(100 * fut[m_up].mean(), 2),
                             yes_after_down=round(100 * fut[m_dn].mean(), 2), n_up=int(m_up.sum()),
                             n_dn=int(m_dn.sum())))
    pyes = pd.DataFrame(pyes)
    pyes.to_csv(out / "trend-pyes.csv", index=False)

    # trend durations (in 15-min markets) and first-market continuation after a flip
    dur = []
    for h in HORIZONS:
        s = np.sign(allm[f"r_{h}"].to_numpy())
        s = s[np.isfinite(s)]
        runs, cur_len = [], 1
        for i in range(1, len(s)):
            if s[i] == s[i - 1]:
                cur_len += 1
            else:
                runs.append(cur_len)
                cur_len = 1
        runs = np.array(runs)
        dur.append(dict(horizon=h, runs=len(runs), median_markets=float(np.median(runs)),
                        mean_markets=round(float(runs.mean()), 1), p90_markets=float(np.percentile(runs, 90)),
                        median_hours=float(np.median(runs)) / 4))
    dur = pd.DataFrame(dur)
    dur.to_csv(out / "trend-durations.csv", index=False)

    # early sign of a turn: long trend down but 1h and 4h both up (and the mirror)
    turn = []
    for long in ("24h", "3d", "7d"):
        for short in ("1h", "4h"):
            for k in (1, 4, 16):
                fut = pd.Series(y[::-1]).rolling(k, min_periods=k).mean().to_numpy()[::-1]
                lr, sr = allm[f"r_{long}"].to_numpy(), allm[f"r_{short}"].to_numpy()
                for name, m in (("long down, short up", (lr < 0) & (sr > 0)),
                                ("long down, short down", (lr < 0) & (sr < 0)),
                                ("long up, short down", (lr > 0) & (sr < 0)),
                                ("long up, short up", (lr > 0) & (sr > 0))):
                    m = m & np.isfinite(fut)
                    turn.append(dict(long=long, short=short, next_k=k, state=name, n=int(m.sum()),
                                     yes_pct=round(100 * fut[m].mean(), 2)))
    turn = pd.DataFrame(turn)
    turn.to_csv(out / "trend-turns.csv", index=False)

    # candidate rules: chosen on the first half only, then scored on the second half
    rules = []
    for (strategy, source), g in trades.groupby(["strategy", "source"]):
        if source != "proxy":
            continue
        first, second = g[g.half == "first"], g[g.half == "second"]
        cands = []
        for h in HORIZONS:
            for side_lab in ("with", "against"):
                for st_name in ("any", "strong"):
                    def mask(x):
                        lab, strong = label(x, h)
                        m = (lab == side_lab).to_numpy()
                        return m & strong.to_numpy() if st_name == "strong" else m
                    skipped1 = first[mask(first)]
                    cands.append((-skipped1.net.sum(), h, side_lab, st_name, mask))
        cands.sort(key=lambda c: c[0], reverse=True)
        for gain1, h, side_lab, st_name, mask in cands[:3]:
            s2 = second[mask(second)]
            rules.append(dict(strategy=strategy, rule=f"skip when {side_lab} the {h} trend"
                              + (" (strong only)" if st_name == "strong" else ""),
                              first_skipped=int(mask(first).sum()), first_gain_c=int(gain1),
                              second_skipped=len(s2), second_gain_c=int(-s2.net.sum()),
                              second_skipped_per=round(s2.net.mean(), 2) if len(s2) else None,
                              holds=bool(gain1 > 0 and -s2.net.sum() > 0)))
    rules = pd.DataFrame(rules)
    rules.to_csv(out / "trend-rules.csv", index=False)
    res["rules"] = rules.to_dict("records")
    res["durations"] = dur.to_dict("records")
    (out / "trend-results.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
