"""Preview or apply the one-off repair of the 2026-12-29 KXBTC15M-26DEC282115-15 unknown-fill trade record.

Reconcile closed this live order with error='unknown_fill' and no result, cost, fees, payout or pnl because another
order's fill appeared in its window. This script reads the order, its fills (by order id) and the market from Kalshi,
checks them against the stored row, and fills in the accounting for that one row. Preview (the default) rolls back;
only --confirm REPAIR-2115-15 commits. It never touches the halt, any other row, trader_fills or the foreign order.
"""
import argparse
import sys
from datetime import datetime, timezone
from decimal import Decimal

import psycopg2.extras

import kalshi_client as kc
import risk
import store
import trader

CLIENT_ID = "b15:KXBTC15M-26DEC282115-15:no"
ORDER_ID = "01a2bf87-8b48-7d0d-980a-b64ab7c787e3"
TICKER = "KXBTC15M-26DEC282115-15"
OUTCOME = "no"
PRICE_CENTS = 74
CONTRACTS = Decimal(50)
BALANCE_BEFORE = Decimal("67.4581")
CONFIRMATION = "REPAIR-2115-15"
REPAIRED_ERROR = "unknown_fill (repaired %s)" % CONFIRMATION


def _dec(value, what):
    """Decimal from a required Kalshi field; a missing or non-finite value is refused, never read as 0."""
    try:
        number = None if value in (None, "") or isinstance(value, bool) else kc.dec(value)
    except ValueError:
        number = None
    if number is None or not number.is_finite():
        raise ValueError("%s is missing or unreadable: %r" % (what, value))
    return number


def exchange_evidence(client):
    """Read the order, its fills and the market from Kalshi and return the accounting they imply.
    Raises ValueError on anything that is not exactly this incident's finished, finalized order."""
    order = client.get_order(ORDER_ID)
    if not isinstance(order, dict):
        raise ValueError("Kalshi returned no order data for %s" % ORDER_ID)
    for key, expected in (("order_id", ORDER_ID), ("client_order_id", CLIENT_ID), ("ticker", TICKER)):
        if order.get(key) != expected:
            raise ValueError("Kalshi order %s is %r, expected %r" % (key, order.get(key), expected))
    problem = kc.order_problem(order, TICKER, OUTCOME, PRICE_CENTS, int(CONTRACTS))
    if problem:
        raise ValueError("Kalshi order differs from the expected order: %s" % problem)
    if _dec(order.get("fill_count_fp"), "order fill_count_fp") != CONTRACTS:
        raise ValueError("Kalshi order shows %s filled, expected %s" % (order.get("fill_count_fp"), CONTRACTS))
    if _dec(order.get("remaining_count_fp") or "0", "order remaining_count_fp") != 0:
        raise ValueError("Kalshi order still has %s resting" % order.get("remaining_count_fp"))

    fills = client.list_fills(order_id=ORDER_ID)
    if not fills:
        raise ValueError("Kalshi lists no fills for order %s" % ORDER_ID)
    limit = Decimal(PRICE_CENTS) / 100
    count = cost = fees = Decimal(0)
    ids = set()
    for fill in fills:
        fid = fill.get("fill_id")
        if not fid or fid in ids:
            raise ValueError("fill id %r is missing or repeated" % (fid,))
        ids.add(fid)
        if fill.get("order_id") != ORDER_ID or fill.get("ticker") != TICKER:
            raise ValueError("fill %s is for order %r on %r, expected %s on %s"
                             % (fid, fill.get("order_id"), fill.get("ticker"), ORDER_ID, TICKER))
        # Like trader._reconcile, a fill is ours by order id (the order's NO/ask leg was verified above) and is costed
        # at no_price_dollars. Kalshi labels the fills of these book_side='ask' orders side='no', action='sell', so
        # action says nothing about the leg; only a fill that names the other leg is refused.
        legs = {"outcome_side": fill.get("outcome_side"), "side": fill.get("side"), "book_side": fill.get("book_side")}
        if legs["outcome_side"] not in (None, "", OUTCOME) or legs["side"] not in (None, "", OUTCOME) or \
                legs["book_side"] not in (None, "", "ask"):
            raise ValueError("fill %s is not on the order's NO leg (%s)" % (fid, legs))
        n = _dec(fill.get("count_fp"), "fill %s count_fp" % fid)
        price = _dec(fill.get("no_price_dollars"), "fill %s no_price_dollars" % fid)
        fee = _dec(fill.get("fee_cost"), "fill %s fee_cost" % fid)
        if fill.get("yes_price_dollars") not in (None, "") and \
                price + _dec(fill["yes_price_dollars"], "fill %s yes_price_dollars" % fid) != 1:
            raise ValueError("fill %s prices do not add up: NO %s, YES %s" % (fid, price, fill["yes_price_dollars"]))
        if n <= 0 or not 0 < price <= limit or fee < 0:
            raise ValueError("fill %s has count %s, NO price %s, fee %s" % (fid, n, price, fee))
        count += n
        cost += n * price
        fees += fee
    if count != CONTRACTS:
        raise ValueError("Kalshi fills for %s sum to %s contracts, expected %s" % (ORDER_ID, count, CONTRACTS))

    market = client.get_market(TICKER)
    result = market.get("result") or ""
    if market.get("ticker", TICKER) != TICKER or market.get("status") != "finalized" or result not in ("yes", "no"):
        raise ValueError("market %s is %r with result %r; it must be finalized with a yes/no result"
                         % (TICKER, market.get("status"), result))
    payout = CONTRACTS if result == OUTCOME else Decimal(0)
    return {"result": result, "cost": cost, "fees": fees, "payout": payout, "pnl": payout - cost - fees,
            "fills": {f["fill_id"]: f for f in fills}}


