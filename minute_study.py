"""Read-only minute-by-minute study of all recorded KXBTC15M data (Jan 2027 questions).

Early time x gap x price map, lockout review, reversal grid, Late 80 / Sniper loss protections (gap, time,
calm range over 3 and 5 minutes, price/gap trend, strike-crossing lockout, stop-loss exit) and trend patterns.
Prices are the displayed ask of the chosen side; net = cents per contract after the Kalshi taker fee
ceil(7*p*(1-p)) cents. Run: python minute_study.py --output <folder> --paper-code <research worktree>
"""
import argparse
import json
import math
import sys
import winreg
from collections import defaultdict
from datetime import timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg2

PST = timezone(timedelta(hours=-8), "PST")
GAP_BINS = [0, 10, 20, 35, 50, 75, 100, np.inf]
GAP_LABELS = ["<$10", "$10-20", "$20-35", "$35-50", "$50-75", "$75-100", "$100+"]
PRICE_BINS = [0, 40, 50, 60, 65, 70, 75, 80, 85, 90, 95, 100]
PRICE_LABELS = ["<40", "40-49", "50-59", "60-64", "65-69", "70-74", "75-79", "80-84", "85-89", "90-94", "95+"]
TRAIL_BINS = [0, 5, 15, 25, 35, 45, 55]
TRAIL_LABELS = ["<5", "5-14", "15-24", "25-34", "35-44", "45-54"]
MARKS = list(range(5, 121, 5)) + list(range(135, 886, 15))
Z = 1.959963984540054


def fee(p):
    return math.ceil(7 * p * (1 - p) - 1e-10)


def net(won, p):
    return 100 * int(won) - round(100 * p) - fee(round(p, 2))


def wilson(w, n):
    if not n:
        return (np.nan, np.nan)
    p = w / n
    d = 1 + Z * Z / n
    m = (p + Z * Z / (2 * n)) / d
    r = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / d
    return (100 * (m - r), 100 * (m + r))


def summ(df, col="net"):
    n = len(df)
    if not n:
        return dict(n=0)
    w = int(df.won.sum())
    lo, hi = wilson(w, n)
    f, s = df[df.half == "first"][col], df[df.half == "second"][col]
    return dict(n=n, win_pct=100 * w / n, wilson_lo=lo, wilson_hi=hi, net_c=df[col].mean(),
                total_c=df[col].sum(), first_n=len(f), first_net=f.mean() if len(f) else np.nan,
                second_n=len(s), second_net=s.mean() if len(s) else np.nan, days=df.day.nunique())


class Market:
    def __init__(self, ticker, opened, result, strike, rows):
        self.ticker, self.open, self.result = ticker, opened, result
        a = np.array(rows, dtype=float) if rows else np.zeros((0, 8))
        self.sec, self.bid, self.ask, self.bs, self.asz, self.spot, self.rstrike, self.known = a.T if len(a) else [np.zeros(0)] * 8
        ks = self.rstrike[(self.known > 0) & (self.rstrike > 0)] if len(a) else []
        self.strike = float(ks[0]) if len(ks) else strike
        self.valid = ((self.spot > 0) & (self.bid > 0) & (self.ask > self.bid) & (self.ask < 1)) if len(a) else np.zeros(0, bool)
        self.rows = rows
        self.sign = np.sign(self.spot - self.strike) if self.strike else np.zeros(len(self.sec))
        when = pd.Timestamp(opened, unit="s", tz=PST)
        self.day, self.hour = when.strftime("%Y-%m-%d"), when.hour
        self.late = len(self.sec) and (self.sec > 820).any() and ((self.sec > 125) & (self.sec < 300)).sum() >= 20

    def near(self, t, tol=3):
        if not len(self.sec):
            return None
        j = np.searchsorted(self.sec, t)
        best = None
        for k in (j - 1, j, j + 1):
            if 0 <= k < len(self.sec) and abs(self.sec[k] - t) <= tol and self.valid[k]:
                if best is None or abs(self.sec[k] - t) < abs(self.sec[best] - t):
                    best = k
        return best

    def at_or_before(self, t):
        idx = np.flatnonzero(self.valid & (self.sec <= t + 0.5))
        return int(idx[-1]) if len(idx) else None

    def side_price(self, i, side):
        return round(float(self.ask[i] if side == "yes" else 1 - self.bid[i]), 2)

    def side_bid(self, i, side):
        return round(float(self.bid[i] if side == "yes" else 1 - self.ask[i]), 2)

    def leader(self, i):
        g = self.spot[i] - self.strike
        return None if g == 0 else ("yes" if g > 0 else "no")

    def rng(self, i, window, min_rows=None):
        s = self.sec[i]
        mask = (self.sec >= s - window) & (self.sec <= s) & (self.spot > 0)
        sec = self.sec[mask]
        need = min_rows if min_rows is not None else max(6, int(window / 9))
        if len(sec) < need or sec[0] > s - window + 10:
            return None
        sp = self.spot[mask]
        return float(sp.max() - sp.min())

    def crosses(self, i, since):
        mask = (self.sec >= since) & (self.sec <= self.sec[i]) & (self.sign != 0)
        sg = self.sign[mask]
        return int((np.diff(sg) != 0).sum()) if len(sg) > 1 else 0

    def lag(self, i, back):
        k = self.near(self.sec[i] - back, 6)
        return k


