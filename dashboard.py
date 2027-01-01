"""Read-mostly web dashboard for the BTC and coin (ETH/SOL/XRP) workers.

Run: DATABASE_URL=<postgres url> DASHBOARD_PASSWORD=<secret> python dashboard.py   (PORT defaults to 8080)
Everything is behind HTTP Basic auth (any username). The only write is the update-log note form, which creates and
fills `dashboard_updates`; trading tables are read in a read-only session and no exchange call is made.
Paper orders are never settled by the trader, so their P&L here is hypothetical: the market result from `markets`
(or `collector.markets`), the full size at the recorded limit price, and the taker fee ceil(7 * C * p * (1 - p)) cents.
"""
import hmac
import json
import logging
import os
import sys
from base64 import b64decode
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import psycopg2

LOG = logging.getLogger("dashboard")
LA = ZoneInfo("America/Los_Angeles")
ET = ZoneInfo("America/New_York")
PAGE = Path(__file__).with_name("dashboard.html")
BOTS = {"btc": "trader_orders", "coins": "coin_trader_orders"}
STATE = {"btc": "trader_state", "coins": "coin_trader_state"}
COIN_PREFIXES = {"KXETH15M": "ETH", "KXSOL15M": "SOL", "KXXRP15M": "XRP"}
LATE_RULES = {"leader": "Late 80", "leader70": "Late 70", "sniper": "Sniper"}
ORDER_COLUMNS = ("client_order_id, ticker, direction, outcome, price_cents, contracts, mode, status, filled, "
                 "created_at, close_time, result, cost, fees, payout, pnl, reconciled_at, error, entry_kind, late_rule")
LOG_LIMIT = 300
RECENT_LIMIT = 50
STALE_S = 3600
UPDATES_SCHEMA = """CREATE TABLE IF NOT EXISTS dashboard_updates (
    id BIGSERIAL PRIMARY KEY,
    bot TEXT NOT NULL CHECK (bot IN ('btc', 'coins')),
    mode TEXT NOT NULL CHECK (mode IN ('live', 'paper')),
    kind TEXT NOT NULL CHECK (kind IN ('change', 'deploy')),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)"""

GUIDE = {
    "btc": [
        {"name": "Early (opening)",
         "text": "Buys once per market, about 60 s after open (scan marks, BTC_ENTRY_BUY_MARKS_S). Signal "
                 "spot_vs_strike: buy the side BTC spot favors when spot is at least $35 from the strike (deployed "
                 "value; code default $15). Ask must be 40-70 cents, and a 5-60 s lockout cancels the entry if the ask "
                 "runs above the cap. An opening skip filter blocks entries after a same-direction streak of 4, in "
                 "the top/bottom 20% of the 3 h range, or after a 1 h move over $360 in the entry direction."},
        {"name": "Late 80 (leader)",
         "text": "Between 300 and 120 s before close, buys the side spot favors at the first snapshot whose ask is "
                 "80-90 cents and BTC spot moved less than $53 over the prior 180 s (calm filter). Optional "
                 "anti-spike skip. Independent of the opening signal."},
        {"name": "Late 70",
         "text": "Opt-in. Buys the leader at the first snapshot with 90-45 s left whose ask is 70-80 cents. No calm "
                 "check. Enabled only by a positive BTC_LATE_CONTRACTS_70 or BTC_LATE_LEADER70_ENABLED."},
        {"name": "Sniper",
         "text": "One snapshot nearest 60 s before close (+/- 6 s). Buys the spot-favored side when spot is under $20 "
                 "from the strike and the ask is 50-95 cents."},
        {"name": "Mastermind scorer (paper predictions)",
         "text": "scoring.py turns BTC price changes and recent results into an UP / DOWN / STAY call for every "
                 "market. Calls are recorded and graded in `predictions`; no order unless BTC_ENTRY_SIGNAL=scorer."},
        {"name": "Live vs paper",
         "text": "Live orders go to Kalshi only when BTC_SAFETY_LIVE=1. Otherwise each decision is stored as a paper "
                 "order (mode=paper) and nothing is sent. Late rules in shadow mode only log verdicts."},
    ],
    "coins": [
        {"name": "Same rules as BTC, per-coin thresholds",
         "text": "ETH, SOL and XRP use the Early, Late 80 (calm), Late 70 and Sniper rules, each switchable per coin "
                 "(COIN_<COIN>_EARLY, _LATE80, _LATE80_CALM, _LATE70, _SNIPER). Distances are in dollars per coin."},
        {"name": "ETH",
         "text": "Default: Early only. Early gap $1.1428; calm range $1.730567; sniper gap $0.653044."},
        {"name": "SOL",
         "text": "Default: Late 80 only, without the range filter. Early gap $0.0482; calm range $0.072982; sniper "
                 "gap $0.027540."},
        {"name": "XRP",
         "text": "Default: Late 80 only, without the range filter. Early gap $0.0006; calm range $0.000893; sniper "
                 "gap $0.000337."},
        {"name": "Early (coins)",
         "text": "1:00 scan, ask 40-69 cents, 70-cent lockout, no BTC-specific historical skip filters. Max entry "
                 "spread 2 cents (COIN_MAX_SPREAD_CENTS)."},
        {"name": "Live vs paper",
         "text": "Coins trade live only with COIN_LIVE=1; otherwise orders are recorded in coin_trader_orders as "
                 "paper. Loss limits (COIN_DAILY_LOSS_LIMIT_USD, COIN_DEPLOY_LOSS_LIMIT_USD) cover all coin rules."},
    ],
    "note": "Guide text comes from README.md / SETTINGS.md and the code defaults; it is not read from Railway, so "
            "confirm deployed values in the startup `trade setup` log lines.",
}


