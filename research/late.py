"""Late-entry paper arms, from the live bot's stored late snapshots. Never submits orders, sends no requests.

The live bot stores order-book + spot snapshots about every 5 s through close (CAPTURE_LATE_INTERVAL_S, deployed
2026-12-29 03:30 UTC). Once a market has settled, each arm is evaluated once from those rows and recorded in
research.paper_late_observations (the open-time observations stay immutable and untouched). Entry is the ask of the
chosen side (YES ask, or NO ask = 1 - YES bid); fees are the taker fee, as in the other paper arms.
"""
import argparse
import json
import logging
from datetime import datetime, timezone

from research.paper import EXPERIMENT, SKIPF_MOVE_DOLLARS, connect, initialize, report_lines, stored_skip, summarize

LATE_SINCE = datetime(2026, 12, 29, 3, 30, tzinfo=timezone.utc)
MARKET_SECONDS = 900
RANGE_SECONDS, CALM_RANGE = 180, 53.0  # 3-minute spot range (max - min of snapshot spots), calm if under $53
RANGE_MIN_ROWS, RANGE_MAX_GAP = 20, 10  # range needs >= 20 spots, the oldest within 10 s of the window start
POINT_TOLERANCE = 6
# name: (kind, parameters)
LATE_STRATEGIES = {
    "late_leader_80_90": ("leader", (.80, .90, False)),
    "late_leader_80_90_calm": ("leader", (.80, .90, True)),
    # Approved 2027-01-01 (minute study), mirroring live 3f342d8 BTC_LATE_ANTISPIKE_CENTS=15: the Late 80 calm rule,
    # but a snapshot is not bought if the leader's ask rose >= 15c since the snapshot nearest 60 s earlier
    # (within +/-10 s; none or no quote there = allowed); checked before the calm range, every snapshot.
    "late_leader_80_90_calm_antispike15": ("leader", (.80, .90, True, (120, 300), (60, .15))),
    # Approved 2027-01-01 (after live KXBTC15M-27JAN011330-30: skipped 87/84/83c spikes, then bought 80c and lost):
    # the same anti-spike check, but the first spiked snapshot ends the market - no Late 80 entry afterwards.
    "late_leader_80_90_calm_antispike15_skipmarket": ("leader", (.80, .90, True, (120, 300), (60, .15, True))),
    "late_leader_80_90_early": ("leader", (.80, .90, False, (240, 300))),
    "late_leader_80_90_early_calm": ("leader", (.80, .90, True, (240, 300))),
    "late_leader_70_80_calm": ("leader", (.70, .80, True)),
    "late_leader_70_80_early": ("leader", (.70, .80, False, (240, 300))),
    "late_leader_70_80_early_calm": ("leader", (.70, .80, True, (240, 300))),
    "late_leader_70_80_last90": ("leader", (.70, .80, False, (45, 90))),
    "late_trailer_30_45_3min": ("trailer", (180, .30, .45)),
    "late_sniper_gap20_60s": ("sniper", (60, 20.0, .50, .95)),
}
LEADER_WINDOW = (120, 300)  # seconds left to close, inclusive
# Approved 2027-01-01 (gate study "same side" idea): the base arm, but skipped when the live Early skip filter
# fired at +60 s (paper observation gate60) for the same side this Late entry buys. gated name -> base name.
LATE_GATED = {
    "late_leader_80_90_calm_earlygate_sameside": "late_leader_80_90_calm",
    "late_sniper_gap20_60s_earlygate_sameside": "late_sniper_gap20_60s",
}

DDL = """
CREATE TABLE IF NOT EXISTS research.paper_late_observations (
  experiment text NOT NULL REFERENCES research.paper_experiments(id),
  ticker text NOT NULL, open_time timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  payload jsonb NOT NULL, PRIMARY KEY (experiment, ticker)
);
"""

LATE_MARKETS_SQL = """
SELECT m.ticker, m.open_time, m.close_time FROM public.markets m
WHERE m.ticker LIKE 'KXBTC15M-%%' AND m.open_time >= %s AND m.result IN ('yes','no')
  AND EXISTS (SELECT 1 FROM public.snapshots s WHERE s.ticker=m.ticker AND s.kind='open'
              AND s.seconds_from_open > 125)
  AND NOT EXISTS (SELECT 1 FROM research.paper_late_observations o
                  WHERE o.experiment=%s AND o.ticker=m.ticker)
ORDER BY m.open_time, m.ticker
LIMIT 500
"""

LATE_SNAPSHOTS_SQL = """
SELECT seconds_from_open, yes_bid, yes_ask, spot, strike, strike_known
FROM public.snapshots
WHERE ticker=%s AND kind='open' AND seconds_from_open >= 0 AND seconds_from_open <= %s
ORDER BY seconds_from_open
"""