def load(conn):
    cur = conn.cursor()
    cur.execute("""SELECT ticker, extract(epoch from open_time), result, target_price FROM public.markets
                   WHERE ticker LIKE 'KXBTC15M-%' AND result IN ('yes','no') ORDER BY open_time""")
    markets = cur.fetchall()
    cur.execute("""SELECT ticker, seconds_from_open, yes_bid, yes_ask, yes_bid_size, yes_ask_size, spot, strike,
                   CASE WHEN strike_known THEN 1 ELSE 0 END FROM public.snapshots
                   WHERE kind='open' AND ticker LIKE 'KXBTC15M-%' ORDER BY ticker, seconds_from_open""")
    snaps = defaultdict(list)
    for t, *r in cur.fetchall():
        snaps[t].append(tuple(float(x) if x is not None else np.nan for x in r))
    cur.execute("""SELECT ticker, entry_kind, coalesce(late_rule,''), direction, price_cents, filled, pnl,
                   extract(epoch from created_at::timestamptz), outcome FROM public.trader_orders
                   WHERE mode='live' AND filled > 0 AND ticker LIKE 'KXBTC15M-%' AND pnl IS NOT NULL""")
    orders = cur.fetchall()
    cur.execute("""SELECT ts,(payload->>'low')::float,(payload->>'high')::float,(payload->>'close')::float
                   FROM research.candle_history WHERE ts > extract(epoch from now()) - 30*86400 ORDER BY ts""")
    return markets, snaps, orders, cur.fetchall()


def build(markets, snaps):
    out = []
    for t, op, res, strike in markets:
        rows = [tuple(0 if (isinstance(x, float) and math.isnan(x)) else x for x in r) for r in snaps.get(t, [])]
        if rows:
            out.append(Market(t, float(op), res, float(strike) if strike else None, rows))
    return [m for m in out if m.strike]


def halves(ms):
    mid = np.median([m.open for m in ms])
    return {m.ticker: ("first" if m.open < mid else "second") for m in ms}


# ---------------------------------------------------------------- 1 + 3: map and reversal grid
def grid(ms, half):
    rec = []
    for m in ms:
        for t in MARKS:
            if t > 120 and not m.late:
                continue
            i = m.near(t)
            if i is None:
                continue
            side = m.leader(i)
            if side is None:
                continue
            other = "no" if side == "yes" else "yes"
            p, q = m.side_price(i, side), m.side_price(i, other)
            gap = abs(m.spot[i] - m.strike)
            r3 = m.rng(i, 180) if t >= 180 else None
            base = dict(ticker=m.ticker, t=t, gap=gap, half=half[m.ticker], day=m.day, hour=m.hour,
                        calm=("calm" if r3 is not None and r3 < 53 else "non-calm" if r3 is not None else "n/a"))
            if 0 < p < 1:
                rec.append(dict(base, kind="leader", price=p, won=int(side == m.result), net=net(side == m.result, p)))
            if 0 < q < 1:
                rec.append(dict(base, kind="trailer", price=q, won=int(other == m.result),
                                net=net(other == m.result, q)))
    df = pd.DataFrame(rec)
    df["gap_band"] = pd.cut(df.gap, GAP_BINS, right=False, labels=GAP_LABELS)
    df["price_band"] = pd.cut(df.price * 100, PRICE_BINS, right=False, labels=PRICE_LABELS)
    df["trail_band"] = pd.cut(df.price * 100, TRAIL_BINS, right=False, labels=TRAIL_LABELS)
    return df


