"""Approved side-by-side shadow comparisons and the shadow-only auto mode. Never submits orders.

Inputs are the paper arms already recorded by research.paper / research.late (plus each market's settled
result). Comparisons are read-only. Auto mode re-learns a rule table once per PST day from markets that
settled before that day, then records which arm it *would* use for each later market and contract counts
from AUTO_CONTRACTS. It writes only research.auto_rule_tables and research.auto_shadow_decisions.
AUTO_MODE accepts off or shadow; there is deliberately no live mode here.
"""
import json
import logging
import math
import os
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from research.paper import EXPERIMENT

PST = timezone(timedelta(hours=-8), "PST")
Z = 1.959963984540054

# name -> (baseline arm, [challenger arms]); the baseline is the rule live trades today (or its approved
# replacement) and challengers are the approved alternatives. Sniper has no alternative: it is compared
# with not trading.
COMPARISONS = {
    "Early": ("shadow_early_live_current",
              ["shadow_early_live_cap69", "early5_lockout_gap35_cap70", "shadow_early_cand_gap35_l70_cap69"]),
    "Late 70": ("late_leader_70_80_last90", ["late_leader_70_80_early_calm"]),
    "Late 80": ("late_leader_80_90_calm", ["late_leader_80_90_early_calm"]),
    "Sniper": (None, ["late_sniper_gap20_60s"]),
}
LABELS = {
    "shadow_early_live_current": "Early live today ($35, 1:00, 70c, 2s lockout, skip filter)",
    "shadow_early_live_cap69": "Early live capped at 69c",
    "early5_lockout_gap35_cap70": "Early $35 / 1:00 / 70c lockout, no skip filter",
    "shadow_early_cand_gap35_l70_cap69": "Early $35 / 1:00 / 70c lockout, 69c cap, no skip filter",
    "late_leader_70_80_last90": "Late 70 live today (70-80c, 1:30-0:45 left)",
    "late_leader_70_80_early_calm": "Calm 70-80c, 5:00-4:00 left",
    "late_leader_80_90_calm": "Late 80 calm, 5:00-2:00 left (live today)",
    "late_leader_80_90_early_calm": "Late 80 calm, 5:00-4:00 left",
    "late_sniper_gap20_60s": "Sniper, gap < $20 at 1:00 left, 50-95c",
}
# Evidence gate before any rule may be proposed for live review (never applied automatically).
MIN_ENTRIES, MIN_DAYS = 100, 14

# Auto mode: each family is one order slot, as in the live bot (Late 80 and sniper share a slot).
FAMILIES = {
    "early": ["shadow_early_live_cap69", "early5_lockout_gap35_cap70", "shadow_early_cand_gap35_l70_cap69",
              "shadow_early_live_current"],
    "late_main": ["late_leader_80_90_calm", "late_leader_80_90_early_calm", "late_sniper_gap20_60s"],
    "late70": ["late_leader_70_80_last90", "late_leader_70_80_early_calm"],
}
AUTO_PRIOR = 30          # pseudo-trades of shrinkage (arm toward 0c, cell toward its arm)
AUTO_MIN_ARM = 30        # entries before an arm can be enabled at all
AUTO_MIN_DAYS = 7        # distinct PST dates before an arm can be enabled
AUTO_MIN_CELL = 10       # entries before a (time block, regime) cell can override its arm
BLOCKS = 4               # hours per PST time block

DDL = """
CREATE TABLE IF NOT EXISTS research.auto_rule_tables (
  version date PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT clock_timestamp(), payload jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS research.auto_shadow_decisions (
  ticker text NOT NULL, family text NOT NULL, version date NOT NULL REFERENCES research.auto_rule_tables(version),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), payload jsonb NOT NULL,
  PRIMARY KEY (ticker, family)
);
"""

ROWS_SQL = """
SELECT o.ticker, m.open_time, m.close_time, m.result, o.payload, l.payload
FROM research.paper_observations o
JOIN public.markets m ON m.ticker=o.ticker
LEFT JOIN research.paper_late_observations l ON l.experiment=o.experiment AND l.ticker=o.ticker
WHERE o.experiment=%s
ORDER BY m.open_time, o.ticker
"""


def fee_cents(price):
    return math.ceil(7 * price * (1 - price) - 1e-10)


def wilson(wins, n):
    if not n:
        return None
    p = wins / n
    d = 1 + Z * Z / n
    mid = (p + Z * Z / (2 * n)) / d
    r = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / d
    return [mid - r, mid + r]