COVERAGE_SQL = """
SELECT COUNT(*),
       COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM public.snapshots s WHERE s.ticker=m.ticker
                                      AND s.kind='open' AND s.seconds_from_open > 125)),
       COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM research.paper_late_observations o
                                      WHERE o.experiment=%s AND o.ticker=m.ticker))
FROM public.markets m
WHERE m.ticker LIKE 'KXBTC15M-%%' AND m.open_time >= %s AND m.result IN ('yes','no')
"""


def number(value):
    if value is None:
        return None
    value = float(value)
    return value if value == value and abs(value) != float("inf") else None


def parse(snapshots):
    """(seconds, yes_bid, yes_ask, spot) rows with a spot, and the market's strike (first known, > 0)."""
    rows, strike = [], None
    for at, bid, ask, spot, row_strike, known in snapshots or []:
        at, bid, ask, spot, row_strike = map(number, (at, bid, ask, spot, row_strike))
        if strike is None and known and row_strike and row_strike > 0:
            strike = row_strike
        if at is None or not spot or spot <= 0:
            continue
        bid = bid if bid is not None and 0 < bid < 1 else None
        ask = ask if ask is not None and 0 < ask < 1 else None
        rows.append((at, bid, ask, spot))
    return rows, strike


def side_ask(row, side):
    """Ask for `side`; None when that side of the book is empty."""
    _, bid, ask, _ = row
    if side == "yes":
        return ask
    return None if bid is None else round(1 - bid, 6)


def spot_range(rows, at):
    """Max - min snapshot spot over the RANGE_SECONDS before `at`, or None without enough rows."""
    spots = [(s, spot) for s, _, _, spot in rows if at - RANGE_SECONDS <= s <= at]
    if len(spots) < RANGE_MIN_ROWS or spots[0][0] > at - RANGE_SECONDS + RANGE_MAX_GAP:
        return None
    values = [spot for _, spot in spots]
    return max(values) - min(values)


def entry(row, strike, side, price, rows):
    at, bid, ask, spot = row
    return {"second": at, "seconds_left": round(MARKET_SECONDS - at, 3), "spot": spot, "strike": strike,
            "gap": spot - strike, "side": side, "price": price, "yes_bid": bid, "yes_ask": ask,
            "range_3m": spot_range(rows, at)}


def arm(direction=None, price=None, reason=None, detail=None):
    return {"direction": direction, "observed_ask": price,
            "simulated_entry": price if direction and reason is None else None,
            "skip_reason": reason, "entry": detail}


def within(price, low, high):
    return price is not None and low - 1e-9 <= price <= high + 1e-9


def price_before(rows, at, side, back, tolerance=10):
    """`side` ask at the snapshot nearest `back` s before `at` (within `tolerance` s, as live's late anti-spike),
    else None (also when that snapshot has no usable quote)."""
    near = [row for row in rows if abs(row[0] - (at - back)) <= tolerance]
    row = min(near, key=lambda item: (abs(item[0] - (at - back)), item[0])) if near else None
    return None if row is None else side_ask(row, side)


def leader_arm(rows, strike, low, high, calm, window_left=LEADER_WINDOW, spike=None):
    """First snapshot with `window_left` (default 300-120) s left where the leader's ask is in [low, high]
    (and, if calm, range < $53; if spike=(back, rise), the ask did not rise >= rise over `back` s)."""
    first, last = MARKET_SECONDS - window_left[1], MARKET_SECONDS - window_left[0]
    window = [row for row in rows if first <= row[0] <= last]
    if not window:
        return arm(reason="missing_snapshots")
    range_missing, spiked = False, 0
    for row in window:
        if row[3] == strike:
            continue  # no leader at this snapshot
        side = "yes" if row[3] > strike else "no"
        price = side_ask(row, side)
        if not within(price, low, high):
            continue
        change = None
        if spike:  # before the calm check, as live (late_entry._leader_in_window)
            before = price_before(rows, row[0], side, spike[0])
            change = None if before is None else round(price - before, 6)
            if change is not None and change >= spike[1] - 1e-9:
                spiked += 1
                if len(spike) > 2 and spike[2]:  # "skip the market": no entry after the first spike
                    return arm(reason="late_antispike_market",
                               detail=dict(entry(row, strike, side, price, rows), price_change=change))
                continue
        if calm:
            width = spot_range(rows, row[0])
            if width is None:
                range_missing = True
                continue
            if width >= CALM_RANGE:
                continue
        detail = entry(row, strike, side, price, rows)
        if spike:
            detail.update(price_change=change, spike_seconds=spike[0], spike_limit=spike[1], spikes_skipped=spiked)
        return arm(side, price, None, detail)
    if spiked:
        return arm(reason="late_antispike", detail={"spikes_skipped": spiked})
    return arm(reason="missing_range" if range_missing else "no_trigger")


