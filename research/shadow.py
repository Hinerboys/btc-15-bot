"""Approved side-by-side shadow comparisons and the shadow-only auto mode. Never submits orders.

Inputs are the paper arms recorded by research.paper / research.late plus each market's settled result.
Every arm result is split into:
  * prospective: the market opened after the arm was defined (ARMS[...]["since"]) and the arm was not
    backfilled. Only prospective data counts toward review verdicts and auto-mode learning.
  * replay: backfilled or retroactively evaluated results, reported for information only.
  * unknown: the arm could not be evaluated (missing snapshot, quote, range, check or skip-filter inputs).
    Unknown markets are excluded from win rates and from paired comparisons.
Auto mode writes only research.auto_rule_tables and research.auto_shadow_decisions. AUTO_MODE accepts
off or shadow; there is deliberately no live mode.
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


def utc(text):
    return datetime.fromisoformat(text).astimezone(timezone.utc)


# First market boundary after the 2027-01-01 morning paper deploy (07:15 PST); earlier markets are replay only.
ARM_SINCE_20270101B = "2027-01-01T15:15:00+00:00"
# After the second deploy that morning (window arm; anti-spike matched to live's +/-10s): 07:45 PST.
ARM_SINCE_20270101C = "2027-01-01T15:45:00+00:00"
# Window arm re-added (renamed) after its +120 s snapshot was found cut off by the query: 08:15 PST.
ARM_SINCE_20270101D = "2027-01-01T16:15:00+00:00"
# Late 80 anti-spike "skip the market", deployed about 16:00 PST Jan 1: counts from the 16:15 PST market.
ARM_SINCE_20270102A = "2027-01-02T00:15:00+00:00"
# Early-gate "same side" Late arms, deployed about 16:20 PST Jan 1: count from the 16:30 PST market (its early
# observation is the first recorded with gate60).
ARM_SINCE_20270102B = "2027-01-02T00:30:00+00:00"
# Sniper 24h-trend guard, deployed about 19:35 PST Jan 1: counts from the 19:45 PST market.
ARM_SINCE_20270102C = "2027-01-02T03:45:00+00:00"
# Late 80 "not the +60 s side", deployed about 20:00 PST Jan 1: counts from the 20:15 PST market.
ARM_SINCE_20270102D = "2027-01-02T04:15:00+00:00"
# Sniper 48h-extreme guard (standalone and stacked on the 24h guard), deployed about 20:10 PST Jan 1: counts from the
# 20:30 PST market.
ARM_SINCE_20270102E = "2027-01-02T04:30:00+00:00"

# Arm -> frozen label, time the rule was defined (commit time; earlier markets are replay only), and the
# AUTO_CONTRACTS key that sizes it.
ARMS = {
    "early_frozen_20261231_cap70": {
        "label": "Early baseline, live settings frozen 2026-12-31: $35, buy +60s, 40-70c, lockout 5-60s every "
                 "5s at 70c, skip filter streak 4 / 3h range 20% / 1h $360, missing data = trade",
        "since": utc("2027-01-01T03:05:00+00:00"), "size": "early"},
    "early_frozen_20261231_cap69": {
        "label": "Early challenger: the frozen baseline with a 69c entry cap (lockout stays 70c)",
        "since": utc("2027-01-01T03:05:00+00:00"), "size": "early"},
    "early5_lockout_gap35_cap70": {
        "label": "Early reference: $35 / +60s / 70c lockout every 5s, no skip filter (paper sampling)",
        "since": utc("2026-12-27T00:47:56+00:00"), "size": "early"},
    "early_gap60_under65_trend360": {
        "label": "Early candidate (approved 2027-01-01): |gap| >= $60 at +60s, 40c to under 65c, 70c lockout "
                 "every 5s from +5s, skip only if the 1h move is > $360 in the entry direction",
        "since": utc("2027-01-01T05:30:00+00:00"), "size": "early"},
    "early_frozen_20261231_cap69_skiprise5": {
        "label": "Early candidate (approved 2027-01-01): the frozen 69c baseline, but skip when the entry side's "
                 "price rose >= 5c from the +30s check to the +60s buy",
        "since": utc(ARM_SINCE_20270101B), "size": "early"},
    "early_frozen_20261231_cap69_lock75": {
        "label": "Early candidate (approved 2027-01-01): the frozen 69c baseline with a 75c lockout "
                 "(every 5s from +5s; entry cap stays 69c)",
        "since": utc(ARM_SINCE_20270101B), "size": "early"},
    "early_frozen_20261231_cap69_marks45to120": {
        "label": "Early candidate (approved 2027-01-01): the frozen 69c baseline, but buy at the first qualifying "
                 "mark of +45/+60/+75/+90/+105/+120s; 70c lockout every 5s from +5s up to the buy mark",
        "since": utc(ARM_SINCE_20270101D), "size": "early"},
    "late_leader_70_80_last90": {
        "label": "Late 70 baseline as live through 2026-12-31: 70-80c leader, first snapshot 1:30-0:45 left, "
                 "no calm check", "since": utc("2026-12-31T04:42:51+00:00"), "size": "late70"},
    "late_leader_70_80_early_calm": {
        "label": "Late 70 challenger: calm (<$53 3-min range) 70-80c leader, 5:00-4:00 left",
        "since": utc("2026-12-31T04:42:51+00:00"), "size": "late70"},
    "late_leader_80_90_calm": {
        "label": "Late 80 baseline as live 2026-12-31: calm 80-90c leader, 5:00-2:00 left",
        "since": utc("2026-12-30T01:37:25+00:00"), "size": "late80"},
    "late_leader_80_90_early_calm": {
        "label": "Late 80 challenger: calm 80-90c leader, 5:00-4:00 left",
        "since": utc("2026-12-31T04:39:18+00:00"), "size": "late80"},
    "late_leader_80_90_calm_antispike15": {
        "label": "Late 80 candidate (approved 2027-01-01, as live 3f342d8 BTC_LATE_ANTISPIKE_CENTS=15): the calm "
                 "80-90c 5:00-2:00 rule, but skip a snapshot when the leader's price rose >= 15c since the snapshot "
                 "nearest 60s earlier (+/-10s; none = allowed)",
        "since": utc(ARM_SINCE_20270101C), "size": "late80"},
    "late_leader_80_90_calm_antispike15_skipmarket": {
        "label": "Late 80 candidate (approved 2027-01-01): anti-spike 15c as above (+/-10s), but the first spiked "
                 "snapshot ends the market - no Late 80 entry for the rest of it",
        "since": utc(ARM_SINCE_20270102A), "size": "late80"},
    "late_leader_80_90_calm_earlygate_sameside": {
        "label": "Late 80 candidate (approved 2027-01-01): the calm 80-90c 5:00-2:00 rule, but skip the market's "
                 "entry when the live Early skip filter (streak 4 / 3h range 20% / 1h $360) fired at +60s for the "
                 "same side",
        "since": utc(ARM_SINCE_20270102B), "size": "late80"},
    "late_leader_80_90_calm_notside60": {
        "label": "Late 80 candidate (approved 2027-01-01, post hoc): the calm 80-90c 5:00-2:00 rule, but skip the "
                 "buy when it is the side BTC was on vs the strike at +60s (snapshot within 3s; unknown = unknown)",
        "since": utc(ARM_SINCE_20270102D), "size": "late80"},
    "late_leader_80_90_calm_trend4h_guard": {
        "label": "Late 80 candidate (approved 2027-01-01, trend study): the calm 80-90c 5:00-2:00 rule, but skip the "
                 "buy when its side agrees with a strong 4h BTC trend at the buy (|4h change| > 7-day 1-min vol x "
                 "sqrt(240))",
        "since": utc(ARM_SINCE_20270102D), "size": "late80"},
    "late_sniper_gap20_60s_earlygate_sameside": {
        "label": "Sniper candidate (approved 2027-01-01): |gap| < $20 at 1:00 left, 50-95c, but skip when the "
                 "Early skip filter fired at +60s for the same side",
        "since": utc(ARM_SINCE_20270102B), "size": "sniper"},
    "late_sniper_gap20_60s_trend24_guard": {
        "label": "Sniper candidate (approved 2027-01-01, trend study): |gap| < $20 at 1:00 left, 50-95c, but skip "
                 "when the side agrees with a strong 24h BTC trend (|24h change| > 7-day 1-min vol x sqrt(1440))",
        "since": utc(ARM_SINCE_20270102C), "size": "sniper"},
    "late_sniper_gap20_60s_extreme48_guard": {
        "label": "Sniper candidate (approved 2027-01-01, batch trend study): |gap| < $20 at 1:00 left, 50-95c, but "
                 "skip when buying toward a nearby 48h extreme (YES in the top 20% / NO in the bottom 20% of the 48h "
                 "1-minute high-low range)",
        "since": utc(ARM_SINCE_20270102E), "size": "sniper"},
    "late_sniper_gap20_60s_trend24_extreme48_guard": {
        "label": "Sniper candidate (approved 2027-01-01): the 24h trend guard plus the 48h-extreme guard - skip when "
                 "either fires",
        "since": utc(ARM_SINCE_20270102E), "size": "sniper"},
    "late_sniper_gap20_60s": {
        "label": "Sniper: |gap| < $20 at 1:00 left (+/-6s), 50-95c",
        "since": utc("2026-12-30T01:37:25+00:00"), "size": "sniper"},
}
# name -> (baseline arm, [challenger arms]); Sniper is compared with not trading.
COMPARISONS = {
    "Early": ("early_frozen_20261231_cap70", ["early_frozen_20261231_cap69", "early5_lockout_gap35_cap70"]),
    "Early big gap": ("early_frozen_20261231_cap69", ["early_gap60_under65_trend360"]),
    "Early skip-rise": ("early_frozen_20261231_cap69", ["early_frozen_20261231_cap69_skiprise5"]),
    "Early 75c lockout": ("early_frozen_20261231_cap69", ["early_frozen_20261231_cap69_lock75"]),
    "Early 0:45-2:00 window": ("early_frozen_20261231_cap69", ["early_frozen_20261231_cap69_marks45to120"]),
    "Late 70": ("late_leader_70_80_last90", ["late_leader_70_80_early_calm"]),
    "Late 80": ("late_leader_80_90_calm", ["late_leader_80_90_early_calm"]),
    "Late 80 anti-spike": ("late_leader_80_90_calm", ["late_leader_80_90_calm_antispike15",
                                                      "late_leader_80_90_calm_antispike15_skipmarket"]),
    "Late 80 anti-spike: skip market vs keep watching": ("late_leader_80_90_calm_antispike15",
                                                         ["late_leader_80_90_calm_antispike15_skipmarket"]),
    "Sniper": (None, ["late_sniper_gap20_60s"]),
    "Late 80 Early-gate same side": ("late_leader_80_90_calm", ["late_leader_80_90_calm_earlygate_sameside"]),
    "Sniper Early-gate same side": ("late_sniper_gap20_60s", ["late_sniper_gap20_60s_earlygate_sameside"]),
    "Sniper 24h trend guard": ("late_sniper_gap20_60s", ["late_sniper_gap20_60s_trend24_guard"]),
    "Sniper 48h-extreme guard": ("late_sniper_gap20_60s", ["late_sniper_gap20_60s_extreme48_guard",
                                                           "late_sniper_gap20_60s_trend24_extreme48_guard"]),
    "Sniper 24h guard + 48h-extreme vs 24h guard": ("late_sniper_gap20_60s_trend24_guard",
                                                    ["late_sniper_gap20_60s_trend24_extreme48_guard"]),
    "Late 80 not the +60s side": ("late_leader_80_90_calm", ["late_leader_80_90_calm_notside60"]),
    "Late 80 4h trend guard": ("late_leader_80_90_calm", ["late_leader_80_90_calm_trend4h_guard"]),
}
UNKNOWN_REASONS = ("missing", "data_unavailable", "backfill_skip_unavailable", "quote_precedes_signal")
MIN_ENTRIES, MIN_DAYS = 100, 14  # prospective evidence before human review; never applied automatically

# Order slots as in the live bot: Late 80 and Sniper share one slot but are sized separately.
FAMILIES = {
    "early": ["early_frozen_20261231_cap69", "early_frozen_20261231_cap70", "early5_lockout_gap35_cap70",
              "early_gap60_under65_trend360", "early_frozen_20261231_cap69_skiprise5",
              "early_frozen_20261231_cap69_lock75", "early_frozen_20261231_cap69_marks45to120"],
    "late_main": ["late_leader_80_90_calm", "late_leader_80_90_early_calm", "late_leader_80_90_calm_antispike15",
                  "late_leader_80_90_calm_antispike15_skipmarket", "late_leader_80_90_calm_earlygate_sameside",
                  "late_leader_80_90_calm_notside60", "late_leader_80_90_calm_trend4h_guard",
                  "late_sniper_gap20_60s", "late_sniper_gap20_60s_earlygate_sameside",
                  "late_sniper_gap20_60s_trend24_guard", "late_sniper_gap20_60s_extreme48_guard",
                  "late_sniper_gap20_60s_trend24_extreme48_guard"],
    "late70": ["late_leader_70_80_last90", "late_leader_70_80_early_calm"],
}
SIZE_KEYS = ("early", "late80", "late70", "sniper")
AUTO_PRIOR = 30          # pseudo-trades of shrinkage (arm toward 0c, cell toward its arm)
AUTO_MIN_ARM = 30        # prospective entries before an arm can be enabled
AUTO_MIN_DAYS = 7        # distinct PST dates of prospective entries
AUTO_MIN_CELL = 10       # entries before a (time block, regime) cell can switch its arm off
BLOCKS = 4               # hours per PST time block
LATE_WAIT = timedelta(hours=1)  # record an early-only decision if late arms are still missing after this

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


def arm_result(name, arm, opened, result):
    """trade / no_trade / unknown for one recorded arm, with its paper net in cents per contract."""
    if not isinstance(arm, dict):
        return {"status": "unknown", "reason": "not_recorded", "prospective": False}
    backfilled = bool(arm.get("backfilled"))
    since = ARMS.get(name, {}).get("since")
    out = {"backfilled": backfilled, "prospective": not backfilled and (since is None or opened >= since)}
    price = arm.get("simulated_entry")
    reason = arm.get("skip_reason") or ""
    if price is not None and arm.get("direction") in ("yes", "no"):
        won = arm["direction"] == result
        out.update(status="trade", price=price, won=won, net=100 * (int(won) - price) - fee_cents(price))
    elif reason.startswith(UNKNOWN_REASONS):
        out.update(status="unknown", reason=reason)
    else:
        out.update(status="no_trade", reason=reason)
    return out


def market_rows(raw):
    """Settled markets with PST time fields, prior-hour volatility regime and every known arm's status."""
    rows = []
    for ticker, opened, closed, result, early, late in raw:
        if result not in ("yes", "no"):
            continue
        when = opened.astimezone(PST)
        strategies = dict((early or {}).get("strategies") or {})
        strategies.update((late or {}).get("strategies") or {})
        arms = {name: arm_result(name, strategies.get(name), opened, result)
                for name in set(ARMS) | set(strategies)}
        rows.append({"ticker": ticker, "open": opened, "close": closed, "result": result,
                     "day": when.strftime("%Y-%m-%d"), "block": when.hour // BLOCKS * BLOCKS,
                     "regime": ((early or {}).get("volatility") or {}).get("bucket") or "missing",
                     "has_late": late is not None, "arms": arms})
    return rows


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