def market_rows(raw):
    """One dict per market: PST time fields, prior-hour volatility regime and each arm's settled entry."""
    rows = []
    for ticker, opened, closed, result, early, late in raw:
        when = opened.astimezone(PST)
        arms = {}
        for payload in (early or {}, late or {}):
            for name, arm in (payload.get("strategies") or {}).items():
                price = arm.get("simulated_entry") if isinstance(arm, dict) else None
                if price is None or arm.get("direction") not in ("yes", "no") or result not in ("yes", "no"):
                    continue
                won = arm["direction"] == result
                arms[name] = {"price": price, "won": won, "net": 100 * (int(won) - price) - fee_cents(price),
                              "backfilled": bool(arm.get("backfilled"))}
        rows.append({"ticker": ticker, "open": opened, "close": closed, "result": result,
                     "day": when.strftime("%Y-%m-%d"), "weekday": when.strftime("%a"),
                     "block": when.hour // BLOCKS * BLOCKS,
                     "regime": ((early or {}).get("volatility") or {}).get("bucket") or "missing",
                     "has_late": late is not None, "arms": arms})
    return rows


def arm_stats(rows, name):
    entries = [(r, r["arms"][name]) for r in rows if name in r["arms"]]
    n = len(entries)
    out = {"arm": name, "label": LABELS.get(name, name), "entries": n}
    if not n:
        return out
    nets = [e["net"] for _, e in entries]
    wins = sum(e["won"] for _, e in entries)
    mid = sorted(r["open"] for r in rows)[len(rows) // 2]
    first = [e["net"] for r, e in entries if r["open"] < mid]
    second = [e["net"] for r, e in entries if r["open"] >= mid]
    days = sorted({r["day"] for r, _ in entries})
    out.update(wins=wins, win_pct=100 * wins / n, wilson95=[100 * x for x in wilson(wins, n)],
               net_c=sum(nets) / n, total_dollars=sum(nets) / 100, days=len(days),
               first_half=[len(first), sum(first) / len(first) if first else None],
               second_half=[len(second), sum(second) / len(second) if second else None],
               backfilled=sum(e["backfilled"] for _, e in entries),
               day_bootstrap95=bootstrap({r["day"] for r, _ in entries},
                                         lambda d: [e["net"] for r, e in entries if r["day"] == d]))
    return out


def bootstrap(days, values_for, draws=2000, seed=917):
    days = sorted(days)
    if len(days) < 5:
        return None
    groups = [(sum(v), len(v)) for v in (values_for(d) for d in days)]
    rng = random.Random(seed)
    means = []
    for _ in range(draws):
        sample = [groups[rng.randrange(len(groups))] for _ in groups]
        count = sum(n for _, n in sample)
        if count:
            means.append(sum(s for s, _ in sample) / count)
    means.sort()
    return [means[int(.025 * len(means))], means[int(.975 * len(means)) - 1]]


def paired(rows, challenger, baseline):
    """Per observed market, challenger net minus baseline net (0 when an arm did not trade), per contract."""
    pool = [r for r in rows if r["has_late"]] if any(a.startswith("late_") for a in (challenger, baseline or "")) \
        else rows
    diff = {r["ticker"]: r["arms"].get(challenger, {}).get("net", 0)
            - (r["arms"].get(baseline, {}).get("net", 0) if baseline else 0) for r in pool}
    days = {r["day"] for r in pool}
    return {"markets": len(pool), "extra_c_per_market": sum(diff.values()) / len(pool) if pool else None,
            "extra_dollars": sum(diff.values()) / 100,
            "day_bootstrap95": bootstrap(days, lambda d: [diff[r["ticker"]] for r in pool if r["day"] == d])}


def verdict(stats, pair):
    n, days = stats.get("entries", 0), stats.get("days", 0)
    if n < MIN_ENTRIES or days < MIN_DAYS:
        return f"collecting ({n}/{MIN_ENTRIES} entries, {days}/{MIN_DAYS} days)"
    halves_ok = all(h[0] and h[1] is not None and h[1] > 0 for h in (stats["first_half"], stats["second_half"]))
    net_ok = (stats.get("day_bootstrap95") or [-1])[0] > 0
    pair_ok = pair is None or (pair.get("day_bootstrap95") or [-1])[0] > 0
    if halves_ok and net_ok and pair_ok:
        return "eligible for human review"
    return "ahead but unproven" if (pair or {}).get("extra_c_per_market", stats["net_c"]) > 0 else "behind"


def compare(rows):
    output = {}
    for title, (baseline, challengers) in COMPARISONS.items():
        base = arm_stats(rows, baseline) if baseline else None
        items = []
        for arm in challengers:
            stats = arm_stats(rows, arm)
            pair = paired(rows, arm, baseline)
            stats.update(vs_baseline=pair, verdict=verdict(stats, pair))
            items.append(stats)
        if base:
            base["verdict"] = verdict(base, None)
        output[title] = {"baseline": base, "challengers": items}
    return output


def compare_lines(result):
    def c(x):
        return "n/a" if x is None else f"{x:+.2f}c"
    lines = []
    for title, block in result.items():
        for role, stats in [("baseline", block["baseline"])] + [("challenger", s) for s in block["challengers"]]:
            if not stats:
                continue
            extra = stats.get("vs_baseline") or {}
            lines.append(
                f"SHADOW {title} {role} {stats['arm']}: entries={stats['entries']} "
                f"win={stats.get('win_pct', 0):.1f}% net/contract={c(stats.get('net_c'))} "
                f"total=${stats.get('total_dollars', 0):+.2f} days={stats.get('days', 0)} "
                f"halves={c((stats.get('first_half') or [0, None])[1])}/{c((stats.get('second_half') or [0, None])[1])} "
                f"vs_baseline/market={c(extra.get('extra_c_per_market'))} verdict={stats.get('verdict')}")
    return lines


# ---------------------------------------------------------------- auto mode (shadow only)

def contracts_setting(text=None):
    """AUTO_CONTRACTS, e.g. 'early=1,late_main=2,late70=0'. The only user control in auto mode."""
    text = os.getenv("AUTO_CONTRACTS", "") if text is None else text
    sizes = {family: 1 for family in FAMILIES}
    for part in filter(None, (p.strip() for p in text.split(","))):
        family, _, value = part.partition("=")
        if family.strip() not in FAMILIES or not value.strip().isdigit():
            raise ValueError(f"AUTO_CONTRACTS entry {part!r}: use family=whole_number for {sorted(FAMILIES)}")
        sizes[family.strip()] = int(value)
    return sizes


def mode_setting(text=None):
    mode = (os.getenv("AUTO_MODE", "shadow") if text is None else text).strip().lower()
    if mode not in ("off", "shadow"):
        raise ValueError("AUTO_MODE must be off or shadow; live auto trading is not implemented")
    return mode


def _shrunk(nets, prior_mean, prior=AUTO_PRIOR):
    n = len(nets)
    return (sum(nets) + prior * prior_mean) / (n + prior)


def learn(rows, before):
    """Rule table from markets that closed before `before`. Arms start disabled and are enabled only with
    AUTO_MIN_ARM entries on AUTO_MIN_DAYS dates, a positive shrunk mean and a positive lower 95% bound.
    Cells (PST block x volatility regime) may only switch an enabled arm off, never on."""
    train = [r for r in rows if r["close"] < before]
    table = {"version": before.astimezone(PST).strftime("%Y-%m-%d"), "trained_markets": len(train),
             "arms": {}, "policy": {}}
    for family, arms in FAMILIES.items():
        for arm in arms:
            entries = [r for r in train if arm in r["arms"]]
            nets = [r["arms"][arm]["net"] for r in entries]
            days = len({r["day"] for r in entries})
            n = len(nets)
            mean = sum(nets) / n if n else 0.0
            sd = math.sqrt(sum((x - mean) ** 2 for x in nets) / (n - 1)) if n > 1 else float("inf")
            shrunk = _shrunk(nets, 0.0)
            lower = mean - Z * sd / math.sqrt(n) if n > 1 else float("-inf")
            enabled = n >= AUTO_MIN_ARM and days >= AUTO_MIN_DAYS and shrunk > 0 and lower > 0
            cells = {}
            for block in range(0, 24, BLOCKS):
                for regime in ("calm", "normal", "choppy", "missing"):
                    cell = [r["arms"][arm]["net"] for r in entries if r["block"] == block and r["regime"] == regime]
                    value = _shrunk(cell, shrunk)
                    cells[f"{block:02d}|{regime}"] = {"n": len(cell), "shrunk_c": value,
                                                      "on": enabled and (len(cell) < AUTO_MIN_CELL or value > 0)}
            table["arms"][arm] = {"family": family, "entries": n, "days": days, "mean_c": mean if n else None,
                                  "shrunk_c": shrunk, "lower95_c": lower if n > 1 else None,
                                  "enabled": enabled, "cells": cells}
    for family, arms in FAMILIES.items():
        for key in table["arms"][arms[0]]["cells"]:
            best = max((a for a in arms if table["arms"][a]["cells"][key]["on"]),
                       key=lambda a: table["arms"][a]["cells"][key]["shrunk_c"], default=None)
            table["policy"][f"{family}|{key}"] = best
    return table


def decide(table, row, sizes):
    """Which arm each family would use for this market, and the paper result of that choice."""
    out = {}
    for family in FAMILIES:
        arm = table["policy"].get(f"{family}|{row['block']:02d}|{row['regime']}")
        entry = row["arms"].get(arm) if arm else None
        contracts = sizes.get(family, 0) if arm else 0
        out[family] = {"arm": arm, "contracts": contracts, "traded": bool(entry and contracts),
                       "net_c_per_contract": entry["net"] if entry else None,
                       "net_dollars": entry["net"] * contracts / 100 if entry and contracts else 0.0}
    return out


def auto_replay(rows, sizes):
    """Walk forward one PST day at a time; each day uses a table learned only from earlier settled markets."""
    days = sorted({r["day"] for r in rows})
    tables, decisions = {}, []
    for day in days:
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=PST)
        table = learn(rows, start)
        tables[day] = table
        for row in (r for r in rows if r["day"] == day):
            decisions.append((row, decide(table, row, sizes)))
    return tables, decisions


