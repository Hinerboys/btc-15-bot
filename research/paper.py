"""Prospective, snapshot-based paper comparison. Never submits orders."""
import argparse
import json
import logging
import math
import os
import time

from research.evaluate import fee, wilson

EXPERIMENT = "delayed_gap_v2"
GAP_STRATEGIES = {"gap_15": 15, "gap_25": 25, "gap_35": 35,
                  "gap_50": 50, "gap_62_50": 62.5}
STRATEGIES = (*GAP_STRATEGIES, "mastermind", "gap_50_mastermind")

DDL = """
CREATE SCHEMA IF NOT EXISTS research;
CREATE TABLE IF NOT EXISTS research.paper_experiments (
  id text PRIMARY KEY, started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS research.paper_observations (
  experiment text NOT NULL REFERENCES research.paper_experiments(id),
  ticker text NOT NULL, open_time timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  payload jsonb NOT NULL, PRIMARY KEY (experiment, ticker)
);
"""

MARKETS_SQL = """
SELECT m.ticker, m.open_time, m.close_time,
       p.captured_at, p.spot, p.spot_time,
       q.captured_at, p.strike, q.yes_bid, q.yes_ask, q.yes_bid_size, q.yes_ask_size,
       w.decision, w.score_total, w.model_version, w.decided_at, w.seconds_since_open
FROM public.markets m
LEFT JOIN LATERAL (
  SELECT captured_at, spot, spot_time, strike FROM public.snapshots
  WHERE ticker=m.ticker AND kind='open'
    AND captured_at >= m.open_time + interval '55 seconds'
    AND captured_at <= m.open_time + interval '60 seconds'
    AND spot IS NOT NULL AND spot_time IS NOT NULL
    AND spot_time <= captured_at
    AND spot_time <= m.open_time + interval '60 seconds'
    AND spot_time >= m.open_time + interval '55 seconds'
  ORDER BY captured_at DESC LIMIT 1
) p ON true
LEFT JOIN LATERAL (
  SELECT captured_at, yes_bid, yes_ask, yes_bid_size, yes_ask_size
  FROM public.snapshots
  WHERE ticker=m.ticker AND kind='open'
    AND captured_at >= m.open_time + interval '70 seconds'
    AND captured_at <= m.open_time + interval '75 seconds'
  ORDER BY captured_at LIMIT 1
) q ON true
LEFT JOIN LATERAL (
  SELECT decision, score_total, model_version, decided_at, seconds_since_open
  FROM public.predictions
  WHERE ticker=m.ticker
    AND decided_at >= m.open_time + interval '55 seconds'
    AND decided_at <= m.open_time + interval '90 seconds'
    AND score_total IS NOT NULL
  ORDER BY decided_at LIMIT 1
) w ON true
WHERE m.ticker LIKE 'KXBTC15M-%%'
  AND m.open_time >= (SELECT started_at FROM research.paper_experiments WHERE id=%s)
  AND m.open_time + interval '180 seconds' <= clock_timestamp()
  AND NOT EXISTS (SELECT 1 FROM research.paper_observations o
                  WHERE o.experiment=%s AND o.ticker=m.ticker)
ORDER BY m.open_time, m.ticker
LIMIT 200
"""


