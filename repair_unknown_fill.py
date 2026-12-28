"""Prepare or apply the specifically verified 2026-12-27 unknown-fill accounting repair."""
import argparse
import sys
from datetime import datetime, timezone
from decimal import Decimal

import psycopg2.extras

import store

CLIENT_ID = "b15:KXBTC15M-26DEC270715-15:no"
ORDER_ID = "01a2b761-0ea8-77ab-a97f-7c7bca18045e"
FOREIGN_ID = "01a2b761-0ac0-7d2f-a638-cf9fc60292cb"
TICKER = "KXBTC15M-26DEC270715-15"
CONFIRMATION = "REPAIR-0715-15"


def repair(conn, *, apply=False):
    """Lock and validate the incident's existing rows, then roll back or make one atomic update."""
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT value FROM trader_state WHERE name = 'halt' FOR UPDATE")
            state = cur.fetchone()
            halt = state["value"] if state else None
            if not isinstance(halt, str) or not halt.startswith("unknown_fill:") or \
                    TICKER not in halt or FOREIGN_ID not in halt:
                raise ValueError("the current halt is not the expected incident")

            cur.execute("SELECT * FROM trader_orders WHERE client_order_id = %s FOR UPDATE", (CLIENT_ID,))
            order = cur.fetchone()
            if not order or any(order[key] != value for key, value in {
                "ticker": TICKER, "exchange_order_id": ORDER_ID, "mode": "live", "status": "filled",
                "direction": "DOWN", "outcome": "no", "price_cents": 62, "contracts": 5,
                "filled": Decimal("5"), "error": "unknown_fill",
                "result": None, "cost": None, "fees": None, "payout": None, "pnl": None,
            }.items()):
                raise ValueError("the order does not match the expected unrepaired incident")

            cur.execute("SELECT * FROM trader_fills WHERE client_order_id = %s FOR UPDATE", (CLIENT_ID,))
            fills = cur.fetchall()
            if not fills or any(fill["ticker"] != TICKER or fill["exchange_order_id"] != ORDER_ID or
                                fill["outcome"] != "no" or fill["price"] is None or
                                fill["contracts"] is None or fill["fee"] is None for fill in fills):
                raise ValueError("the recorded fills do not match the expected order")
            count = sum((fill["contracts"] for fill in fills), Decimal(0))
            cost = sum((fill["contracts"] * fill["price"] for fill in fills), Decimal(0))
            fees = sum((fill["fee"] for fill in fills), Decimal(0))
            if count != Decimal("5") or cost != Decimal("3.10") or fees != Decimal("0.0825") or \
                    any(fill["contracts"] <= 0 or fill["price"] != Decimal("0.62") or fill["fee"] < 0
                        for fill in fills):
                raise ValueError("the recorded fill totals differ from the independently verified exchange data")

            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            if apply:
                cur.execute("UPDATE trader_orders SET result = %s, cost = %s, fees = %s, payout = %s, pnl = %s, "
                            "error = NULL, reconciled_at = COALESCE(reconciled_at, %s), updated_at = %s "
                            "WHERE client_order_id = %s",
                            ("no", cost, fees, Decimal("5"), Decimal("1.8175"), now, now, CLIENT_ID))
                if cur.rowcount != 1:
                    raise ValueError("expected exactly one updated order")
        if apply:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    return {"result": "no", "cost": cost, "fees": fees, "payout": Decimal("5"), "pnl": Decimal("1.8175")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", help="apply only with the explicit incident confirmation phrase")
    args = parser.parse_args(argv)
    if args.confirm is not None and args.confirm != CONFIRMATION:
        parser.error("incorrect confirmation phrase")
    try:
        conn = store.connect(connect_timeout=10, statement_timeout_ms=20000)
        try:
            result = repair(conn, apply=args.confirm == CONFIRMATION)
        finally:
            conn.close()
    except ValueError as exc:
        print("Repair refused: %s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:
        print("Repair failed (%s); no changes committed." % type(exc).__name__, file=sys.stderr)
        return 1
    print("%s: %s. The halt was not cleared." % ("Applied" if args.confirm else "Preview only", result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
