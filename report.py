"""Read-only results by Los Angeles day and overall; no trading imports or exchange calls."""
import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import psycopg2

LA = ZoneInfo("America/Los_Angeles")


def connect(url):
    if url.startswith("sqlite:///"):
        path = Path(url[len("sqlite:///"):]).resolve()
        conn = sqlite3.connect("file:%s?mode=ro" % quote(str(path)), uri=True)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        return conn
    conn = psycopg2.connect(url, connect_timeout=10)
    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
    return conn


def rows(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        names = [column[0] for column in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        cur.close()


def day(value):
    at = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(LA).date().isoformat()


def tables(conn):
    if isinstance(conn, sqlite3.Connection):
        query = "SELECT name FROM sqlite_master WHERE type = 'table'"
    else:
        query = "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = current_schema()"
    return {row["name"] for row in rows(conn, query)}


def percent(wins, total):
    return "N/A" if not total else "%.2f%% (%d/%d)" % (100 * wins / total, wins, total)


def summary(predictions, orders, skips):
    decisions = Counter(p["decision"] for p in predictions)
    calls = [p for p in predictions if p["decision"] in ("UP", "DOWN") and p["correct"] is not None]
    lines = ["predictions: " + ", ".join("%s=%d" % (d, decisions[d]) for d in ("UP", "DOWN", "STAY")),
             "graded UP/DOWN accuracy: " + percent(sum(bool(p["correct"]) for p in calls), len(calls))]
    for direction in ("UP", "DOWN"):
        selected = [p for p in calls if p["decision"] == direction]
        lines.append("  %s accuracy: %s" % (direction, percent(sum(bool(p["correct"]) for p in selected),
                                                             len(selected))))
    counts = Counter((o["mode"], o["status"]) for o in orders)
    lines.append("trader_orders by mode/status: " +
                 (", ".join("%s/%s=%d" % (*key, n) for key, n in sorted(counts.items())) or "none"))
    groups = defaultdict(list)
    groups["all"] = orders
    for order in orders:
        groups["%s/%s" % (order["mode"], order["direction"])].append(order)
    for label, selected in sorted(groups.items()):
        filled = [o for o in selected if Decimal(str(o["filled"])) > 0]
        settled_live = [o for o in filled if o["mode"] == "live" and o["pnl"] is not None]
        money = []
        for field in ("cost", "fees", "pnl"):
            known = [Decimal(str(o[field])) for o in selected if o[field] is not None]
            money.append("%s=$%.4f (unknown=%d)" % (field, sum(known, Decimal(0)), len(selected) - len(known)))
        lines.append("%s: filled=%d, %s" % (label, len(filled), ", ".join(money)))
        lines.append("  filled live win rate (net pnl > 0): %s; pending pnl=%d" %
                     (percent(sum(Decimal(str(o["pnl"])) > 0 for o in settled_live), len(settled_live)),
                      sum(o["mode"] == "live" and o["pnl"] is None for o in filled)))
    reasons = Counter()
    for skip in skips:
        reasons[skip["reason"]] += skip["n"]
    lines.append("prediction/capture skips (by first occurrence day): " +
                 (", ".join("%s=%d" % item for item in sorted(reasons.items())) or "none"))
    return "\n".join(lines)


def render(conn):
    have = tables(conn)
    predictions = rows(conn, "SELECT decision, correct, decided_at FROM predictions") if "predictions" in have else []
    orders = rows(conn, "SELECT mode, status, direction, filled, cost, fees, pnl, created_at FROM trader_orders") \
        if "trader_orders" in have else []
    skips = rows(conn, "SELECT reason, n, first_at FROM skip_log") if "skip_log" in have else []
    daily = defaultdict(lambda: ([], [], []))
    for index, (data, timestamp) in enumerate(((predictions, "decided_at"), (orders, "created_at"),
                                              (skips, "first_at"))):
        for row in data:
            daily[day(row[timestamp])][index].append(row)
    sections = ["Results (America/Los_Angeles); orders attributed to entry day, amounts in dollars."]
    missing = {"predictions", "trader_orders", "skip_log"} - have
    if missing:
        sections.append("Tables not present: " + ", ".join(sorted(missing)))
    for date, data in sorted(daily.items()):
        sections.append("\n%s\n%s" % (date, summary(*data)))
    sections.append("\nOverall\n" + summary(predictions, orders, skips))
    sections.append("\nTrade skip reasons and TRADE_SIGNAL source are only in logs, not stored. "
                    "Mode/direction breakdowns above are not signal-source attribution. "
                    "A minimal future addition is a separate trade_decisions table "
                    "(ticker, decided_at, signal, direction, status, reason), populated by the hook; "
                    "this report does not create or write it.")
    return "\n".join(sections)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", help="PostgreSQL URL/DSN or sqlite:///path (defaults to DATABASE_URL)")
    args = parser.parse_args(argv)
    url = args.database_url or os.environ.get("DATABASE_URL")
    if not url:
        parser.error("DATABASE_URL is missing; supply --database-url")
    try:
        with closing(connect(url)) as conn:
            print(render(conn))
    except (psycopg2.Error, sqlite3.Error, ValueError, TypeError) as exc:
        # Connection errors can contain the URL/password. Do not echo exception text.
        print("Report failed (%s); check database access and schema. No data was written." %
              type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