def cell_table(df, keys):
    rows = []
    for k, g in df.groupby(keys, observed=True):
        rows.append(dict(zip(keys, k if isinstance(k, tuple) else (k,)), **summ(g)))
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- 2: lockout
def skip_filter(m, side, spot, c, prev_results):
    from btc_strategy_study import regime
    fired = []
    if len(prev_results) == 4 and all(r == side for r in prev_results):
        fired.append("streak4")
    r = regime(c, m.open + 60, spot)
    pos, trend = r.get("range_pos"), r.get("trend_signed")
    if pos is not None and np.isfinite(pos) and ((side == "yes" and pos >= .8) or (side == "no" and pos <= .2)):
        fired.append("range3h")
    if trend is not None and np.isfinite(trend) and ((side == "yes" and trend > 360) or (side == "no" and trend < -360)):
        fired.append("trend1h")
    return fired


def lockout_study(ms, half, c, results_by_open):
    from research.paper import live_scan_arm
    checks5 = tuple(range(5, 61, 5))
    cfg = {
        "Live: lockout 70c every 5s 0:05-1:00, cap 69": (35, .69, .70, checks5, 60),
        "No lockout, cap 69": (35, .69, .99, checks5, 60),
        "Lockout 72c": (35, .69, .72, checks5, 60),
        "Lockout 75c": (35, .69, .75, checks5, 60),
        "Lockout 80c": (35, .69, .80, checks5, 60),
        "Lockout 70c every 10s": (35, .69, .70, tuple(range(10, 61, 10)), 60),
        "Lockout 70c every 15s": (35, .69, .70, (15, 30, 45, 60), 60),
        "Lockout 70c only 0:30-1:00": (35, .69, .70, tuple(range(30, 61, 5)), 60),
        "Lockout 70c only 0:45-1:00": (35, .69, .70, tuple(range(45, 61, 5)), 60),
        "Lockout 70c only 0:05-0:30": (35, .69, .70, tuple(range(5, 31, 5)), 60),
        "Old live: cap 70, lockout 70c": (35, .70, .70, checks5, 60),
        "Gap $50, lockout 70c, cap 69": (50, .69, .70, checks5, 60),
        "Gap $25, lockout 70c, cap 69": (25, .69, .70, checks5, 60),
    }
    rec = []
    for m in ms:
        prev = [results_by_open.get(m.open - 900 * k) for k in range(1, 5)]
        for name, (g, cap, lock, checks, mark) in cfg.items():
            arm = live_scan_arm(m.rows, g, cap, lock, checks, mark)
            if arm.get("simulated_entry") is None:
                rec.append(dict(ticker=m.ticker, cfg=name, traded=0, reason=arm.get("skip_reason"),
                                lock_s=(arm.get("lockout") or {}).get("second")))
                continue
            side, p = arm["direction"], round(arm["simulated_entry"], 2)
            fired = skip_filter(m, side, arm["trigger"]["spot"], c, prev)
            i = m.at_or_before(arm["trigger"]["snapshot_s"])
            k30 = m.lag(i, 30) if i is not None else None
            f = features(m, i, side) if i is not None else {}
            seen = [m.side_price(k, side) for k in np.flatnonzero(m.valid & (m.sec <= m.sec[i]))] if i is not None else []
            rec.append(dict(ticker=m.ticker, cfg=name, traded=1, side=side, price=p, won=int(side == m.result),
                            net=net(side == m.result, p), skip=",".join(fired), half=half[m.ticker], day=m.day,
                            reason=None, lock_s=None, gap=f.get("gap"), crosses_open=f.get("crosses_open"),
                            price_chg60=f.get("price_chg60"), gap_chg60=f.get("gap_chg60"),
                            price_chg30=(p - m.side_price(k30, side)) * 100 if k30 is not None else np.nan,
                            max_price_0_60=max(seen) * 100 if seen else np.nan, hour=m.hour))
    return pd.DataFrame(rec), list(cfg)