def arm_stats(rows, name, prospective=True):
    """Trades only (prospective, or all known including replay). Unknown markets are counted separately."""
    scoped = [r for r in rows if not prospective or r["arms"].get(name, {}).get("prospective")]
    known = [r for r in scoped if r["arms"].get(name, {}).get("status") in ("trade", "no_trade")]
    entries = [(r, r["arms"][name]) for r in known if r["arms"][name]["status"] == "trade"]
    n = len(entries)
    out = {"arm": name, "label": ARMS.get(name, {}).get("label", name), "scope":
           "prospective" if prospective else "all incl. replay", "markets": len(known),
           "unknown": len(scoped) - len(known), "entries": n, "days": len({r["day"] for r, _ in entries})}
    if not n:
        return out
    nets = [e["net"] for _, e in entries]
    wins = sum(e["won"] for _, e in entries)
    mid = sorted(r["open"] for r in known)[len(known) // 2]
    first = [e["net"] for r, e in entries if r["open"] < mid]
    second = [e["net"] for r, e in entries if r["open"] >= mid]
    out.update(wins=wins, win_pct=100 * wins / n, wilson95=[100 * x for x in wilson(wins, n)],
               net_c=sum(nets) / n, total_dollars=sum(nets) / 100,
               first_half=[len(first), sum(first) / len(first) if first else None],
               second_half=[len(second), sum(second) / len(second) if second else None],
               day_bootstrap95=bootstrap({r["day"] for r, _ in entries},
                                         lambda d: [e["net"] for r, e in entries if r["day"] == d]))
    return out


def paired(rows, challenger, baseline, prospective=True):
    """Challenger minus baseline net per market (0 for a no-trade), only on markets where every compared
    arm is known and, if prospective, prospective for both."""
    arms = [a for a in (challenger, baseline) if a]
    pool = [r for r in rows if all(r["arms"].get(a, {}).get("status") in ("trade", "no_trade") for a in arms)
            and (not prospective or all(r["arms"][a]["prospective"] for a in arms))]

    def net(r, a):
        return r["arms"][a]["net"] if a and r["arms"][a]["status"] == "trade" else 0
    diff = {r["ticker"]: net(r, challenger) - net(r, baseline) for r in pool}
    return {"markets": len(pool), "days": len({r["day"] for r in pool}),
            "extra_c_per_market": sum(diff.values()) / len(pool) if pool else None,
            "extra_dollars": sum(diff.values()) / 100,
            "day_bootstrap95": bootstrap({r["day"] for r in pool},
                                         lambda d: [diff[r["ticker"]] for r in pool if r["day"] == d])}


def verdict(stats, pair):
    """From prospective data only; replay can never make an arm eligible."""
    n, days = stats.get("entries", 0), stats.get("days", 0)
    if n < MIN_ENTRIES or days < MIN_DAYS:
        return f"collecting ({n}/{MIN_ENTRIES} prospective entries, {days}/{MIN_DAYS} days)"
    halves_ok = all(h[0] and h[1] is not None and h[1] > 0 for h in (stats["first_half"], stats["second_half"]))
    net_ok = (stats.get("day_bootstrap95") or [-1])[0] > 0
    pair_ok = pair is None or (pair.get("day_bootstrap95") or [-1])[0] > 0
    if halves_ok and net_ok and pair_ok:
        return "eligible for human review"
    return "ahead but unproven" if (pair or {}).get("extra_c_per_market", stats["net_c"]) > 0 else "behind"


def compare(rows):
    output = {}
    for title, (baseline, challengers) in COMPARISONS.items():
        block = {"baseline": None, "challengers": []}
        if baseline:
            base = arm_stats(rows, baseline)
            base.update(replay=arm_stats(rows, baseline, False), verdict=verdict(base, None))
            block["baseline"] = base
        for arm in challengers:
            stats = arm_stats(rows, arm)
            pair = paired(rows, arm, baseline)
            stats.update(vs_baseline=pair, verdict=verdict(stats, pair), replay=arm_stats(rows, arm, False),
                         vs_baseline_replay=paired(rows, arm, baseline, False))
            block["challengers"].append(stats)
        output[title] = block
    return output


def compare_lines(result):
    def c(x):
        return "n/a" if x is None else f"{x:+.2f}c"
    lines = []
    for title, block in result.items():
        for role, s in [("baseline", block["baseline"])] + [("challenger", x) for x in block["challengers"]]:
            if not s:
                continue
            r, pair, rp = s["replay"], s.get("vs_baseline") or {}, s.get("vs_baseline_replay") or {}
            lines.append(
                f"SHADOW {title} {role} {s['arm']}: prospective entries={s['entries']} "
                f"win={s.get('win_pct', 0):.1f}% net/contract={c(s.get('net_c'))} days={s['days']} "
                f"unknown={s['unknown']} vs_baseline/market={c(pair.get('extra_c_per_market'))} "
                f"on {pair.get('markets', 0)} paired | replay+prospective entries={r['entries']} "
                f"net/contract={c(r.get('net_c'))} unknown={r['unknown']} "
                f"vs_baseline/market={c(rp.get('extra_c_per_market'))} on {rp.get('markets', 0)} paired "
                f"| verdict={s['verdict']}")
    return lines


# ---------------------------------------------------------------- auto mode (shadow only)

def contracts_setting(text=None):
    """AUTO_CONTRACTS, e.g. 'early=1,late80=2,late70=0,sniper=1'. The only user control in auto mode."""
    text = os.getenv("AUTO_CONTRACTS", "") if text is None else text
    sizes = {key: 1 for key in SIZE_KEYS}
    for part in filter(None, (p.strip() for p in text.split(","))):
        key, _, value = part.partition("=")
        if key.strip() not in SIZE_KEYS or not value.strip().isdigit():
            raise ValueError(f"AUTO_CONTRACTS entry {part!r}: use name=whole_number for {list(SIZE_KEYS)}")
        sizes[key.strip()] = int(value)
    return sizes


def mode_setting(text=None):
    mode = (os.getenv("AUTO_MODE", "shadow") if text is None else text).strip().lower()
    if mode not in ("off", "shadow"):
        raise ValueError("AUTO_MODE must be off or shadow; live auto trading is not implemented")
    return mode


def _shrunk(nets, prior_mean, prior=AUTO_PRIOR):
    return (sum(nets) + prior * prior_mean) / (len(nets) + prior)


def learn(rows, before):
    """Rule table from prospective trades in markets that closed before `before`. Arms start disabled and
    are enabled only with AUTO_MIN_ARM entries on AUTO_MIN_DAYS dates, a positive shrunk mean and a positive
    lower 95% bound. Cells (PST block x volatility regime) may only switch an enabled arm off, never on."""
    train = [r for r in rows if r["close"] < before]
    table = {"version": before.astimezone(PST).strftime("%Y-%m-%d"), "trained_markets": len(train),
             "arms": {}, "policy": {}}
    for family, arms in FAMILIES.items():
        for arm in arms:
            entries = [r for r in train if r["arms"].get(arm, {}).get("status") == "trade"
                       and r["arms"][arm]["prospective"]]
            nets = [r["arms"][arm]["net"] for r in entries]
            days = len({r["day"] for r in entries})
            n = len(nets)
            mean = sum(nets) / n if n else None
            sd = math.sqrt(sum((x - mean) ** 2 for x in nets) / (n - 1)) if n > 1 else None
            lower = mean - Z * sd / math.sqrt(n) if sd is not None else None
            shrunk = _shrunk(nets, 0.0)
            enabled = n >= AUTO_MIN_ARM and days >= AUTO_MIN_DAYS and shrunk > 0 and lower is not None and lower > 0
            cells = {}
            for block in range(0, 24, BLOCKS):
                for regime in ("calm", "normal", "choppy", "missing"):
                    cell = [r["arms"][arm]["net"] for r in entries if r["block"] == block and r["regime"] == regime]
                    value = _shrunk(cell, shrunk)
                    cells[f"{block:02d}|{regime}"] = {"n": len(cell), "shrunk_c": value,
                                                      "on": enabled and (len(cell) < AUTO_MIN_CELL or value > 0)}
            table["arms"][arm] = {"family": family, "entries": n, "days": days, "mean_c": mean,
                                  "shrunk_c": shrunk, "lower95_c": lower, "enabled": enabled, "cells": cells}
    for family, arms in FAMILIES.items():
        for key in table["arms"][arms[0]]["cells"]:
            best = max((a for a in arms if table["arms"][a]["cells"][key]["on"]),
                       key=lambda a: table["arms"][a]["cells"][key]["shrunk_c"], default=None)
            table["policy"][f"{family}|{key}"] = best
    return table


def decide(table, row, sizes):
    """Which arm each slot would use for this market, its contracts, and the paper result of that choice."""
    out = {}
    for family in FAMILIES:
        arm = table["policy"].get(f"{family}|{row['block']:02d}|{row['regime']}")
        entry = row["arms"].get(arm, {}) if arm else {}
        contracts = sizes.get(ARMS[arm]["size"], 0) if arm else 0
        traded = entry.get("status") == "trade" and contracts > 0
        out[family] = {"arm": arm, "selected": arm is not None, "contracts": contracts, "traded": traded,
                       "arm_status": entry.get("status"),
                       "net_c_per_contract": entry.get("net") if traded else None,
                       "net_dollars": entry["net"] * contracts / 100 if traded else 0.0}
    return out


def auto_replay(rows, sizes):
    """Walk forward one PST day at a time; each day uses a table learned only from earlier settled markets."""
    tables, decisions = {}, []
    for day in sorted({r["day"] for r in rows}):
        table = learn(rows, datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=PST))
        tables[day] = table
        decisions += [(row, decide(table, row, sizes)) for row in rows if row["day"] == day]
    return tables, decisions


