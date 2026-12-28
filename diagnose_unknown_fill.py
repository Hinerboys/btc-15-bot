"""Read-only incident report. Run with the worker's Railway environment; output contains private trading data."""
import json
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import psycopg2.extras

import kalshi_client as kc
import risk
import store

START = datetime.fromisoformat("2026-12-27T10:00:00+00:00")
END = None
FOREIGN_ORDER = "01a2b761-0ac0-7d2f-a638-cf9fc60292cb"
OUR_ORDER = "01a2b761-0ea8-77ab-a97f-7c7bca18045e"
TICKER = "KXBTC15M-26DEC270715-15"
ORDER_FIELDS = ("order_id", "client_order_id", "ticker", "market_ticker", "created_time", "created_at",
                "status", "side", "action", "outcome_side", "book_side", "type", "yes_price", "no_price",
                "yes_price_dollars", "no_price_dollars", "price", "initial_count", "initial_count_fp",
                "fill_count", "fill_count_fp", "remaining_count", "remaining_count_fp", "subaccount_number",
                "source", "order_source", "is_api")
FILL_FIELDS = ("fill_id", "trade_id", "order_id", "ticker", "market_ticker", "created_time", "created_at",
               "ts", "side", "action", "outcome_side", "book_side", "count", "count_fp", "yes_price",
               "no_price", "yes_price_dollars", "no_price_dollars", "fee_cost", "is_taker", "subaccount_number")


def timestamp(item):
    value = next((item.get(key) for key in ("created_time", "created_at", "ts") if item.get(key) is not None), None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value / 1000 if value > 100000000000 else value, timezone.utc)
    if isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
    raise ValueError("unreadable event timestamp for order_id=%s fill_id=%s" %
                     (item.get("order_id"), item.get("fill_id")))


def window(items, *, end=None):
    end = end or END or datetime.now(timezone.utc)
    return [item for item in items if START <= timestamp(item) < end]


def select(item, fields):
    return {field: item[field] for field in fields if field in item and item[field] is not None}


def database(conn):
    conn.set_session(readonly=True, autocommit=True)
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT client_order_id, ticker, exchange_order_id, created_at, mode, status, direction, outcome, "
                    "price_cents, contracts, filled, balance_before, reconciled_at, result, cost, fees, payout, pnl, "
                    "error FROM trader_orders "
                    "WHERE mode = 'live' ORDER BY created_at")
        orders = [dict(row) for row in cur.fetchall()]
        cur.execute("SELECT name, value, updated_at FROM trader_state WHERE name IN ('halt', 'kill_switch')")
        states = [dict(row) for row in cur.fetchall()]
        cur.execute("SELECT fill_id, exchange_order_id, ticker, contracts, price, fee, filled_at "
                    "FROM trader_fills WHERE ticker = %s ORDER BY filled_at", (TICKER,))
        fills = [dict(row) for row in cur.fetchall()]
    return orders, states, fills


def report(client, orders, states, saved_fills, *, exchange_index=2):
    end = END or datetime.now(timezone.utc)
    known = {row["exchange_order_id"]: row for row in orders if row["exchange_order_id"]}
    exchange_orders = window(client.list_orders(min_ts=int(START.timestamp())), end=end)
    exchange_fills = window(client.list_fills(min_ts=int(START.timestamp())), end=end)
    balance = client.get_balance(exchange_index, force=True)
    exchange_orders_by_id = {item.get("order_id"): item for item in exchange_orders}
    target = client.get_order(FOREIGN_ORDER)
    own = client.get_order(OUR_ORDER)
    market = client.get_market(TICKER)

    def annotate(item, fields):
        output = select(item, fields)
        order_id = item.get("order_id")
        row = known.get(order_id)
        order = exchange_orders_by_id.get(order_id, item)
        output["database_match"] = None if row is None else {
            "client_order_id": row["client_order_id"], "ticker": row["ticker"]}
        if row:
            output["classification"] = "matched_bot_database_order"
        elif (order.get("client_order_id") or "").startswith("b15:"):
            output["classification"] = "bot_style_client_id_not_in_this_database"
        else:
            output["classification"] = "not_matched_to_bot_database_manual_or_other"
        return output

    last_balance_order = max(orders, key=lambda row: str(row.get("created_at") or ""), default=None)
    pacific = ZoneInfo("America/Los_Angeles")
    local_start = START.astimezone(pacific).strftime("%Y-%m-%d %H:%M:%S %Z")
    local_end = end.astimezone(pacific).strftime("%Y-%m-%d %H:%M:%S %Z")
    return {
        "window_utc": "[%s, %s)" % (START.isoformat(), end.isoformat()),
        "window_pacific": "[%s, %s)" % (local_start, local_end),
        "scope": "Kalshi orders/fills use configured subaccount, or API default when unset; "
                 "database matches by exchange_order_id only. A b15: client ID is bot-style, not proof of origin; "
                 "unmatched orders may be manual or from another process/database.",
        "current_balance": {
            "available_dollars": balance["dollars"],
            "exchange_index": exchange_index,
            "updated_ts": balance.get("updated_ts"),
            "last_bot_balance_before_reference": None if last_balance_order is None else {
                "created_at": last_balance_order["created_at"],
                "client_order_id": last_balance_order["client_order_id"],
                "balance_before": last_balance_order.get("balance_before"),
            },
            "note": "Available cash is a current snapshot, not a full ledger reconciliation. "
                    "Manual trades, settlements, deposits, withdrawals, and open positions affect comparison.",
        },
        "foreign_order": annotate(target, ORDER_FIELDS),
        "bot_order": annotate(own, ORDER_FIELDS),
        "exchange_orders_in_window": [annotate(item, ORDER_FIELDS) for item in exchange_orders],
        "exchange_fills_in_window": [annotate(item, FILL_FIELDS) for item in exchange_fills],
        "database_orders_in_window_or_target": [row for row in orders if row["ticker"] == TICKER
                                                or START <= timestamp(row) < end],
        "database_fills_on_target": saved_fills,
        "trader_state": states,
        "market": select(market, ("ticker", "status", "result", "expiration_value", "close_time")),
        "limitations": "List endpoints may omit archived records or use exchange-specific timestamp filters; "
                       "the API source fields and client IDs do not definitively identify a human. "
                       "Database rows reflect only this database; verify account/subaccount and other bot instances. "
                       "If the scan exceeds API pagination limits it fails rather than reporting a truncated list.",
    }


def main():
    try:
        settings = risk.Settings.from_env()
        client = kc.KalshiClient.from_env(env=settings.env, exchange_index=settings.exchange_index,
                                          subaccount=settings.subaccount, max_skew_s=settings.max_clock_skew_s)
        conn = store.connect(connect_timeout=10, statement_timeout_ms=20000)
        try:
            data = database(conn)
        finally:
            conn.close()
        result = report(client, *data, exchange_index=settings.exchange_index)
        result["configured_exchange"] = {"env": settings.env, "exchange_index": settings.exchange_index,
                                         "subaccount": settings.subaccount}
        print(json.dumps(result, indent=2, default=str))
        return 0
    except Exception as exc:
        print("Diagnostic failed (%s); verify credentials, database access, response timestamps and pagination."
              % type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