# ---------------------------------------------------------------- 4: late rules and protections
def leader_rule(m, lo, hi, win=(120, 300), cond=None):
    mask = m.valid & (m.sec >= 900 - win[1]) & (m.sec <= 900 - win[0])
    for i in np.flatnonzero(mask):
        side = m.leader(i)
        if side is None:
            continue
        p = m.side_price(i, side)
        if not lo - 1e-9 <= p <= hi + 1e-9:
            continue
        if cond is not None and not cond(m, i, side, p):
            continue
        return i, side, p
    return None


def sniper_rule(m, left=60, maxgap=20, lo=.50, hi=.95, cond=None):
    i = m.near(900 - left, 6)
    if i is None:
        return None
    side = m.leader(i)
    if side is None or abs(m.spot[i] - m.strike) >= maxgap:
        return None
    p = m.side_price(i, side)
    if not lo - 1e-9 <= p <= hi + 1e-9 or (cond is not None and not cond(m, i, side, p)):
        return None
    return i, side, p


def calm(w, limit):
    def f(m, i, side, p):
        r = m.rng(i, w)
        return r is not None and r < limit
    return f


def both(*fs):
    return lambda m, i, s, p: all(f(m, i, s, p) for f in fs if f is not None)


def gap_min(x):
    return lambda m, i, s, p: abs(m.spot[i] - m.strike) >= x


def no_cross(since_left=None, lookback=None):
    def f(m, i, s, p):
        since = m.sec[i] - lookback if lookback else (900 - since_left if since_left else 0)
        return m.crosses(i, since) == 0
    return f


def price_not_falling(back=60, drop=.03):
    def f(m, i, s, p):
        k = m.lag(i, back)
        return k is None or m.side_price(k, s) - p < drop
    return f


def price_rising(back=60, rise=.02):
    def f(m, i, s, p):
        k = m.lag(i, back)
        return k is not None and p - m.side_price(k, s) >= rise
    return f


def gap_not_shrinking(back=60, limit=10):
    def f(m, i, s, p):
        k = m.lag(i, back)
        return k is None or abs(m.spot[k] - m.strike) - abs(m.spot[i] - m.strike) < limit
    return f


def not_spiking(back=60, rise=.10):
    """Skip entries that arrive right after a sharp jump of the leader price (chasing a spike)."""
    def f(m, i, s, p):
        k = m.lag(i, back)
        return k is None or p - m.side_price(k, s) < rise - 1e-9
    return f


def gap_not_jumping(back=60, limit=10):
    def f(m, i, s, p):
        k = m.lag(i, back)
        return k is None or abs(m.spot[i] - m.strike) - abs(m.spot[k] - m.strike) < limit
    return f


