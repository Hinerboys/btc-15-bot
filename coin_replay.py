"""Read-only replay of the BTC entry rules on the collector's ETH/SOL/XRP 15-minute data.

Usage: RESEARCH_DB_URL=<postgres url> python coin_replay.py
Opens a read-only session and never writes. One contract per trade; net = payout - ceil(ask) - taker fee,
fee = ceil(7 * p * (1 - p)) cents (Kalshi's ceil(0.07 * C * P * (1 - P)) for C = 1). Halves split each
coin's settled markets by close time. Primary columns apply the live 2-cent spread guard.

Cadence limits: open snapshots are ~6 s apart (0-120 s), late snapshots ~30 s apart (120-870 s). The calm
filter therefore uses every late spot in the prior 180 s (at least 6) instead of BTC's 20 one-second spots,
and the sniper takes the late snapshot nearest 60 s to close within +/-15 s.
"""
import math
import os
from collections import defaultdict
from decimal import Decimal

import psycopg2

SERIES = ("KXETH15M", "KXSOL15M", "KXXRP15M")
BTC_EARLY_GAP, BTC_CALM_RANGE, BTC_SNIPER_GAP = Decimal(35), Decimal(53), Decimal(20)
MAX_SPREAD = 2


def cents(x, up):
    v = Decimal(x) * 100
    return int(math.ceil(v)) if up else int(math.floor(v))


def fee(price):
    p = Decimal(price) / 100
    return int(math.ceil(Decimal(7) * p * (1 - p) - Decimal("1e-9")))


def quote(snap, strike):
    """Leader side, its taker price in cents, and whether the book passes the spread guard."""
    if snap["spot"] is None or snap["spot"] == strike or snap["yes_bid"] is None or snap["yes_ask"] is None:
        return None
    bid, ask = cents(snap["yes_bid"], False), cents(snap["yes_ask"], True)
    if not (0 < bid < ask < 100):
        return None
    up = snap["spot"] > strike
    price = ask if up else 100 - bid
    return ("yes" if up else "no"), price, ask - bid <= MAX_SPREAD


def load(cur):
    cur.execute("SELECT series, ticker, strike, result, expiration_value, close_time FROM collector.markets "
                "WHERE result IN ('yes', 'no') AND series = ANY(%s) AND strike IS NOT NULL ORDER BY close_time",
                (list(SERIES),))
    markets = {r[1]: dict(series=r[0], ticker=r[1], strike=r[2], result=r[3], final=r[4], snaps=[])
               for r in cur.fetchall()}
    cur.execute("SELECT ticker, seconds_from_open, spot, yes_bid, yes_ask, spot_age_s FROM collector.snapshots "
                "WHERE series = ANY(%s) AND error IS NULL ORDER BY ticker, seconds_from_open", (list(SERIES),))
    for t, at, spot, bid, ask, age in cur.fetchall():
        if t in markets and (age is None or 0 <= age <= 15):
            markets[t]["snaps"].append(dict(at=at, spot=spot, yes_bid=bid, yes_ask=ask))
    return markets


def early(m, gap):
    """1:00 scan: lockout if the leader's ask exceeded 70c at 5-60 s (BTC's cap); enter at ~60 s with |spot-strike| >= gap, 40-69c."""
    k = m["strike"]
    for s in m["snaps"]:
        if 5 <= s["at"] <= 60:
            q = quote(s, k)
            if q and q[1] > 70:
                return None
    near = [s for s in m["snaps"] if 55 <= s["at"] <= 75]
    if not near:
        return None
    s = min(near, key=lambda s: abs(s["at"] - 60))
    q = quote(s, k)
    if q and abs(s["spot"] - k) >= gap and 40 <= q[1] <= 69:
        return q
    return None