def num(value):
    return None if value is None else Decimal(str(value))


def flt(value):
    return None if value is None else float(value)


def parse_time(value):
    if value is None:
        return None
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def la_day(value):
    return parse_time(value).astimezone(LA).date().isoformat()


def settled_since_et_midnight(orders):
    """Same window as the bot's daily loss check: settled (reconciled) since the last New York midnight."""
    start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    return [o for o in orders if o["reconciled_at"] and parse_time(o["reconciled_at"]) >= start]


def strategy(order):
    if order["late_rule"] in LATE_RULES:
        return LATE_RULES[order["late_rule"]]
    return "Early" if order["entry_kind"] == "opening" else "Late 80/sniper (pre-split)"


def coin_of(ticker):
    return COIN_PREFIXES.get(ticker.split("-")[0], "BTC" if ticker.startswith("KXBTC") else "?")


def paper_pnl(order, result):
    """(pnl, fees) of a paper order at its limit price, or (None, None) while the market is unsettled."""
    if result not in ("yes", "no"):
        return None, None
    contracts, price = Decimal(order["contracts"]), Decimal(order["price_cents"]) / 100
    fee = (7 * contracts * price * (1 - price)).to_integral_value(ROUND_CEILING) / 100
    payout = contracts if result == order["outcome"] else Decimal(0)
    return payout - contracts * price - fee, fee


def rows(cur, sql, params=()):
    cur.execute(sql, params)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def exists(cur, name):
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (name,))
    return cur.fetchone()[0]


def market_results(cur, tickers):
    results = {}
    for table in ("markets", "collector.markets"):
        if tickers and exists(cur, table):
            for r in rows(cur, "SELECT ticker, result FROM %s WHERE ticker = ANY(%%s)" % table, (list(tickers),)):
                results.setdefault(r["ticker"], r["result"])
    return results


def load_orders(cur, bot, mode):
    table = BOTS[bot]
    if not exists(cur, table):
        return []
    orders = rows(cur, "SELECT %s FROM %s WHERE mode = %%s ORDER BY created_at DESC" % (ORDER_COLUMNS, table), (mode,))
    results = market_results(cur, {o["ticker"] for o in orders}) if mode == "paper" else {}
    out = []
    for o in orders:
        o["strategy"], o["coin"] = strategy(o), coin_of(o["ticker"])
        if mode == "paper":
            o["market_result"] = results.get(o["ticker"])
            o["pnl"], o["fees"] = paper_pnl(o, o["market_result"])
            o["filled"] = o["contracts"]
            o["won"] = None if o["pnl"] is None else o["market_result"] == o["outcome"]
        else:
            filled = num(o["filled"]) or Decimal(0)
            o["market_result"] = o["result"]
            o["won"] = None if o["pnl"] is None or not filled else o["result"] == o["outcome"]
        out.append(o)
    return out


def stale(order):
    """A filled order still unsettled long after its market closed; the bot's own settle grace is 10 minutes."""
    close = parse_time(order["close_time"])
    return order["pnl"] is None and close is not None and (datetime.now(timezone.utc) - close).total_seconds() > STALE_S