def late_variants():
    c53 = calm(180, 53)
    v = {"Late 80 live (80-90c, 5:00-2:00 left, 3-min range < $53)": (leader_rule, dict(lo=.80, hi=.90, cond=c53))}
    add = lambda g, n, **kw: v.__setitem__(f"{g}: {n}", (leader_rule, kw))
    for x in (10, 20, 30, 40, 50, 75):
        add("Gap", f"also |gap| >= ${x}", lo=.80, hi=.90, cond=both(c53, gap_min(x)))
    for w in ((240, 300), (180, 240), (120, 180), (120, 240), (180, 300), (60, 120), (120, 420)):
        add("Time", f"{(900 - (900 - w[1])) // 60}:{w[1] % 60:02d}-{w[0] // 60}:{w[0] % 60:02d} left",
            lo=.80, hi=.90, win=w, cond=c53)
    add("Calm", "no calm check", lo=.80, hi=.90)
    for x in (20, 30, 40, 75, 100):
        add("Calm", f"3-min range < ${x}", lo=.80, hi=.90, cond=calm(180, x))
    for x in (30, 40, 53, 75, 100):
        add("Calm", f"5-min range < ${x}", lo=.80, hi=.90, cond=calm(300, x))
    for x in (30, 53):
        add("Calm", f"3-min < $53 and 5-min < ${x + 22}", lo=.80, hi=.90, cond=both(c53, calm(300, x + 22)))
    add("Crossing", "never crossed the strike since open", lo=.80, hi=.90, cond=both(c53, no_cross()))
    for lb in (120, 180, 300, 480):
        add("Crossing", f"no strike cross in last {lb // 60}:{lb % 60:02d}", lo=.80, hi=.90,
            cond=both(c53, no_cross(lookback=lb)))
    add("Crossing", "no cross since 10:00 left", lo=.80, hi=.90, cond=both(c53, no_cross(since_left=600)))
    add("Trend", "leader price not down >= 3c in last 60s", lo=.80, hi=.90, cond=both(c53, price_not_falling()))
    add("Trend", "leader price up >= 2c in last 60s", lo=.80, hi=.90, cond=both(c53, price_rising()))
    add("Trend", "gap not shrinking by >= $10 in last 60s", lo=.80, hi=.90, cond=both(c53, gap_not_shrinking()))
    for r in (.08, .10, .15):
        add("Anti-spike", f"skip if leader price rose >= {round(r * 100)}c in last 60s", lo=.80, hi=.90,
            cond=both(c53, not_spiking(rise=r)))
    add("Anti-spike", "skip if gap grew >= $10 in last 60s", lo=.80, hi=.90, cond=both(c53, gap_not_jumping()))
    add("Anti-spike", "skip if price rose >= 10c in last 30s", lo=.80, hi=.90,
        cond=both(c53, not_spiking(back=30, rise=.10)))
    add("Anti-spike", "no calm check, skip if price rose >= 10c in 60s", lo=.80, hi=.90, cond=not_spiking())
    add("Combo", "anti-spike 10c + no cross last 3:00", lo=.80, hi=.90,
        cond=both(c53, not_spiking(), no_cross(lookback=180)))
    for lo, hi in ((.80, .85), (.85, .90), (.82, .90), (.80, .88)):
        add("Price", f"{round(lo * 100)}-{round(hi * 100)}c", lo=lo, hi=hi, cond=c53)
    add("Combo", "gap >= $30 + no cross last 3:00", lo=.80, hi=.90, cond=both(c53, gap_min(30), no_cross(lookback=180)))
    add("Combo", "5-min < $75 + no cross last 5:00", lo=.80, hi=.90, cond=both(c53, calm(300, 75), no_cross(lookback=300)))
    add("Combo", "gap >= $20 + price not falling", lo=.80, hi=.90, cond=both(c53, gap_min(20), price_not_falling()))
    return v


def sniper_variants():
    v = {"Sniper live (|gap| < $20 at 1:00 left, 50-95c)": (sniper_rule, {})}
    for g in (10, 15, 30):
        v[f"Sniper gap < ${g}"] = (sniper_rule, dict(maxgap=g))
    for t in (90, 45, 30):
        v[f"Sniper at {t}s left"] = (sniper_rule, dict(left=t))
    v["Sniper no cross in last 3:00"] = (sniper_rule, dict(cond=no_cross(lookback=180)))
    v["Sniper never crossed since open"] = (sniper_rule, dict(cond=no_cross()))
    v["Sniper 3-min range < $53"] = (sniper_rule, dict(cond=calm(180, 53)))
    v["Sniper 60-95c"] = (sniper_rule, dict(lo=.60))
    v["Sniper 70-95c"] = (sniper_rule, dict(lo=.70))
    return v