def auto_summary(decisions):
    total = defaultdict(lambda: {"trades": 0, "net_dollars": 0.0})
    for _, fams in decisions:
        for family, d in fams.items():
            if d["traded"]:
                total[family]["trades"] += 1
                total[family]["net_dollars"] += d["net_dollars"]
    return dict(total)


def initialize_auto(conn):
    with conn, conn.cursor() as cur:
        cur.execute(DDL)


def record_auto(conn, rows, sizes, now=None):
    """Persist today's rule table (once) and decisions for settled markets not yet recorded."""
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(PST).strftime("%Y-%m-%d")
    table = learn(rows, datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=PST))
    recorded = 0
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO research.auto_rule_tables(version,payload) VALUES (%s,%s::jsonb) "
                    "ON CONFLICT DO NOTHING", (day, json.dumps(table, allow_nan=False)))
        cur.execute("SELECT payload FROM research.auto_rule_tables WHERE version=%s", (day,))
        frozen = cur.fetchone()[0]
        for row in rows:
            if row["day"] != day or row["result"] not in ("yes", "no") or not row["has_late"]:
                continue
            for family, d in decide(frozen, row, sizes).items():
                cur.execute("INSERT INTO research.auto_shadow_decisions(ticker,family,version,payload) "
                            "VALUES (%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
                            (row["ticker"], family, day, json.dumps(d, allow_nan=False)))
                recorded += cur.rowcount
    return recorded