def tally(orders):
    """Counts and money over the orders that filled (live) or were recorded (paper). Stale unsettled orders are
    left out of every figure and only counted as `incomplete`."""
    took = [o for o in orders if (num(o["filled"]) or 0) > 0]
    incomplete = [o for o in took if stale(o)]
    took = [o for o in took if not stale(o)]
    settled = [o for o in took if o["pnl"] is not None]
    wins = sum(1 for o in settled if o["won"])
    return {"orders": len(orders) - len(incomplete), "filled": len(took), "settled": len(settled), "wins": wins,
            "losses": len(settled) - wins, "pending": len(took) - len(settled), "incomplete": len(incomplete),
            "win_rate": flt(Decimal(wins) / len(settled)) if settled else None,
            "pnl": flt(sum((num(o["pnl"]) for o in settled), Decimal(0))),
            "fees": flt(sum((num(o["fees"]) or Decimal(0) for o in settled), Decimal(0)))}


def group(orders, key):
    buckets = defaultdict(list)
    for o in orders:
        buckets[key(o)].append(o)
    return {name: tally(items) for name, items in sorted(buckets.items())}


def deploy_marker(cur, bot, mode):
    """Process start the trader recorded in its state table; else the latest manual 'deploy' update."""
    if exists(cur, STATE[bot]):
        found = rows(cur, "SELECT value FROM %s WHERE name = 'deploy_started_at'" % STATE[bot])
        if found and parse_time(found[0]["value"]):
            return parse_time(found[0]["value"])
    if not exists(cur, "dashboard_updates"):
        return None
    found = rows(cur, "SELECT max(created_at) AS at FROM dashboard_updates WHERE bot = %s AND mode = %s "
                      "AND kind = 'deploy'", (bot, mode))
    return found[0]["at"] if found else None


def settled_at(order, mode):
    return order["reconciled_at"] if mode == "live" else order["created_at"]


def overview(cur):
    today = datetime.now(LA).date().isoformat()
    out = {"today": today, "bots": {}}
    for bot in BOTS:
        section = {}
        for mode in ("live", "paper"):
            orders = load_orders(cur, bot, mode)
            marker = deploy_marker(cur, bot, mode)
            since = [o for o in orders if marker and settled_at(o, mode) and parse_time(settled_at(o, mode)) >= marker]
            section[mode] = {
                "total": tally(orders),
                "today": tally(settled_since_et_midnight(orders) if mode == "live"
                               else [o for o in orders if la_day(o["created_at"]) == today]),
                "deploy": tally(since) if marker else None,
                "deploy_at": marker.isoformat() if marker else None,
                "by_strategy": group(orders, lambda o: o["strategy"]),
                "by_coin": group(orders, lambda o: o["coin"]) if bot == "coins" else None,
                "orders": [jsonable(o) for o in orders[:RECENT_LIMIT]],
            }
        out["bots"][bot] = section
    return out


def jsonable(row):
    return {k: (v.isoformat() if isinstance(v, datetime) else flt(v) if isinstance(v, Decimal) else v)
            for k, v in row.items()}


def logs(cur, bot, mode):
    orders = load_orders(cur, bot, mode)
    out = {"summary": tally(orders), "by_strategy": group(orders, lambda o: o["strategy"]),
           "by_status": dict(sorted(group(orders, lambda o: o["status"]).items())),
           "by_coin": group(orders, lambda o: o["coin"]) if bot == "coins" else None,
           "by_day": group(orders, lambda o: la_day(o["created_at"])),
           "orders": [jsonable(o) for o in orders[:LOG_LIMIT]], "limit": LOG_LIMIT}
    if bot == "btc" and exists(cur, "predictions"):
        calls = rows(cur, "SELECT decision, correct FROM predictions")
        graded = [c for c in calls if c["decision"] in ("UP", "DOWN") and c["correct"] is not None]
        out["predictions"] = {"UP": sum(c["decision"] == "UP" for c in calls),
                              "DOWN": sum(c["decision"] == "DOWN" for c in calls),
                              "STAY": sum(c["decision"] == "STAY" for c in calls),
                              "graded": len(graded), "correct": sum(bool(c["correct"]) for c in graded)}
    if bot == "btc" and mode == "live" and exists(cur, "skip_log"):
        out["skips"] = {r["reason"]: flt(r["n"]) for r in rows(
            cur, "SELECT reason, sum(n) AS n FROM skip_log GROUP BY reason ORDER BY 2 DESC")}
    return out