def auto_summary(decisions, tables=None):
    """Every slot is always listed, so zero selections are explicit."""
    total = {f: {"markets": 0, "selections": 0, "trades": 0, "net_dollars": 0.0} for f in FAMILIES}
    for _, fams in decisions:
        for family, d in fams.items():
            t = total[family]
            t["markets"] += 1
            t["selections"] += d["selected"]
            t["trades"] += d["traded"]
            t["net_dollars"] += d["net_dollars"]
    if tables:
        latest = tables[max(tables)]
        for family, arms in FAMILIES.items():
            best = max(arms, key=lambda a: latest["arms"][a]["entries"])
            info = latest["arms"][best]
            total[family]["enabled_arms"] = [a for a in arms if latest["arms"][a]["enabled"]]
            total[family]["closest_arm"] = (f"{best}: {info['entries']}/{AUTO_MIN_ARM} prospective entries, "
                                            f"{info['days']}/{AUTO_MIN_DAYS} days")
    return total


def auto_lines(summary, sizes):
    lines = []
    for family, s in summary.items():
        sized = ",".join(f"{k}={sizes[k]}" for k in SIZE_KEYS if any(ARMS[a]["size"] == k for a in FAMILIES[family]))
        if not s["selections"]:
            lines.append(f"AUTO SHADOW {family}: ZERO selections in {s['markets']} markets - no arm has enough "
                         f"prospective evidence (closest {s.get('closest_arm', 'n/a')}) contracts {sized}")
        else:
            lines.append(f"AUTO SHADOW {family}: selections={s['selections']}/{s['markets']} trades={s['trades']} "
                         f"net=${s['net_dollars']:+.2f} enabled={s.get('enabled_arms')} contracts {sized}")
    return lines


