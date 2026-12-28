from datetime import datetime, timezone

import pytest
from psycopg2.errors import ReadOnlySqlTransaction

import diagnose_unknown_fill as diag
import trader
from pgtest import conn, db_url  # noqa: F401


class Client:
    def __init__(self):
        self.calls = []

    def list_orders(self, **kwargs):
        self.calls.append(("orders", kwargs))
        return [
            {"order_id": "mine", "client_order_id": "b15:t:no", "created_time": "2026-12-27T10:00:00Z",
             "api_key_id": "must-not-appear"},
            {"order_id": "late", "created_time": "2026-12-27T12:30:00Z"},
        ]

    def list_fills(self, **kwargs):
        self.calls.append(("fills", kwargs))
        return [
            {"fill_id": "known", "order_id": "mine", "created_time": "2026-12-27T10:00:01Z"},
            {"fill_id": "other", "order_id": "foreign", "created_time": "2026-12-27T12:29:59Z"},
        ]

    def get_order(self, order_id):
        self.calls.append(("order", order_id))
        return {"order_id": order_id}

    def get_market(self, ticker):
        self.calls.append(("market", ticker))
        return {"ticker": ticker, "result": "no", "status": "finalized"}


def test_report_compares_orders_and_fills_read_only_without_leaking_key_id():
    client = Client()
    rows = [{"client_order_id": "b15:t:no", "exchange_order_id": "mine", "ticker": "t",
             "created_at": "2026-12-27T10:00:00Z"}]
    output = diag.report(client, rows, [], [])
    assert [row["order_id"] for row in output["exchange_orders_in_window"]] == ["mine"]
    assert output["exchange_fills_in_window"][0]["database_match"]["client_order_id"] == "b15:t:no"
    assert output["exchange_fills_in_window"][1]["database_match"] is None
    assert "api_key_id" not in str(output)
    assert [kind for kind, _ in client.calls] == ["orders", "fills", "order", "order", "market"]
    assert client.calls[0][1]["min_ts"] == int(diag.START.timestamp())


def test_window_fails_on_unreadable_timestamps_instead_of_omitting_them():
    with pytest.raises(ValueError, match="unreadable event timestamp"):
        diag.window([{"order_id": "unknown"}])


@pytest.mark.parametrize("value", [1798365600, 1798365600000])
def test_numeric_timestamps_are_utc(value):
    assert diag.timestamp({"ts": value}) == datetime.fromtimestamp(1798365600, timezone.utc)


def test_database_report_enforces_postgres_read_only(conn):
    with conn.cursor() as cur:
        for statement in trader.SCHEMA:
            cur.execute(statement)
        cur.execute("INSERT INTO trader_state(name, value, updated_at) VALUES ('halt', 'unknown_fill', '2026-12-27')")
    conn.commit()
    _, states, _ = diag.database(conn)
    assert states[0]["value"] == "unknown_fill"
    with pytest.raises(ReadOnlySqlTransaction):
        with conn.cursor() as cur:
            cur.execute("UPDATE trader_state SET value = '' WHERE name = 'halt'")