def number(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def observation(row):
    (ticker, opened, closed, spot_at, spot, spot_time, quote_at, strike, bid, ask,
     bid_size, ask_size, model_decision, model_score, model_version, model_at,
     model_seconds) = row
    spot, strike, bid, ask, bid_size, ask_size = map(
        number, (spot, strike, bid, ask, bid_size, ask_size))
    result = {"ticker": ticker, "open_time": opened.isoformat(), "close_time": closed.isoformat(),
              "spot_captured_at": spot_at.isoformat() if spot_at else None,
              "spot_time": spot_time.isoformat() if spot_time else None,
              "quote_at": quote_at.isoformat() if quote_at else None,
              "spot": spot, "strike": strike, "yes_bid": bid, "yes_ask": ask,
              "yes_bid_size": bid_size, "yes_ask_size": ask_size,
              "mastermind_decision": model_decision,
              "mastermind_score": number(model_score), "mastermind_model": model_version,
              "mastermind_at": model_at.isoformat() if model_at else None,
              "mastermind_seconds_since_open": number(model_seconds), "strategies": {}}
    gap = spot - strike if spot is not None and strike is not None and spot > 0 and strike > 0 else None
    result["gap"] = gap
    book_ok = bid is not None and ask is not None and 0 < bid <= ask < 1
    mastermind = {"UP": "yes", "DOWN": "no"}.get(model_decision)

    def add_strategy(name, direction, reason, signal_at):
        quote_after_signal = (quote_at is not None and signal_at is not None
                              and quote_at >= signal_at)
        usable_book = book_ok and quote_after_signal
        price = (ask if direction == "yes" else 1 - bid) if direction and usable_book else None
        size = (ask_size if direction == "yes" else bid_size) if direction and usable_book else None
        executable = price is not None and size is not None and size >= 1
        if direction and not quote_after_signal:
            reason = "missing_quote" if quote_at is None else "quote_precedes_signal"
        elif direction and not book_ok:
            reason = "missing_quote"
        elif direction and not executable:
            reason = "insufficient_displayed_size"
        result["strategies"][name] = {
            "direction": direction, "observed_ask": price, "displayed_size": size,
            "simulated_entry": price if executable else None, "skip_reason": reason}

    for name, threshold in GAP_STRATEGIES.items():
        direction = None if gap is None or abs(gap) <= threshold else ("yes" if gap > 0 else "no")
        reason = "missing_signal" if gap is None else "below_threshold" if not direction else None
        add_strategy(name, direction, reason, spot_at)
    add_strategy("mastermind", mastermind,
                 "missing_mastermind" if model_decision is None else
                 "mastermind_stay" if mastermind is None else None, model_at)
    gap_50 = result["strategies"]["gap_50"]["direction"]
    if gap_50 is None:
        combined = None
        combined_reason = result["strategies"]["gap_50"]["skip_reason"]
    elif mastermind is None:
        combined = None
        combined_reason = ("missing_mastermind" if model_decision is None else "mastermind_stay")
    elif gap_50 != mastermind:
        combined = None
        combined_reason = "mastermind_disagrees"
    else:
        combined = gap_50
        combined_reason = None
    add_strategy("gap_50_mastermind", combined, combined_reason, model_at)
    return result


def summarize(rows, started_at):
    output = {"experiment": EXPERIMENT, "started_at": started_at.isoformat(),
              "observed_markets": len(rows), "strategies": {}, "days_utc": {}}
    output["strategies"] = strategy_summary(rows)
    for day in sorted({payload["open_time"][:10] for payload, _ in rows}):
        subset = [(payload, result) for payload, result in rows if payload["open_time"][:10] == day]
        output["days_utc"][day] = {"observed_markets": len(subset),
                                    "strategies": strategy_summary(subset)}
    return output


def strategy_summary(rows):
    output = {}
    for name in STRATEGIES:
        selected = [(payload["strategies"][name], outcome) for payload, outcome in rows]
        signals = sum(item["direction"] is not None for item, _ in selected)
        settled_signals = [(item, outcome) for item, outcome in selected
                           if item["direction"] is not None and outcome in ("yes", "no")]
        signal_wins = sum(item["direction"] == outcome for item, outcome in settled_signals)
        simulated = [(item, outcome) for item, outcome in selected if item["simulated_entry"] is not None]
        settled = [(item, outcome) for item, outcome in simulated if outcome in ("yes", "no")]
        wins = sum(item["direction"] == outcome for item, outcome in settled)
        pnl = [int(item["direction"] == outcome) - item["simulated_entry"] -
               fee(item["simulated_entry"]) for item, outcome in settled]
        reasons = {}
        for item, _ in selected:
            if item["skip_reason"]:
                reasons[item["skip_reason"]] = reasons.get(item["skip_reason"], 0) + 1
        output[name] = {
            "signals": signals, "signal_coverage": signals / len(rows) if rows else None,
            "signals_settled": len(settled_signals), "signal_wins": signal_wins,
            "signal_accuracy": signal_wins / len(settled_signals) if settled_signals else None,
            "signal_accuracy_wilson95": wilson(signal_wins, len(settled_signals)),
            "simulated_entries": len(simulated), "settled": len(settled),
            "wins": wins, "accuracy": wins / len(settled) if settled else None,
            "accuracy_wilson95": wilson(wins, len(settled)),
            "mean_net_per_contract": sum(pnl) / len(pnl) if pnl else None,
            "total_net": sum(pnl) if pnl else None, "skip_reasons": reasons}
    return output


def connect():
    import psycopg2
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    return psycopg2.connect(url, connect_timeout=10, application_name="btc15_paper_research",
                            options="-c statement_timeout=15000 -c lock_timeout=2000")


def initialize(conn):
    with conn, conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute("INSERT INTO research.paper_experiments(id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (EXPERIMENT,))
        cur.execute("SELECT started_at FROM research.paper_experiments WHERE id=%s", (EXPERIMENT,))
        return cur.fetchone()[0]


def collect(conn):
    observations = []
    with conn, conn.cursor() as cur:
        cur.execute(MARKETS_SQL, (EXPERIMENT, EXPERIMENT))
        rows = cur.fetchall()
        for row in rows:
            data = observation(row)
            cur.execute("""INSERT INTO research.paper_observations(experiment,ticker,open_time,payload)
                           VALUES (%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                        (EXPERIMENT, row[0], row[1], json.dumps(data, allow_nan=False)))
            if cur.rowcount:
                observations.append(data)
    for data in observations:
        logging.info("PAPER OBSERVATION %s", json.dumps(data, allow_nan=False))
    return len(rows)


def report(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT started_at FROM research.paper_experiments WHERE id=%s", (EXPERIMENT,))
        row = cur.fetchone()
        if not row:
            raise RuntimeError("Paper experiment not initialized")
        start = row[0]
        cur.execute("""SELECT o.payload, m.result FROM research.paper_observations o
                       LEFT JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s ORDER BY o.open_time, o.ticker""", (EXPERIMENT,))
        return summarize(cur.fetchall(), start)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true", help="Print current report and exit")
    parser.add_argument("--once", action="store_true", help="Collect once, report and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = connect()
    try:
        if not args.report:
            start = initialize(conn)
            logging.info("PAPER START experiment=%s prospective_start=%s; no orders", EXPERIMENT, start)
        while True:
            if not args.report:
                collect(conn)
            print(json.dumps(report(conn), indent=2), flush=True)
            if args.once or args.report:
                break
            time.sleep(120)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
