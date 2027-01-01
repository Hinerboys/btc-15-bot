"""Read-only BTC study. Run: python btc_strategy_study.py --output <session files folder>."""
import argparse
import itertools
import json
import math
import time
import urllib.request
import winreg
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg2


PST = timezone(timedelta(hours=-8), "PST")
LATE_START = datetime(2026, 12, 28, 19, 30, tzinfo=PST).timestamp()
GAPS = [15, 25, 35, 50, 75, 100]
EARLY_BANDS = [(40, 70), (40, 49.9999), (50, 54.9999), (55, 59.9999),
               (60, 64.9999), (65, 69.9999), (70, 74.9999)]
LATE_BANDS = [(70, 80), (80, 90), (90, 95), (95, 99)]
REGIMES = ["range3", "range15", "range60", "vol3", "vol15", "vol60", "trend60"]
EPS = 1e-7


def epoch(value):
    return pd.Timestamp(value).timestamp() if pd.notna(value) else np.nan


def num(value):
    return float(value) if value is not None else np.nan


def read(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def inputs(conn):
    m = read(conn, """SELECT ticker,open_time,close_time,result,settled_seen_at,target_price
                      FROM public.markets WHERE ticker LIKE 'KXBTC15M-%' ORDER BY open_time""")
    s = read(conn, """SELECT ticker,seconds_from_open,yes_bid,yes_ask,spot,strike,strike_known,
                      spot_age_s,error,yes_bid_size,yes_ask_size,spot_time FROM public.snapshots
                      WHERE kind='open' AND ticker LIKE 'KXBTC15M-%' ORDER BY ticker,seconds_from_open""")
    o = read(conn, """SELECT o.ticker,o.entry_kind,o.late_rule,o.price_cents,o.filled,o.pnl,o.fees,
                      o.created_at,o.outcome,o.status,o.mode,o.result,o.client_order_id,
                      sum(f.price*f.contracts)/nullif(sum(f.contracts),0) AS vwap
                      FROM public.trader_orders o LEFT JOIN public.trader_fills f USING(client_order_id)
                      WHERE o.ticker LIKE 'KXBTC15M-%' GROUP BY o.client_order_id""")
    p = {}
    for table in ("paper_observations", "paper_late_observations"):
        p[table] = read(conn, f"SELECT experiment,ticker,payload FROM research.{table}")
    h = read(conn, """SELECT ticker,(payload->>'open_ts')::bigint,(payload->>'close_ts')::bigint,
                   payload->>'result',(payload->>'strike')::float,(payload->>'settlement_ts')::bigint
                   FROM research.market_history WHERE ticker LIKE 'KXBTC15M-%'
                   AND payload->>'result' IN ('yes','no') ORDER BY 2""")
    q = read(conn, """SELECT q.ticker,q.end_ts,
                    coalesce((r->'yes_bid'->>'close_dollars')::float,(r->'yes_bid'->>'close')::float),
                    coalesce((r->'yes_ask'->>'close_dollars')::float,(r->'yes_ask'->>'close')::float)
                    FROM research.opening_quotes q JOIN research.market_history m USING(ticker)
                    CROSS JOIN LATERAL (SELECT (q.payload->>'raw')::jsonb AS r) raw
                    WHERE q.ticker LIKE 'KXBTC15M-%'
                    AND q.end_ts IN ((m.payload->>'open_ts')::bigint+60,(m.payload->>'open_ts')::bigint+120)""")
    c = read(conn, """SELECT ts,(payload->>'low')::float,(payload->>'high')::float,
                      (payload->>'close')::float FROM research.candle_history ORDER BY ts""")
    v = read(conn, """SELECT ticker,rule,reason,execution_status,execution_reason,
                      captured_at,ask,spot,strike,spot_range FROM public.late_entry_verdicts
                      WHERE ticker LIKE 'KXBTC15M-%'""")
    f = read(conn, """SELECT ticker,buy_mark_s,entry_eligible,direction,would_skip,
                      fired,unavailable,streak_source FROM public.skip_filter_shadow
                      WHERE ticker LIKE 'KXBTC15M-%'""")
    return m, s, o, p, h, q, c, v, f


def public_candles(start, end):
    rows = []
    failures = []
    for lo in range(start, end, 240 * 60):
        hi = min(end, lo + 240 * 60)
        start_iso, end_iso = (datetime.fromtimestamp(t, timezone.utc).isoformat() for t in (lo, hi))
        url = ("https://api.exchange.coinbase.com/products/BTC-USD/candles?"
               f"granularity=60&start={start_iso.replace('+00:00', 'Z')}&end={end_iso.replace('+00:00', 'Z')}")
        for attempt in range(2):
            try:
                request = urllib.request.Request(url, headers={"User-Agent":"btc15-study/1.0"})
                with urllib.request.urlopen(request, timeout=6) as response:
                    data = json.load(response)
                rows.extend((t, low, high, close) for t, low, high, _, close, _ in data if lo <= t < hi)
                break
            except (OSError, ValueError) as exc:
                if attempt:
                    failures.append([lo, type(exc).__name__])
            time.sleep(.25)
        if len(failures) >= 3 and not rows:
            break
    return rows, failures


def candles(rows):
    c = pd.DataFrame(rows, columns=["t", "lo", "hi", "close"]).drop_duplicates("t", keep="last").set_index("t")
    c = c.reindex(range(int(c.index.min()), int(c.index.max()) + 60, 60))
    for n in (3, 15, 60, 180):
        c[f"hi{n}"] = c.hi.rolling(n).max()
        c[f"lo{n}"] = c.lo.rolling(n).min()
        c[f"range{n}"] = c[f"hi{n}"] - c[f"lo{n}"]
        if n < 180:
            c[f"vol{n}"] = np.log(c.close).diff().rolling(n).std() * 10000
    c["past60"] = c.close.shift(60)
    return c.to_dict("index")


def regime(c, at, spot):
    if not np.isfinite(at):
        return {k: np.nan for k in REGIMES + ["trend_signed", "range_pos"]}
    row = c.get(int(at // 60 * 60) - 60, {})
    lo, hi = row.get("lo180", np.nan), row.get("hi180", np.nan)
    low, high = min(lo, spot), max(hi, spot)
    signed = spot - row.get("past60", np.nan)
    return {**{k: row.get(k, np.nan) for k in REGIMES}, "trend60": abs(signed),
            "trend_signed": signed, "range_pos": (spot-low)/(high-low) if high > low else np.nan}


def fee_cents(c, p):
    return math.ceil(7 * c * p * (1-p) - 1e-10)


def within(x, lo, hi):
    return np.isfinite(x) and lo-EPS <= x <= hi+EPS


def direction(gap):
    return "yes" if gap > 0 else "no"


class Study:
    def __init__(self, c):
        self.c = c
        self.rows = []
        self.universe = Counter()
        self.days = {}
        self.regimes = {}
        self.rules = set()

    def feature(self, when, spot):
        key = (when, spot)
        if key not in self.regimes:
            self.regimes[key] = regime(self.c, when, spot)
        return self.regimes[key]

    def add(self, src, name, m, sec, side, p, gap=np.nan, spot=np.nan,
            width=np.nan, buffer=0, cap=100, size=np.nan, net=None, count=1, fees=None):
        ticker, op, cl, result, *_ = m
        self.rules.add((src, name, buffer))
        if side not in ("yes", "no") or not 0 < p < 1:
            return
        t = op + sec
        if t not in self.days:
            self.days[t] = datetime.fromtimestamp(t, PST)
        d = self.days[t]
        win = side == result
        limit_base = math.ceil(p*100-EPS)/100 if src.endswith("replay") or src.endswith("sensitivity") else p
        entry = min(limit_base+buffer/100, cap/100)
        fee = fee_cents(1, entry) if fees is None else fees
        pnl = 100*float(win)-100*entry-fee if net is None else net
        self.rows.append(dict(source=src, strategy=name, buffer=buffer, ticker=ticker, ts=t,
                              date=d.date().isoformat(), weekday=d.strftime("%a"), hour=d.hour,
                              block=f"{4*(d.hour//4):02d}:00-{4*(d.hour//4)+4:02d}:00",
                              price=100*p, entry=100*entry, gap=abs(gap), left=cl-t, width=width,
                              net=pnl, count=count, fee=fee, win=win, size=size,
                              **self.feature(t, spot)))

    def opening(self, m, snapshots, past):
        src = "Early replay"
        checks = {}
        proxy = {}
        for t in range(5, 121, 5):
            for pool, lo, hi in [(checks,t,t+2), (proxy,t-5-EPS,t+EPS)]:
                rows = [r for r in snapshots if lo <= r[0] < hi and np.isfinite(r[3])]
                if not rows:
                    continue
                r = rows[0] if pool is checks else rows[-1]
                sec, bid, ask, spot, strike, known, age, err, bs, az, _ = r
                max_age = 15 if pool is checks else 5
                if known and not err and spot > 0 and strike > 0 and 0 < bid < ask < 1 and within(age, 0, max_age):
                    g = spot-strike
                    checks_row = (sec, spot, g, ask if g > 0 else 1-bid, az if g > 0 else bs)
                    pool[t] = checks_row
        for method, ch in [(src, checks), ("Early as-of sensitivity", proxy)]:
            for mark in (60, 90, 120):
                if mark not in ch:
                    continue
                sec, spot, g, price, size = ch[mark]
                prev = [ch.get(i) for i in range(5,61,5)]
                locked = all(r is not None for r in prev)
                maximum = max(r[3] for r in prev) if locked else np.inf
                for gap, lock, (lo, hi) in itertools.product(GAPS, (0,65,70,75), EARLY_BANDS):
                    name = f"g{gap} t{mark} L{lock or '-'} p{lo}-{round(hi):g}" + ("x" if hi%1 else "")
                    for b in (0,2):
                        self.rules.add((method,name,b))
                    if abs(g)+EPS < gap or (lock and maximum*100 > lock+EPS) or not within(price*100,lo,hi):
                        continue
                    for b in (0,2):
                        # The sub-band is an observed-price stratum, not an execution cap.
                        self.add(method,name,m,sec,direction(g),price,g,spot,buffer=b,cap=75 if lo == 70 else 70,size=size)
            for gap,lock in itertools.product(GAPS,(65,70,75)):
                name = f"g{gap} first60/90/120 L{lock} p40-70"
                for b in (0,2):
                    self.rules.add((method,name,b))
                if not all(i in ch and ch[i][3]*100<=lock+EPS for i in range(5,61,5)):
                    continue
                for mark in (60,90,120):
                    if mark not in ch:
                        break
                    sec,spot,g,price,size=ch[mark]
                    if abs(g)>=gap and within(price*100,40,70):
                        for b in (0,2):
                            self.add(method,name,m,sec,direction(g),price,g,spot,buffer=b,cap=70,size=size)
                        break
        if 60 not in checks:
            return
        sec, spot, g, price, size = checks[60]
        feat = self.feature(m[1]+sec,spot)
        side = direction(g)
        streak = next((i for i, r in enumerate(past) if r not in (side,None)), len(past))
        # A missing result cannot complete a same-side streak.
        streak = min(streak, next((i for i,r in enumerate(past) if r is None),len(past)))
        edge = feat["range_pos"] >= .8 if side == "yes" else feat["range_pos"] <= .2
        trend = (1 if side == "yes" else -1)*feat["trend_signed"] > 360
        for name, passed in [("none",True), ("range20",not edge), ("trend360",not trend),
                             *[(f"streak{k}", streak<k) for k in (3,4,5)],
                             *[(f"combined{k}", streak<k and not edge and not trend) for k in (3,4,5)],
                             ("streak3_no55_60",streak<3 and not (55 <= price*100+EPS < 60)),
                             ("streak3_gap50",streak<3 and abs(g)>=50)]:
            for b in (0,2):
                label = f"g35 t60 L70 skip:{name}"
                self.rules.add((src,label,b))
                if all(i in checks and checks[i][3]*100<=70+EPS for i in range(5,61,5)) and abs(g)>=35 and within(price*100,40,70) and passed:
                    self.add(src,label,m,sec,side,price,g,spot,buffer=b,cap=70,size=size)

    def late(self, m, snapshots):
        src = "Late replay"
        duration = m[2]-m[1]
        rows = [r for r in snapshots if 0 <= r[0] <= duration and r[3] > 0]
        strike_rows = [(r[0],r[4]) for r in snapshots if r[5] and r[4]>0]
        if not rows or rows[-1][0] <= 750 or not strike_rows:
            return
        strike_sec, first_strike = strike_rows[0]
        self.universe[src] += 1
        secs = np.array([r[0] for r in rows])
        spots = np.array([r[3] for r in rows])
        lead = []
        for i, (sec,bid,ask,spot,_,_,_,_,bs,az,_) in enumerate(rows):
            left = duration-sec
            if sec < strike_sec or not 23 <= left <= 307:
                continue
            j = np.searchsorted(secs,sec-180)
            width = np.ptp(spots[j:i+1]) if i-j+1>=20 and secs[j] <= sec-170 else np.nan
            gap = spot-first_strike
            lead.append((left,sec,spot,gap,ask if gap>0 else 1-bid,
                         1-bid if gap>0 else ask,width,az if gap>0 else bs,bs if gap>0 else az))

        def place(name,r,cap,reverse=False,passed=True):
            for b in (0,2):
                self.rules.add((src,name,b))
                if r is not None and passed and r[3] != 0:
                    _, sec, spot, gap, p, other, width, size, other_size = r
                    self.add(src,name,m,sec,direction(-gap if reverse else gap),
                             other if reverse else p,gap,spot,width,b,cap,other_size if reverse else size)

        def point(target):
            return min((r for r in lead if abs(r[0]-target)<=6),key=lambda r:(abs(r[0]-target),r[1]),default=None)

        for (lo,hi), (start,end), reg in itertools.product(LATE_BANDS,[(300,120),(300,240),(90,45)],["any","calm","non-calm"]):
            r = next((r for r in lead if end <= r[0] <= start and r[3]!=0 and within(100*r[4],lo,hi)
                      and (reg=="any" or (np.isfinite(r[6]) and ((r[6]<53)==(reg=="calm"))))),None)
            place(f"Leader {lo}-{hi} {start}-{end}s {reg}",r,hi)
        for t in range(300,29,-30):
            r = point(t)
            for lo,hi in LATE_BANDS:
                place(f"Leader {lo}-{hi} @{t}s",r,hi,passed=r is not None and within(r[4]*100,lo,hi))
        for t,(lo,hi) in itertools.product(range(300,59,-60),[(5,20),(20,30),(30,45),(45,60)]):
            r = point(t)
            place(f"Trailer {lo}-{hi} @{t}s",r,hi,True,r is not None and within(r[5]*100,lo,hi))
        for t,gap in itertools.product((90,60,45,30),(10,20,30,40)):
            r = point(t)
            place(f"Sniper g{gap} @{t}s",r,95,passed=r is not None and abs(r[3])<gap and within(r[4]*100,50,95))


def summarize(g):
    n = len(g)
    w = g.win.mean()
    z = 1.959963984540054
    mid = (w+z*z/(2*n))/(1+z*z/n)
    rad = z*math.sqrt(w*(1-w)/n+z*z/(4*n*n))/(1+z*z/n)
    total = g.net.sum()
    count = g["count"].sum()
    return dict(n=n, days=g.date.nunique(), contracts=count, wins=int(g.win.sum()),
                win_pct=100*w, wilson_lo=100*(mid-rad), wilson_hi=100*(mid+rad),
                net_c=total/count, net_dollars=total/100, fees_dollars=g.fee.sum()/100)


def cuts(df, rules):
    frames = []
    id_cols = ["source","strategy","buffer"]
    df = df.assign(all="all",weekday_hour=df.weekday+" "+df.hour.astype(str).str.zfill(2))
    for dim in ("all","weekday","hour","weekday_hour","block","gap_band","time_band","price_band","late_regime",*REGIMES):
        keys = [*id_cols,dim]
        gb = dict(observed=True,sort=False)
        groups = df.groupby(keys,**gb)
        stats = groups.agg(n=("win","size"),days=("date","nunique"),contracts=("count","sum"),
                           wins=("win","sum"),net_dollars=("net","sum"),fees_dollars=("fee","sum"))
        rates = stats.wins/stats.n
        z = 1.959963984540054
        mid = (rates+z*z/(2*stats.n))/(1+z*z/stats.n)
        rad = z*np.sqrt(rates*(1-rates)/stats.n+z*z/(4*stats.n**2))/(1+z*z/stats.n)
        stats = stats.assign(win_pct=100*rates,wilson_lo=100*(mid-rad),wilson_hi=100*(mid+rad),
                             net_c=stats.net_dollars/stats.contracts,net_dollars=stats.net_dollars/100,
                             fees_dollars=stats.fees_dollars/100)
        for period in ("first","second"):
            part = df[df.period.eq(period)].groupby(keys,**gb).agg(
                n=("win","size"),days=("date","nunique"),net_dollars=("net","sum"),contracts=("count","sum"))
            part = part.assign(net_c=part.net_dollars/part.contracts,net_dollars=part.net_dollars/100)
            stats = stats.join(part.drop(columns="contracts").add_prefix(f"{period}_"))
        frames.append(stats.reset_index().rename(columns={dim:"value"}).assign(cut=dim))
    missing = rules-set(frames[0][id_cols].itertuples(index=False,name=None))
    if missing:
        frames.append(pd.DataFrame(sorted(missing),columns=id_cols).assign(cut="all",value="all",n=0))
    return pd.concat(frames,ignore_index=True)


def evaluate(data, out):
    m,s,o,p,h,q,c,v,f = data
    markets = {r[0]:(r[0],epoch(r[1]),epoch(r[2]),r[3],epoch(r[4]),num(r[5])) for r in m}
    hist = {r[0]:r for r in h}
    quotes = {(ticker,t):(num(bid),num(ask)) for ticker,t,bid,ask in q}
    first = min(r[1] for r in markets.values())
    last = max(r[2] for r in markets.values())
    external, gaps = public_candles(max(int(first)-10800,int(max(x[0] for x in c))+60),int(last))
    c = candles(c+external)
    study = Study(c)
    by_open = {r[1]:r for r in markets.values()}
    snapshots = {}
    for ticker,sec,bid,ask,spot,strike,known,age,err,bs,az,st in s:
        snapshots.setdefault(ticker,[]).append((num(sec),num(bid),num(ask),num(spot),
                                                num(strike),known,num(age),err,num(bs),num(az),epoch(st)))
    live_audit = Counter()
    for ticker,kind,rule,price,filled,pnl,fees,created,side,status,mode,result,_,vwap in o:
        if mode!="live":
            continue
        name = rule or ("Early" if kind=="opening" else "Legacy late")
        live_audit[(name,status,"all")] += 1
        live_audit[(name,status,"filled")] += int(num(filled)>0)
        if pnl is None or not num(filled)>0 or result not in ("yes","no"):
            continue
        t = epoch(created)
        market = markets[ticker]
        market = (*market[:3],result,*market[4:])
        sec = t-market[1]
        points = [r for r in snapshots.get(ticker,[]) if r[0]<=sec and r[3]>0 and r[5]]
        spot,gap = (points[-1][3],points[-1][3]-points[-1][4]) if points else (np.nan,np.nan)
        window = [r for r in points if sec-180<=r[0]<=sec]
        width = np.ptp([r[3] for r in window]) if len(window)>=20 and window[0][0]<=sec-170 else np.nan
        study.add("Live fills",name,market,sec,side,num(price)/100,gap,spot,width,
                  net=num(pnl)*100,count=num(filled),fees=num(fees)*100)
        if vwap is not None:
            study.rows[-1]["entry"] = num(vwap)*100
    for market in markets.values():
        ticker,op,cl,result,*_ = market
        if result not in ("yes","no") or ticker not in snapshots:
            continue
        study.universe["Early replay"] += 1
        past = []
        for i in range(1,6):
            older = by_open.get(op-i*900)
            known = older[3] if older and older[4]<=op+60 else None
            if known not in ("yes","no") and i==1 and older:
                close = c.get(int(op)-60,{}).get("close",np.nan)
                known = ("yes" if close>=older[5] else "no") if close>0 and older[5]>0 else None
            past.append(known if known in ("yes","no") else None)
        study.opening(market,snapshots[ticker],past)
        if op>=LATE_START:
            study.late(market,snapshots[ticker])
    paper_coverage = Counter()
    for table, items in p.items():
        for experiment,ticker,payload in items:
            market = markets.get(ticker)
            if not market or market[3] not in ("yes","no"):
                continue
            src = ("Paper late" if table=="paper_late_observations" else f"Paper {experiment}")
            paper_coverage[src] += 1
            for name, a in payload.get("strategies",{}).items():
                study.rules.add((src,name,0))
                price = a.get("simulated_entry")
                if price is None or a.get("direction") not in ("yes","no"):
                    continue
                detail = a.get("entry") or a.get("trigger") or a.get("check") or {}
                sec = detail.get("second")
                if sec is None:
                    fallback = payload.get("quote_at")
                    sec = 180 if "min3" in name else epoch(fallback)-market[1] if fallback else np.nan
                if not np.isfinite(sec):
                    # Preserve scoring even if an old payload did not save its decision time.
                    sec = 60
                study.add(src,name,market,float(sec),a["direction"],num(price),
                          num(detail.get("gap",payload.get("gap"))),
                          num(detail.get("spot",payload.get("spot"))),num(detail.get("range_3m")),
                          size=num(a.get("displayed_size")))
    eligible_h = Counter()
    hist_rules = list(itertools.product(GAPS,EARLY_BANDS,(0,2)))
    for sec,(gap,(lo,hi),b) in itertools.product((60,120),hist_rules):
        study.rules.add(("Archive minute proxy",f"g{gap} t{sec} p{lo}-{round(hi):g}"+("x" if hi%1 else ""),b))
    for ticker,op,cl,result,strike,settled in hist.values():
        if op is None or not strike or not cl or cl-op!=900 or ticker in markets:
            continue
        eligible_h["settled with strike"] += 1
        for sec in (60,120):
            t = op+sec
            spot = c.get(t-60,{}).get("close",np.nan)
            bid,ask = quotes.get((ticker,t),(np.nan,np.nan))
            if not (spot>0 and 0<bid<ask<1):
                continue
            eligible_h[f"usable t{sec}"] += 1
            g = spot-strike
            price = ask if g>0 else 1-bid
            for gap,(lo,hi),b in hist_rules:
                if abs(g)>=gap and within(100*price,lo,hi):
                    study.add("Archive minute proxy",f"g{gap} t{sec} p{lo}-{round(hi):g}"+("x" if hi%1 else ""),
                              (ticker,op,cl,result,settled,strike),sec,direction(g),price,g,spot,
                              buffer=b,cap=75 if lo==70 else 70)
    df = pd.DataFrame(study.rows)
    for k in REGIMES:
        df[f"{k}_raw"] = df[k]
        df[k] = "missing"
    split = {}
    thresholds = {}
    # One chronological boundary per source, not a separately optimized split per arm.
    for src, g in df.groupby("source"):
        start = g.groupby("ticker").ts.min()
        mid = start.median()
        split[src] = datetime.fromtimestamp(mid,PST).isoformat()
        first = g.ticker.map(start)<mid
        df.loc[g.index,"period"] = np.where(first,"first","second")
        unique = g[first].drop_duplicates(["ticker","ts"])
        thresholds[src] = {}
        for k in REGIMES:
            raw = f"{k}_raw"
            cuts_at = unique[raw].dropna().quantile([1/3,2/3]).tolist()
            if len(cuts_at)==2 and all(np.isfinite(cuts_at)) and cuts_at[0]<cuts_at[1]:
                thresholds[src][k] = cuts_at
                df.loc[g.index,k] = np.select([g[raw]<=cuts_at[0],g[raw]<=cuts_at[1],g[raw]>cuts_at[1]],
                                              ["low","mid","high"],default="missing")
            else:
                df.loc[g.index,k] = "missing"
    df["gap_band"] = pd.cut(df.gap,[-.01,10,20,35,50,75,100,np.inf],right=False)
    df["time_band"] = pd.cut(df.left,[0,45,90,120,180,240,300,780,840,901],right=False)
    df["price_band"] = pd.cut(df.price.round(6),[0,40,50,55,60,65,70,75,80,85,90,95,100],right=False)
    df["late_regime"] = np.select([df.width<53,df.width>=53],["calm","non-calm"],default="missing")
    df["entry_hour_pst"] = pd.to_datetime(df.ts,unit="s",utc=True).dt.tz_convert(PST)
    df.drop(columns=["ts"]).to_csv(out/"study-trades.csv.gz",index=False,compression="gzip")
    results = cuts(df,study.rules)
    results.to_csv(out/"strategy-results.csv.gz",index=False,compression="gzip")
    coverage = dict(markets=len(m),settled=sum(r[3] in ("yes","no") for r in m),snapshots=len(s),
                    historical=len(h),historic_quotes=len(q),historical_eligible=dict(eligible_h),
                    collected_proxy=dict(study.universe),paper=dict(paper_coverage),public_minutes=len(external),
                    candle_fetch_failures=[(datetime.fromtimestamp(t,PST).isoformat(),e) for t,e in gaps],
                    split=split,regime_thresholds=thresholds,
                    orders=[[*k,value] for k,value in sorted(live_audit.items())],
                    verdicts=[[*k,n] for k,n in Counter((r[1],r[2],r[3]) for r in v).items()],
                    skip_shadow=[[*k,n] for k,n in Counter((str(r[2]),str(r[4]),str(r[5]),str(r[6])) for r in f).items()],
                    rule_count=len(study.rules), slice_count=len(results))
    (out/"study-coverage.json").write_text(json.dumps(coverage,indent=2),encoding="utf-8")
    print(json.dumps({k:coverage[k] for k in ("historical_eligible","collected_proxy","paper","public_minutes","rule_count","slice_count")}))
    return df, results


def self_test():
    assert fee_cents(1,.70)==2 and fee_cents(100,.70)==147 and fee_cents(1,.99)==1
    assert within(1-.8,.2,.3) and direction(-20)=="no"
    g = pd.DataFrame(dict(win=[True,False],net=[30,-65],count=[1,1],fee=[2,2],date=["a","b"]))
    r = summarize(g)
    assert r["net_c"]==-17.5 and 9<r["wilson_lo"]<10 and 90<r["wilson_hi"]<91
    row = {0:dict(lo180=90,hi180=110,past60=101,range3=10)}
    assert regime(row,60,105)["range_pos"]==.75 and np.isnan(regime(row,59,105)["range3"])
    assert datetime.fromtimestamp(LATE_START,PST).strftime("%d %H:%M")=="28 19:30"


def archived_results(conn, out):
    rows = read(conn, """SELECT run_id,strategy,'all',payload FROM research.strategy_results
                         UNION ALL
                         SELECT run_id,strategy,regime,payload FROM research.regime_results""")
    meta = {r:dict(config=config,folds=folds) for r,config,folds in read(conn, """
        SELECT run_id,payload->'config',CASE WHEN jsonb_typeof(payload->'folds')='array'
        THEN jsonb_array_length(payload->'folds') ELSE 0 END FROM research.runs""")}
    frame = pd.json_normalize([{**metrics,"run_id":run,"strategy":strategy,"regime":regime,
                               **meta.get(run,{})} for run,strategy,regime,metrics in rows])
    frame.to_csv(out/"archived-model-results.csv.gz",index=False,compression="gzip")
    print(f"Archived-model audit: {len(frame)} stored result rows")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--archive-summary-only",action="store_true")
    args = parser.parse_args()
    self_test()
    if args.self_test:
        return
    if args.output is None:
        parser.error("--output is required")
    args.output.mkdir(parents=True,exist_ok=True)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,"Environment") as key:
        url = winreg.QueryValueEx(key,"BTC_DB_URL")[0]
    try:
        conn = psycopg2.connect(url,connect_timeout=10)
        conn.set_session(readonly=True,isolation_level="REPEATABLE READ")
        archived_results(conn,args.output)
        if args.archive_summary_only:
            return
        data = inputs(conn)
    except psycopg2.Error as exc:
        raise SystemExit(f"Read-only database study failed: {type(exc).__name__} (SQLSTATE {exc.pgcode})") from None
    finally:
        if "conn" in locals():
            conn.close()
    evaluate(data,args.output)


if __name__=="__main__":
    main()