def settings(cur, bot):
    """The settings snapshot the bot stored at startup, or None before it has run the updated code."""
    if not exists(cur, STATE[bot]):
        return None
    found = rows(cur, "SELECT value, updated_at FROM %s WHERE name = 'settings_snapshot'" % STATE[bot])
    if not found:
        return None
    return {"sections": json.loads(found[0]["value"]), "updated_at": found[0]["updated_at"]}


def updates(cur, bot, mode):
    if not exists(cur, "dashboard_updates"):
        return []
    return [jsonable(r) for r in rows(
        cur, "SELECT id, bot, mode, kind, title, body, created_at FROM dashboard_updates "
             "WHERE bot = %s AND mode = %s ORDER BY created_at DESC LIMIT 200", (bot, mode))]


def add_update(url, bot, mode, kind, title, body):
    with closing(psycopg2.connect(url, connect_timeout=10)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(1550001510)")
            cur.execute(UPDATES_SCHEMA)
            cur.execute("INSERT INTO dashboard_updates (bot, mode, kind, title, body) VALUES (%s, %s, %s, %s, %s)",
                        (bot, mode, kind, title, body))


def read(url, fn, *args):
    with closing(psycopg2.connect(url, connect_timeout=10)) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with conn.cursor() as cur:
            return fn(cur, *args)


class Handler(BaseHTTPRequestHandler):
    server_version = "dashboard"
    password = ""
    database_url = ""

    def log_message(self, fmt, *args):
        LOG.debug(fmt, *args)

    def authorized(self):
        header = self.headers.get("Authorization", "")
        try:
            supplied = b64decode(header.split(" ", 1)[1]).decode().split(":", 1)[1] if header.startswith("Basic ") else ""
        except (IndexError, ValueError):
            supplied = ""
        return hmac.compare_digest(supplied.encode(), self.password.encode())

    def send(self, status, body, ctype="application/json", extra=()):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def reply(self, status, payload):
        self.send(status, json.dumps(payload))

    def challenge(self):
        self.send(401, "Authentication required", "text/plain", [("WWW-Authenticate", 'Basic realm="dashboard"')])

    @staticmethod
    def choice(query, name, allowed):
        value = (query.get(name) or [""])[0]
        return value if value in allowed else None

    def do_GET(self):
        if not self.authorized():
            return self.challenge()
        url = urlparse(self.path)
        query = parse_qs(url.query)
        try:
            if url.path == "/":
                return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/guide":
                return self.reply(200, GUIDE)
            if url.path == "/api/overview":
                return self.reply(200, read(self.database_url, overview))
            if url.path == "/api/settings" and self.choice(query, "bot", BOTS):
                return self.reply(200, read(self.database_url, settings, self.choice(query, "bot", BOTS)))
            bot, mode = self.choice(query, "bot", BOTS), self.choice(query, "mode", ("live", "paper"))
            if url.path in ("/api/logs", "/api/updates") and bot and mode:
                fn = logs if url.path == "/api/logs" else updates
                return self.reply(200, read(self.database_url, fn, bot, mode))
            self.reply(404, {"error": "not found"})
        except psycopg2.Error as exc:
            LOG.error("database error on %s: %s", url.path, type(exc).__name__)
            self.reply(503, {"error": "database unavailable"})

    def do_POST(self):
        if not self.authorized():
            return self.challenge()
        if self.path != "/api/updates" or self.headers.get("X-Dashboard") != "1":
            return self.reply(404, {"error": "not found"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(min(size, 20000)))
            bot, mode, kind = data.get("bot"), data.get("mode"), data.get("kind", "change")
            title, body = str(data.get("title", "")).strip(), str(data.get("body", "")).strip()
        except (ValueError, AttributeError):
            return self.reply(400, {"error": "bad request"})
        if bot not in BOTS or mode not in ("live", "paper") or kind not in ("change", "deploy") \
                or not title or len(title) > 200 or len(body) > 5000:
            return self.reply(400, {"error": "invalid fields"})
        try:
            add_update(self.database_url, bot, mode, kind, title, body)
        except psycopg2.Error as exc:
            LOG.error("database error on update: %s", type(exc).__name__)
            return self.reply(503, {"error": "database unavailable"})
        self.reply(201, {"ok": True})


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    Handler.database_url = os.environ.get("DATABASE_URL", "")
    Handler.password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not Handler.database_url or not Handler.password:
        print("DATABASE_URL and DASHBOARD_PASSWORD are required.", file=sys.stderr)
        return 1
    port = int(os.environ.get("PORT", "8080"))
    LOG.info("dashboard listening on port %d", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
