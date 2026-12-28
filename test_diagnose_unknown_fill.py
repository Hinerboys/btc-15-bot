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
            {"order_id": "late", "created_time": "2027-01-01T00:00:00Z"},
            {"order_id": "botlike", "client_order_id": "b15:other:no",
             "created_time": "2026-12-27T10:00:02Z"},
            {"order_id": "manual", "client_order_id": "manual-order",
             "created_time": "2026-12-27T10:00:03Z"},
        ]

    def list_fills(self, **kwargs):
        self.calls.append(("fills", kwargs))
        return [
            {"fill_id": "known", "order_id": "mine", "created_time": "2026-12-27T10:00:01Z"},
            {"fill_id": "other", "order_id": "foreign", "created_time": "2026-12-27T12:29:59Z"},
        ]

    def get_balance(self, exchange_index, *, force):
        self.calls.append(("balance", exchange_index, force))
        return {"dollars": 17.27, "updated_ts": "2026-12-27T12:30:00Z"}

    def get_order(self, order_id):
        self.calls.append(("order", order_id))
        return {"order_id": order_id}

    def get_market(self, ticker):
        self.calls.append(("market", ticker))
        return {"ticker": ticker, "result": "no", "status": "finalized"}


def test_report_compares_orders_and_fills_read_only_without_leaking_key_id():
    client = Client()
    rows = [{"client_order_id": "b15:t:no", "exchange_order_id": "mine", "ticker": "t",
             "created_at": "2026-12-27T10:00:00Z", "balance_before": 20}]
    output = diag.report(client, rows, [], [])
    assert [row["order_id"] for row in output["exchange_orders_in_window"]] == ["mine", "botlike", "manual"]
    assert output["exchange_orders_in_window"][0]["classification"] == "matched_bot_database_order"
    assert output["exchange_orders_in_window"][1]["classification"] == "bot_style_client_id_not_in_this_database"
    assert output["exchange_orders_in_window"][2]["classification"] == \
        "not_matched_to_bot_database_manual_or_other"
    assert output["exchange_fills_in_window"][0]["database_match"]["client_order_id"] == "b15:t:no"
    assert output["exchange_fills_in_window"][1]["database_match"] is None
    assert output["exchange_fills_in_window"][1]["classification"] == \
        "not_matched_to_bot_database_manual_or_other"
    assert output["current_balance"]["available_dollars"] == 17.27
    assert output["current_balance"]["last_bot_balance_before_reference"]["balance_before"] == 20
    assert "api_key_id" not in str(output)
    assert [call[0] for call in client.calls] == ["orders", "fills", "balance", "order", "order", "market"]
    assert client.calls[0][1]["min_ts"] == int(diag.START.timestamp())


def test_window_fails_on_unreadable_timestamps_instead_of_omitting_them():
    with pytest.raises(ValueError, match="unreadable event timestamp"):
        diag.window([{"order_id": "unknown"}])


def test_window_is_end_exclusive():
    end = datetime.fromisoformat("2026-12-27T12:30:00+00:00")
    assert diag.window([{"created_time": "2026-12-27T12:29:59Z"},
                        {"created_time": "2026-12-27T12:30:00Z"}], end=end) == \
        [{"created_time": "2026-12-27T12:29:59Z"}]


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