def leader(m, lo, hi, start_left, end_left, calm=None):
    k = m["strike"]
    for s in m["snaps"]:
        if 900 - start_left <= s["at"] <= 900 - end_left:
            q = quote(s, k)
            if not q or not lo <= q[1] <= hi:
                continue
            if calm is not None:
                pts = [p["spot"] for p in m["snaps"] if s["at"] - 180 <= p["at"] <= s["at"] and p["spot"]]
                if len(pts) < 6 or max(pts) - min(pts) >= calm:
                    continue
            return q
    return None


def sniper(m, gap):
    near = [s for s in m["snaps"] if abs(s["at"] - 840) <= 15]
    if not near:
        return None
    s = min(near, key=lambda s: abs(s["at"] - 840))
    q = quote(s, m["strike"])
    if q and abs(s["spot"] - m["strike"]) < gap and 50 <= q[1] <= 95:
        return q
    return None


def summarize(trades, guarded=True):
    rows = [(side == res, price) for side, price, ok, res, half in trades if ok or not guarded]
    if not rows:
        return 0, None, None
    wins = sum(w for w, _ in rows)
    net = sum((100 if w else 0) - p - fee(p) for w, p in rows) / len(rows)
    return len(rows), 100 * wins / len(rows), net


def main():
    with psycopg2.connect(os.environ["RESEARCH_DB_URL"], connect_timeout=10) as conn:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            markets = load(cur)
    by_coin = defaultdict(list)
    for m in markets.values():
        by_coin[m["series"]].append(m)
    print("coin | settled markets | median |15-min move| (USD)")
    for series in SERIES:
        ms = by_coin[series]
        moves = sorted(abs(m["final"] - m["strike"]) for m in ms if m["final"] is not None)
        print(f"{series} | {len(ms)} | {moves[len(moves) // 2]:.6f}")
    print()
    print("coin | rule | n | win % | net c/contract | 1st half n / net | 2nd half n / net | net without spread guard (n)")
    for series in SERIES:
        ms = by_coin[series]
        half = len(ms) // 2
        unit = {"KXETH15M": Decimal("1.1428"), "KXSOL15M": Decimal("0.0482"), "KXXRP15M": Decimal("0.0006")}[series]
        ratio = unit / BTC_EARLY_GAP
        rules = {}
        for mult in (Decimal("0.5"), Decimal(1), Decimal("1.5"), Decimal(2)):
            g = unit * mult
            rules[f"early 1:00 gap {mult}x ({g.normalize()})"] = lambda m, g=g: early(m, g)
        rules["Late 80 non-calm"] = lambda m: leader(m, 80, 90, 300, 120)
        calm = BTC_CALM_RANGE * ratio
        rules[f"Late 80 calm (<{calm:.6f})"] = lambda m: leader(m, 80, 90, 300, 120, calm)
        rules["Late 70 (90-45 s left)"] = lambda m: leader(m, 70, 80, 90, 45)
        for mult in (Decimal(1), Decimal(2)):
            g = BTC_SNIPER_GAP * ratio * mult
            rules[f"sniper gap {mult}x (<{g:.6f})"] = lambda m, g=g: sniper(m, g)
        for name, fn in rules.items():
            trades = []
            for i, m in enumerate(ms):
                q = fn(m)
                if q:
                    trades.append((q[0], q[1], q[2], m["result"], i < half))
            n, win, net = summarize(trades)
            h1 = summarize([t for t in trades if t[4]])
            h2 = summarize([t for t in trades if not t[4]])
            raw = summarize(trades, guarded=False)
            fmt = lambda s: f"{s[0]} / {s[2]:+.2f}" if s[0] else "0 / -"
            print(f"{series} | {name} | {n} | {win:.1f} | {net:+.2f} | {fmt(h1)} | {fmt(h2)} | "
                  f"{raw[2]:+.2f} ({raw[0]})" if n else f"{series} | {name} | 0 | - | - | - | - | "
                  + (f"{raw[2]:+.2f} ({raw[0]})" if raw[0] else "-"))


if __name__ == "__main__":
    main()