def run_rules(ms, half, variants):
    rec = []
    for m in ms:
        for name, (fn, kw) in variants.items():
            hit = fn(m, **kw)
            if hit is None:
                continue
            i, side, p = hit
            won = side == m.result
            p2 = min(round(p + .02, 2), kw.get("hi", .95))
            rec.append(dict(variant=name, ticker=m.ticker, idx=i, left=900 - m.sec[i], side=side, price=p,
                            gap=abs(m.spot[i] - m.strike), won=int(won), net=net(won, p), net_buf2=net(won, p2),
                            half=half[m.ticker], day=m.day, hour=m.hour))
    return pd.DataFrame(rec)


def versus(df, base):
    b = df[df.variant == base].set_index("ticker")
    out = []
    for name, g in df.groupby("variant", sort=False):
        v = g.set_index("ticker")
        s = summ(g)
        s2 = summ(g, "net_buf2")
        lost = b[b.won == 0].index
        won = b[b.won == 1].index
        avoided = sum(1 for t in lost if t not in v.index or v.loc[t, "won"] == 1)
        given = sum(1 for t in won if t not in v.index or v.loc[t, "won"] == 0)
        out.append(dict(variant=name, **s, net_buf2=s2.get("net_c"), losses=int(s["n"] - g.won.sum()),
                        base_losses_avoided=avoided, base_wins_given_up=given,
                        net_change_c=g.net.sum() - b.net.sum()))
    return pd.DataFrame(out)


def stop_losses(ms_by, trades, stops=(.30, .40, .50, .60, .70)):
    rec = []
    for _, t in trades.iterrows():
        m = ms_by[t.ticker]
        after = np.flatnonzero(m.valid & (m.sec > m.sec[int(t.idx)]))
        for s in stops:
            out = None
            for k in after:
                b = m.side_bid(k, t.side)
                if b <= s + 1e-9:
                    out = b
                    break
            res = t.net if out is None else round(100 * out) - round(100 * t.price) - fee(t.price) - fee(out)
            rec.append(dict(stop=s, ticker=t.ticker, exited=int(out is not None), won=t.won, net=res,
                            half=t.half, day=t.day, held_net=t.net))
    return pd.DataFrame(rec)


def features(m, i, side):
    k60 = m.lag(i, 60)
    return dict(gap=abs(m.spot[i] - m.strike), range3=m.rng(i, 180), range5=m.rng(i, 300),
                crosses_open=m.crosses(i, 0), crosses_5m=m.crosses(i, m.sec[i] - 300),
                crosses_3m=m.crosses(i, m.sec[i] - 180),
                price_chg60=(m.side_price(i, side) - m.side_price(k60, side)) * 100 if k60 is not None else np.nan,
                gap_chg60=(abs(m.spot[i] - m.strike) - abs(m.spot[k60] - m.strike)) if k60 is not None else np.nan)