def initialize_auto(conn):
    with conn, conn.cursor() as cur:
        cur.execute(DDL)


def record_auto(conn, rows, sizes, now=None):
    """Record decisions for settled markets not yet recorded, each with the table frozen for that market's
    own PST day. A missing table is learned from markets that closed before that day (no lookahead) and
    saved; `table_before_open` says whether it existed before the market opened. Returns rows inserted."""
    now = now or datetime.now(timezone.utc)
    recorded = 0
    with conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT ticker FROM research.auto_shadow_decisions")
        done = {r[0] for r in cur.fetchall()}
        pending = [r for r in rows if r["ticker"] not in done and (r["has_late"] or r["close"] + LATE_WAIT <= now)]
        frozen = {}
        for day in sorted({r["day"] for r in pending}):
            start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=PST)
            cur.execute("INSERT INTO research.auto_rule_tables(version,payload) VALUES (%s,%s::jsonb) "
                        "ON CONFLICT DO NOTHING", (day, json.dumps(learn(rows, start), allow_nan=False)))
            cur.execute("SELECT payload, created_at FROM research.auto_rule_tables WHERE version=%s", (day,))
            frozen[day] = cur.fetchone()
        for row in pending:
            table, created = frozen[row["day"]]
            for family, d in decide(table, row, sizes).items():
                d.update(table_before_open=created <= row["open"], late_recorded=row["has_late"])
                cur.execute("INSERT INTO research.auto_shadow_decisions(ticker,family,version,payload) "
                            "VALUES (%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
                            (row["ticker"], family, row["day"], json.dumps(d, allow_nan=False)))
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
        tables, decisions = auto_replay(rows, sizes)
        lines += auto_lines(auto_summary(decisions, tables), sizes)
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
        sizes = contracts_setting()
        tables, decisions = auto_replay(rows, sizes)
        summary = auto_summary(decisions, tables)
        if args.json:
            print(json.dumps({"comparisons": result, "auto": summary,
                              "latest_table": tables[max(tables)] if tables else None}, indent=2, default=str))
        else:
            for line in compare_lines(result) + auto_lines(summary, sizes):
                print(line)
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
