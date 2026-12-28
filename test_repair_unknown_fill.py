from decimal import Decimal

import pytest

import repair_unknown_fill as repair
import trader
from pgtest import conn, db_url  # noqa: F401


@pytest.fixture
def incident(conn):
    with conn.cursor() as cur:
        for statement in trader.SCHEMA:
            cur.execute(statement)
        cur.execute("INSERT INTO trader_state(name, value, updated_at) VALUES (%s, %s, %s)",
                    ("halt", "unknown_fill: %s foreign order %s" % (repair.TICKER, repair.FOREIGN_ID), "now"))
        cur.execute("INSERT INTO trader_orders(client_order_id, ticker, exchange_order_id, direction, outcome, "
                    "book_side, price_cents, yes_price_cents, contracts, mode, status, filled, created_at, "
                    "updated_at, error, reconciled_at) VALUES (%s, %s, %s, 'DOWN', 'no', 'ask', 62, 38, 5, "
                    "'live', 'filled', 5, 'before', 'before', 'unknown_fill', 'original')",
                    (repair.CLIENT_ID, repair.TICKER, repair.ORDER_ID))
        cur.execute("INSERT INTO trader_fills(fill_id, client_order_id, exchange_order_id, ticker, outcome, "
                    "contracts, price, fee, recorded_at) VALUES ('f1', %s, %s, %s, 'no', 5, 0.62, 0.0825, 'now')",
                    (repair.CLIENT_ID, repair.ORDER_ID, repair.TICKER))
    conn.commit()
    return conn


def fetch(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT result, cost, fees, payout, pnl, error, reconciled_at FROM trader_orders")
        return cur.fetchone()


def test_preview_rolls_back_and_apply_repairs_only_the_incident(incident):
    assert repair.repair(incident)["pnl"] == Decimal("1.8175")
    assert fetch(incident) == (None, None, None, None, None, "unknown_fill", "original")
    repair.repair(incident, apply=True)
    assert fetch(incident) == ("no", Decimal("3.10"), Decimal("0.0825"), Decimal("5"),
                               Decimal("1.8175"), None, "original")
    with incident.cursor() as cur:
        cur.execute("SELECT value FROM trader_state WHERE name = 'halt'")
        assert cur.fetchone()[0].startswith("unknown_fill:")
    with pytest.raises(ValueError, match="unrepaired"):
        repair.repair(incident, apply=True)


def test_missing_reconciliation_timestamp_is_set(incident):
    with incident.cursor() as cur:
        cur.execute("UPDATE trader_orders SET reconciled_at = NULL")
    incident.commit()
    repair.repair(incident, apply=True)
    assert fetch(incident)[-1].endswith("Z")


@pytest.mark.parametrize("query,reason", [
    ("UPDATE trader_state SET value = 'another halt'", "halt"),
    ("UPDATE trader_orders SET filled = 4", "order"),
    ("UPDATE trader_fills SET fee = 0.08", "fill totals"),
    ("DELETE FROM trader_fills", "fills"),
])
def test_mismatched_evidence_refuses_without_mutating_order(incident, query, reason):
    with incident.cursor() as cur:
        cur.execute(query)
    incident.commit()
    with pytest.raises(ValueError, match=reason):
        repair.repair(incident, apply=True)
    assert fetch(incident) == (None, None, None, None, None, "unknown_fill", "original")