def point(rows, seconds_left):
    target = MARKET_SECONDS - seconds_left
    near = [row for row in rows if abs(row[0] - target) <= POINT_TOLERANCE]
    return min(near, key=lambda row: (abs(row[0] - target), row[0])) if near else None


def trailer_arm(rows, strike, seconds_left, low, high):
    row = point(rows, seconds_left)
    if row is None:
        return arm(reason="missing_snapshot")
    if row[3] == strike:
        return arm(reason="no_leader")
    side = "no" if row[3] > strike else "yes"
    price = side_ask(row, side)
    detail = entry(row, strike, side, price, rows)
    if price is None:
        return arm(side, None, "missing_quote", detail)
    return arm(side, price, None if within(price, low, high) else "out_of_range", detail)


def sniper_arm(rows, strike, seconds_left, max_gap, low, high):
    row = point(rows, seconds_left)
    if row is None:
        return arm(reason="missing_snapshot")
    if row[3] == strike:
        return arm(reason="no_leader")
    side = "yes" if row[3] > strike else "no"
    price = side_ask(row, side)
    detail = entry(row, strike, side, price, rows)
    if abs(row[3] - strike) >= max_gap:
        return arm(None, None, "gap_too_wide", detail)
    if price is None:
        return arm(side, None, "missing_quote", detail)
    return arm(side, price, None if within(price, low, high) else "out_of_range", detail)


def late_observation(ticker, opened, closed, snapshots, early=None):
    rows, strike = parse(snapshots)
    result = {"ticker": ticker, "open_time": opened.isoformat(), "close_time": closed.isoformat(),
              "strike": strike, "late_rows": sum(row[0] > 125 for row in rows), "strategies": {}}
    for name, (kind, params) in LATE_STRATEGIES.items():
        if strike is None:
            result["strategies"][name] = arm(reason="missing_strike")
        elif kind == "leader":
            result["strategies"][name] = leader_arm(rows, strike, *params)
        elif kind == "trailer":
            result["strategies"][name] = trailer_arm(rows, strike, *params)
        else:
            result["strategies"][name] = sniper_arm(rows, strike, *params)
    gate = early_gate(early, rows)
    for name, base in LATE_GATED.items():
        result["strategies"][name] = gated_arm(result["strategies"][base], gate)
    return result


def early_gate(early, rows):
    """The Early skip filter at +60 s for the +60 s side: the early observation's gate60, else rebuilt from a
    sibling arm's stored 3h range / 1h move (replay of markets recorded before gate60 existed), else None."""
    if not early:
        return None
    if early.get("gate60") is not None:
        return dict(early["gate60"], source="gate60")
    near = [row for row in rows if abs(row[0] - 60) <= 3 and row[3] and early.get("strike")]
    strike = early.get("strike")
    if not near or not strike:
        return None
    spot = min(near, key=lambda row: abs(row[0] - 60))[3]
    if spot == strike:
        return None
    side = "yes" if spot > strike else "no"
    detail = stored_skip(early, side, spot, early.get("prior_results_4"), SKIPF_MOVE_DOLLARS)
    return None if detail is None else dict(detail, side=side, spot=spot)


def gated_arm(base, gate):
    """`base` unless the Early filter fired at +60 s for the same side this entry buys (then skipped).
    An entry whose gate is unknown is recorded as missing_gate (unknown, not a trade)."""
    out = dict(base)
    if base.get("simulated_entry") is None:
        return out
    if gate is None:
        out.update(simulated_entry=None, skip_reason="missing_gate")
        return out
    out["early_gate"] = {"side": gate.get("side"), "fired": gate.get("fired", []),
                         "unavailable": gate.get("unavailable", []), "source": gate.get("source", "sibling")}
    if gate.get("fired") and gate.get("side") == base.get("direction"):
        out.update(simulated_entry=None, skip_reason="early_filter_same_side")
    return out


def early_payload(cur, ticker):
    cur.execute("SELECT payload FROM research.paper_observations WHERE experiment=%s AND ticker=%s",
                (EXPERIMENT, ticker))
    row = cur.fetchone()
    return row[0] if row else None


def initialize_late(conn):
    with conn, conn.cursor() as cur:
        cur.execute(DDL)


