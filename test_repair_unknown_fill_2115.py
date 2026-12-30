import logging
from decimal import Decimal

import pytest

import repair_unknown_fill_2115 as repair
import risk
import store
import trader
from fake_exchange import D, T0, make_exchange
from pgtest import conn, db_url  # noqa: F401

FOREIGN_ID = "01a2bf87-0000-7000-8000-000000000000"
UNREPAIRED = (None, None, None, None, None, "unknown_fill")


@pytest.fixture
def exchange():
    """The incident on the fake exchange: 30 NO taken at 74c, the other 20 filled later, plus a foreign fill on the
    same market in the window; the market then finalizes NO."""
    ex, client = make_exchange(now=T0 + 100)
    ex.add_market(repair.TICKER, T0, T0 + 900, yes=[("0.2600", "30.00")], no=[])
    ex.balances[2] = repair.BALANCE_BEFORE
    sent = client.create_order(repair.TICKER, "no", 74, 50, repair.CLIENT_ID, post_only=False)
    order = ex.orders.pop(sent["order_id"])
    order["order_id"] = repair.ORDER_ID
    ex.orders[repair.ORDER_ID] = order
    for fill in ex.fills:
        fill["order_id"] = repair.ORDER_ID
    ex.fill(repair.ORDER_ID, 20, fee="0.27")
    ex.fills.append(dict(ex.fills[0], fill_id="foreign", order_id=FOREIGN_ID, count_fp="7.00", fee_cost="0.10"))
    ex.settle(repair.TICKER, "no")
    return ex, client


@pytest.fixture
def incident(conn, exchange):
    ex, _ = exchange
    first = ex.fills[0]
    with conn.cursor() as cur:
        for statement in trader.SCHEMA:
            cur.execute(statement)
        cur.execute("CREATE TABLE markets (ticker TEXT PRIMARY KEY, result TEXT)")
        cur.execute("INSERT INTO markets VALUES (%s, 'no')", (repair.TICKER,))
        cur.execute("INSERT INTO trader_orders(client_order_id, ticker, exchange_order_id, direction, outcome, "
                    "book_side, price_cents, yes_price_cents, contracts, mode, status, filled, created_at, "
                    "updated_at, balance_before, error, reconciled_at) VALUES (%s, %s, %s, 'DOWN', 'no', 'ask', 74, "
                    "26, 50, 'live', 'filled', 50, 'before', 'before', 67.4581, 'unknown_fill', "
                    "'2026-12-29T02:08:22.000000Z')", (repair.CLIENT_ID, repair.TICKER, repair.ORDER_ID))
        cur.execute("INSERT INTO trader_orders(client_order_id, ticker, direction, outcome, book_side, price_cents, "
                    "yes_price_cents, contracts, mode, status, filled, created_at, updated_at, reconciled_at, result, "
                    "cost, fees, payout, pnl) VALUES ('other', 'KXBTC15M-OTHER', 'UP', 'yes', 'bid', 40, 40, 1, "
                    "'live', 'filled', 1, 'a', 'a', 'a', 'yes', 0.40, 0.02, 1, 0.58)")
        cur.execute("INSERT INTO trader_fills(fill_id, client_order_id, exchange_order_id, ticker, outcome, "
                    "contracts, price, fee, recorded_at) VALUES (%s, %s, %s, %s, 'no', %s, %s, %s, 'now')",
                    (first["fill_id"], repair.CLIENT_ID, repair.ORDER_ID, repair.TICKER, D(first["count_fp"]),
                     D(first["no_price_dollars"]), D(first["fee_cost"])))
        cur.execute("INSERT INTO trader_state(name, value, updated_at) VALUES ('halt', 'unrelated', 'now')")
    conn.commit()
    return conn


def fetch(conn, cid=repair.CLIENT_ID):
    with conn.cursor() as cur:
        cur.execute("SELECT result, cost, fees, payout, pnl, error FROM trader_orders WHERE client_order_id = %s",
                    (cid,))
        return cur.fetchone()