def live_late(ms_by, orders):
    rec = []
    for t, kind, rule, d, pc, filled, pnl, created, outcome in orders:
        if kind == "opening" or t not in ms_by:
            continue
        m = ms_by[t]
        sec = float(created) - m.open
        i = m.at_or_before(sec)
        if i is None:
            continue
        side = {"UP": "yes", "DOWN": "no"}.get(str(d).upper(), str(d).lower())
        after = np.flatnonzero(m.valid & (m.sec > sec))
        adverse = [k for k in after if (m.spot[k] - m.strike) * (1 if side == "yes" else -1) < 0]
        lastk = after[-1] if len(after) else i
        name = {"leader": "Late 80", "sniper": "Sniper", "leader70": "Late 70"}.get(rule, "Late (pre-label)")
        rec.append(dict(ticker=t, rule=name, side=side, price_c=float(pc), contracts=float(filled), pnl=float(pnl),
                        won=int(float(pnl) > 0), entry_pst=str(pd.Timestamp(float(created), unit="s", tz=PST))[:16],
                        left_s=round(900 - sec), spot_gap_signed=float((m.spot[i] - m.strike) * (1 if side == "yes" else -1)),
                        first_adverse_left=round(900 - m.sec[adverse[0]]) if adverse else None,
                        last_seen_gap=float((m.spot[lastk] - m.strike) * (1 if side == "yes" else -1)),
                        **features(m, i, side)))
    return pd.DataFrame(rec)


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
    ms_by = {m.ticker: m for m in ms}
    late_ms = [m for m in ms if m.late]
    half_all, half_late = halves(ms), halves(late_ms)
    out = a.output
    out.mkdir(parents=True, exist_ok=True)
    cov = dict(markets=len(ms), late_markets=len(late_ms), first_pst=str(pd.Timestamp(min(m.open for m in ms), unit="s", tz=PST)),
               last_pst=str(pd.Timestamp(max(m.open for m in ms), unit="s", tz=PST)),
               late_first_pst=str(pd.Timestamp(min(m.open for m in late_ms), unit="s", tz=PST)),
               candle_minutes=len(ext), candle_failures=len(fails))
    print(cov, flush=True)

    g = grid(ms, half_all)
    # Late marks use the late-universe halves so both halves have data.
    g.loc[g.t > 120, "half"] = g.loc[g.t > 120, "ticker"].map(half_late)
    g.to_csv(out / "minute-grid.csv.gz", index=False, compression="gzip")
    lead, trail = g[g.kind == "leader"], g[g.kind == "trailer"]
    cell_table(lead, ["t", "gap_band"]).to_csv(out / "map-time-gap.csv", index=False)
    cell_table(lead, ["t", "price_band"]).to_csv(out / "map-time-price.csv", index=False)
    best = cell_table(lead, ["t", "gap_band", "price_band"])
    best.to_csv(out / "map-time-gap-price.csv", index=False)
    cell_table(trail, ["t", "trail_band"]).to_csv(out / "reversal-time-price.csv", index=False)
    cell_table(trail[trail.t >= 180], ["t", "trail_band", "calm"]).to_csv(out / "reversal-late-calm.csv", index=False)

    lk, names = lockout_study(ms, half_all, c, results_by_open)
    lk.to_csv(out / "lockout-trades.csv", index=False)
    lrows = []
    for name in names:
        s = lk[(lk.cfg == name) & (lk.traded == 1)]
        kept = s[s.skip == ""]
        lrows.append(dict(cfg=name, **{f"raw_{k}": v for k, v in summ(s).items()},
                          **{f"skip_{k}": v for k, v in summ(kept).items()}))
    pd.DataFrame(lrows).to_csv(out / "lockout-variants.csv", index=False)
    live_t = set(lk[(lk.cfg == names[0]) & (lk.traded == 1)].ticker)
    blocked = lk[(lk.cfg == names[1]) & (lk.traded == 1) & ~lk.ticker.isin(live_t)]
    blocked.to_csv(out / "lockout-blocked.csv", index=False)

    lv = late_variants()
    lr = run_rules(late_ms, half_late, lv)
    lr.to_csv(out / "late80-trades.csv.gz", index=False, compression="gzip")
    base = list(lv)[0]
    versus(lr, base).to_csv(out / "late80-protections.csv", index=False)
    sv = sniper_variants()
    sr = run_rules(late_ms, half_late, sv)
    versus(sr, list(sv)[0]).to_csv(out / "sniper-variants.csv", index=False)
    stop_losses(ms_by, lr[lr.variant == base]).to_csv(out / "late80-stoploss.csv", index=False)
    bt = lr[lr.variant == base].copy()
    feats = pd.DataFrame([features(ms_by[r.ticker], int(r.idx), r.side) for _, r in bt.iterrows()], index=bt.index)
    bt = bt.join(feats.drop(columns=["gap"]))
    bt.to_csv(out / "late80-base-features.csv", index=False)
    ll = live_late(ms_by, orders)
    ll.to_csv(out / "live-late-trades.csv", index=False)
    path_rows = []
    for _, r in ll[ll.won == 0].iterrows():
        m, sgn = ms_by[r.ticker], (1 if r.side == "yes" else -1)
        for k in np.flatnonzero(m.spot > 0):
            path_rows.append(dict(ticker=r.ticker, left=900 - m.sec[k], signed_gap=sgn * (m.spot[k] - m.strike)))
    pd.DataFrame(path_rows).to_csv(out / "loss-paths.csv", index=False)
    (out / "minute-coverage.json").write_text(json.dumps(cov, indent=2))
    print("done", len(g), len(lk), len(lr), len(ll))


if __name__ == "__main__":
    main()