def collect_late(conn):
    """Record every settled market since LATE_SINCE with late rows that is not recorded yet. Database reads only."""
    recorded = 0
    while True:
        with conn, conn.cursor() as cur:
            cur.execute(LATE_MARKETS_SQL, (LATE_SINCE, EXPERIMENT))
            markets = cur.fetchall()
            for ticker, opened, closed in markets:
                cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
                snapshots = cur.fetchall()
                data = late_observation(ticker, opened, closed, snapshots, early_payload(cur, ticker))
                cur.execute("""INSERT INTO research.paper_late_observations(experiment,ticker,open_time,payload)
                               VALUES (%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                            (EXPERIMENT, ticker, opened, json.dumps(data, allow_nan=False)))
                recorded += cur.rowcount
        if len(markets) < 500:
            add_missing_arms(conn)
            return recorded


def add_missing_arms(conn):
    """Add arms introduced after a market was recorded, from the same stored snapshots.

    Late arms are always evaluated after settlement from stored rows, so adding one later gives the same
    result as recording it at the time. Arms already present are never changed. Returns rows updated."""
    names = list(LATE_STRATEGIES) + list(LATE_GATED)
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT o.ticker, o.open_time, m.close_time, o.payload->'strategies'
                       FROM research.paper_late_observations o JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s AND NOT (o.payload->'strategies' ?& %s)""", (EXPERIMENT, names))
        for ticker, opened, closed, present in cur.fetchall():
            cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
            snapshots = cur.fetchall()
            fresh = late_observation(ticker, opened, closed, snapshots, early_payload(cur, ticker))["strategies"]
            missing = {name: arm for name, arm in fresh.items() if name not in present}
            cur.execute("""UPDATE research.paper_late_observations
                           SET payload = jsonb_set(payload, '{strategies}', (payload->'strategies') || %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(missing, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER LATE ARMS ADDED to %s recorded markets", updated)
    return updated + regate(conn)


def regate(conn):
    """Re-evaluate Early-gate arms recorded as missing_gate once the early observation has gate60 (backfilled
    replay input). Only missing_gate arms change; everything else is untouched. Returns rows updated."""
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT o.ticker, o.open_time, m.close_time, e.payload
                       FROM research.paper_late_observations o JOIN public.markets m ON m.ticker=o.ticker
                       JOIN research.paper_observations e ON e.experiment=o.experiment AND e.ticker=o.ticker
                       WHERE o.experiment=%s AND e.payload ? 'gate60' AND jsonb_typeof(e.payload->'gate60')='object'
                         AND EXISTS (SELECT 1 FROM jsonb_each(o.payload->'strategies') s
                                     WHERE s.key = ANY(%s) AND s.value->>'skip_reason' = 'missing_gate')""",
                    (EXPERIMENT, list(LATE_GATED)))
        for ticker, opened, closed, early in cur.fetchall():
            cur.execute(LATE_SNAPSHOTS_SQL, (ticker, MARKET_SECONDS))
            fresh = late_observation(ticker, opened, closed, cur.fetchall(), early)["strategies"]
            cur.execute("SELECT payload->'strategies' FROM research.paper_late_observations WHERE experiment=%s "
                        "AND ticker=%s", (EXPERIMENT, ticker))
            present = cur.fetchone()[0]
            redo = {name: dict(fresh[name], regated=True) for name in LATE_GATED
                    if (present.get(name) or {}).get("skip_reason") == "missing_gate"}
            cur.execute("""UPDATE research.paper_late_observations
                           SET payload = jsonb_set(payload, '{strategies}', (payload->'strategies') || %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(redo, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER LATE EARLY-GATE re-evaluated on %s markets", updated)
    return updated


def coverage(conn):
    with conn, conn.cursor() as cur:
        cur.execute(COVERAGE_SQL, (EXPERIMENT, LATE_SINCE))
        settled, with_late, recorded = cur.fetchone()
    return {"settled": settled, "with_late_rows": with_late, "recorded": recorded}


def report_late(conn):
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT o.payload, m.result FROM research.paper_late_observations o
                       LEFT JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s ORDER BY o.open_time, o.ticker""", (EXPERIMENT,))
        return summarize(cur.fetchall(), LATE_SINCE, f"{EXPERIMENT}_late", tuple(LATE_STRATEGIES))


def late_lines(conn):
    count = coverage(conn)
    lines = report_lines(report_late(conn))
    lines.insert(1, f"PAPER LATE COVERAGE since={LATE_SINCE.isoformat()} settled={count['settled']} "
                    f"with_late_rows={count['with_late_rows']} recorded={count['recorded']}")
    return lines


def main():
    parser = argparse.ArgumentParser(description="Backfill and report the late-entry paper arms (no requests).")
    parser.add_argument("--json", action="store_true", help="Print the full JSON report")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = connect()
    try:
        initialize(conn)
        initialize_late(conn)
        logging.info("PAPER LATE BACKFILL recorded=%s", collect_late(conn))
        if args.json:
            print(json.dumps({"coverage": coverage(conn), "report": report_late(conn)}, indent=2), flush=True)
        for line in late_lines(conn):
            print(line, flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