def snapshot(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM trader_orders WHERE client_order_id <> %s ORDER BY 1", (repair.CLIENT_ID,))
        orders = cur.fetchall()
        cur.execute("SELECT * FROM trader_fills ORDER BY 1")
        fills = cur.fetchall()
        cur.execute("SELECT * FROM trader_state ORDER BY 1")
        return orders, fills, cur.fetchall()


def test_preview_rolls_back_and_apply_repairs_only_the_incident(incident, exchange, caplog):
    _, client = exchange
    before = snapshot(incident)
    expected = {"result": "no", "cost": D("37.00"), "fees": D("0.68"), "payout": D(50), "pnl": D("12.32"), "fills": 2}
    assert repair.repair(incident, client) == expected        # 30 at 0.74 (fee 0.41) + 20 at 0.74 (fee 0.27)
    assert fetch(incident) == UNREPAIRED
    assert repair.repair(incident, client, apply=True) == expected
    assert fetch(incident) == ("no", D("37.00"), D("0.68"), D(50), D("12.32"), repair.REPAIRED_ERROR)
    assert snapshot(incident) == before
    with pytest.raises(ValueError, match="unrepaired"):
        repair.repair(incident, client, apply=True)

    t = trader.Trader(risk.Settings.from_env({"LIVE": "1"}), connect=store.connect)
    with caplog.at_level(logging.INFO, logger="btc15.trader"):
        t.log_totals()
    assert "live trades 2 | filled contracts 51 | wins 2 | losses 0" in caplog.text
    assert "pnl +$12.90 | fees $0.70" in caplog.text and "incomplete" not in caplog.text


def test_main_requires_the_exact_phrase_to_apply(incident, exchange, capsys):
    _, client = exchange
    with pytest.raises(SystemExit):
        repair.main(["--confirm", "REPAIR-0715-15"], client=client)
    assert repair.main([], client=client) == 0 and fetch(incident) == UNREPAIRED
    assert "Preview only" in capsys.readouterr().out
    assert repair.main(["--confirm", repair.CONFIRMATION], client=client) == 0
    assert fetch(incident)[0] == "no"


def _short_fill(ex):
    ex.fills[1]["count_fp"] = "19.00"


def _wrong_ticker(ex):
    ex.fills[1]["ticker"] = "KXBTC15M-26DEC282130-30"


def _unsettled(ex):
    ex.markets[repair.TICKER]["status"] = "determined"


def _no_fee(ex):
    del ex.fills[1]["fee_cost"]


def _other_client_id(ex):
    ex.orders[repair.ORDER_ID]["client_order_id"] = "someone-else"


def _yes_leg(ex):
    ex.fills[1]["outcome_side"] = "yes"


def _prices_disagree(ex):
    ex.fills[1]["yes_price_dollars"] = "0.3000"


@pytest.mark.parametrize("tamper,reason", [
    (_short_fill, "sum to 49"),
    (_wrong_ticker, "fill .* expected"),
    (_unsettled, "finalized"),
    (_no_fee, "fee_cost is missing"),
    (_other_client_id, "client_order_id"),
    (_yes_leg, "NO leg"),
    (_prices_disagree, "do not add up"),
])
def test_mismatched_exchange_data_refuses(incident, exchange, tamper, reason):
    ex, client = exchange
    tamper(ex)
    with pytest.raises(ValueError, match=reason):
        repair.repair(incident, client, apply=True)
    assert fetch(incident) == UNREPAIRED


@pytest.mark.parametrize("query,reason", [
    ("UPDATE trader_orders SET filled = 49 WHERE client_order_id = 'b15:KXBTC15M-26DEC282115-15:no'", "filled"),
    ("UPDATE trader_orders SET exchange_order_id = 'x' WHERE client_order_id = 'b15:KXBTC15M-26DEC282115-15:no'",
     "exchange_order_id"),
    ("UPDATE trader_orders SET error = NULL WHERE client_order_id = 'b15:KXBTC15M-26DEC282115-15:no'", "error"),
    ("UPDATE trader_orders SET reconciled_at = NULL WHERE client_order_id = 'b15:KXBTC15M-26DEC282115-15:no'",
     "reconciled_at"),
    ("UPDATE trader_fills SET fee = 0.40", "stored fill"),
    ("UPDATE markets SET result = 'yes'", "markets.result"),
    ("DELETE FROM trader_orders WHERE client_order_id = 'b15:KXBTC15M-26DEC282115-15:no'", "no trader_orders row"),
])
def test_mismatched_database_refuses_without_writing(incident, exchange, query, reason):
    _, client = exchange
    with incident.cursor() as cur:
        cur.execute(query)
    incident.commit()
    before = fetch(incident)
    with pytest.raises(ValueError, match=reason):
        repair.repair(incident, client, apply=True)
    assert fetch(incident) == before


def test_a_losing_settlement_is_computed_not_assumed(incident, exchange):
    ex, client = exchange
    ex.markets[repair.TICKER]["result"] = "yes"
    with incident.cursor() as cur:
        cur.execute("UPDATE markets SET result = NULL")
    incident.commit()
    out = repair.repair(incident, client)
    assert (out["payout"], out["pnl"]) == (Decimal(0), D("-37.68"))


REAL_FILL = {"fill_id": "07284199-5ef9-8705-c7f9-9898bef47b0f", "order_id": repair.ORDER_ID, "ticker": repair.TICKER,
             "side": "no", "action": "sell", "count_fp": "50.00", "no_price_dollars": "0.7300",
             "yes_price_dollars": "0.2700", "fee_cost": "0.689900", "is_taker": True,
             "created_time": "2026-12-29T02:01:01.212495Z"}


@pytest.mark.parametrize("side,action,accepted", [("no", "sell", True), ("no", "buy", True), ("yes", "sell", False)])
def test_production_fill_shape_of_a_down_entry(incident, exchange, side, action, accepted):
    ex, client = exchange
    ex.fills = [dict(REAL_FILL, side=side, action=action)]
    with incident.cursor() as cur:
        cur.execute("DELETE FROM trader_fills")
    incident.commit()
    if not accepted:
        with pytest.raises(ValueError, match="NO leg"):
            repair.repair(incident, client, apply=True)
        assert fetch(incident) == UNREPAIRED
        return
    expected = ("no", D("36.50"), D("0.689900"), D(50), D("12.810100"), repair.REPAIRED_ERROR)
    repair.repair(incident, client, apply=True)
    assert fetch(incident) == expected