def load(conn):
    with conn, conn.cursor() as cur:
        cur.execute(ROWS_SQL, (EXPERIMENT,))
        return market_rows(cur.fetchall())


def shadow_lines(conn, record=True):
    rows = load(conn)
    lines = compare_lines(compare(rows))
    if mode_setting() == "shadow":
        sizes = contracts_setting()
        if record:
            initialize_auto(conn)
            record_auto(conn, rows, sizes)
        _, decisions = auto_replay(rows, sizes)
        for family, s in auto_summary(decisions).items():
            lines.append(f"AUTO SHADOW {family}: trades={s['trades']} net=${s['net_dollars']:+.2f} "
                         f"contracts={sizes[family]}")
    return lines


def main():
    import argparse
    from research.paper import connect
    parser = argparse.ArgumentParser(description="Report the approved shadow comparisons and auto-mode replay.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    conn = connect()
    try:
        conn.set_session(readonly=True)
        rows = load(conn)
        result = compare(rows)
        tables, decisions = auto_replay(rows, contracts_setting())
        if args.json:
            latest = tables[max(tables)] if tables else None
            print(json.dumps({"comparisons": result, "auto": auto_summary(decisions), "latest_table": latest},
                             indent=2, default=str))
        else:
            for line in compare_lines(result):
                print(line)
            print(json.dumps(auto_summary(decisions), indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