EXPECTED_ROW = {
    "ticker": TICKER, "exchange_order_id": ORDER_ID, "mode": "live", "status": "filled", "direction": "DOWN",
    "outcome": OUTCOME, "price_cents": PRICE_CENTS, "contracts": int(CONTRACTS), "filled": CONTRACTS,
    "balance_before": BALANCE_BEFORE, "error": "unknown_fill",
    "result": None, "cost": None, "fees": None, "payout": None, "pnl": None,
}


def repair(conn, client, *, apply=False):
    """Validate Kalshi's data and the stored row, then roll back (preview) or update that one row atomically."""
    evidence = exchange_evidence(client)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM trader_orders WHERE client_order_id = %s FOR UPDATE", (CLIENT_ID,))
            order = cur.fetchone()
            if not order:
                raise ValueError("no trader_orders row for %s" % CLIENT_ID)
            wrong = ["%s=%r (expected %r)" % (k, order.get(k), v) for k, v in EXPECTED_ROW.items() if order.get(k) != v]
            if order.get("reconciled_at") is None:
                wrong.append("reconciled_at is NULL (expected the closed row)")
            if wrong:
                raise ValueError("the order does not match the expected unrepaired incident: " + "; ".join(wrong))

            cur.execute("SELECT * FROM trader_fills WHERE client_order_id = %s", (CLIENT_ID,))
            for stored in cur.fetchall():
                live = evidence["fills"].get(stored["fill_id"])
                if live is None or stored["exchange_order_id"] != ORDER_ID or stored["ticker"] != TICKER or \
                        stored["contracts"] != kc.dec(live["count_fp"]) or \
                        stored["price"] != kc.dec(live["no_price_dollars"]) or stored["fee"] != kc.dec(live["fee_cost"]):
                    raise ValueError("stored fill %s does not match Kalshi's fills for the order" % stored["fill_id"])

            cur.execute("SELECT to_regclass('markets') IS NOT NULL AS present")
            if cur.fetchone()["present"]:
                cur.execute("SELECT result FROM markets WHERE ticker = %s", (TICKER,))
                stored = cur.fetchone()
                if stored and stored["result"] is not None and stored["result"] != evidence["result"]:
                    raise ValueError("markets.result is %r but Kalshi says %r" % (stored["result"], evidence["result"]))

            if apply:
                now = datetime.now(timezone.utc).strftime(trader._TS)
                cur.execute("UPDATE trader_orders SET result = %s, cost = %s, fees = %s, payout = %s, pnl = %s, "
                            "error = %s, updated_at = %s WHERE client_order_id = %s AND error = 'unknown_fill' "
                            "AND result IS NULL AND pnl IS NULL",
                            (evidence["result"], evidence["cost"], evidence["fees"], evidence["payout"],
                             evidence["pnl"], REPAIRED_ERROR, now, CLIENT_ID))
                if cur.rowcount != 1:
                    raise ValueError("expected exactly one updated order, got %d" % cur.rowcount)
        if apply:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    return {k: evidence[k] for k in ("result", "cost", "fees", "payout", "pnl")} | {"fills": len(evidence["fills"])}


def main(argv=None, *, client=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", help="apply only with the exact confirmation phrase %s" % CONFIRMATION)
    args = parser.parse_args(argv)
    if args.confirm is not None and args.confirm != CONFIRMATION:
        parser.error("incorrect confirmation phrase")
    apply = args.confirm == CONFIRMATION
    try:
        if client is None:
            client = trader._default_client(risk.Settings.from_env())
        conn = store.connect(connect_timeout=10, statement_timeout_ms=20000)
        try:
            result = repair(conn, client, apply=apply)
        finally:
            conn.close()
    except ValueError as exc:
        print("Repair refused: %s" % exc, file=sys.stderr)
        return 1
    except kc.KalshiError as exc:
        print("Repair failed reading Kalshi (%s: %s); no changes committed." % (type(exc).__name__, exc),
              file=sys.stderr)
        return 1
    except Exception as exc:
        print("Repair failed (%s); no changes committed." % type(exc).__name__, file=sys.stderr)
        return 1
    print("%s %s: %s. The halt and every other row were not touched."
          % ("Applied to" if apply else "Preview only (rolled back) for", CLIENT_ID, result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
