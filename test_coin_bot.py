import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import coin_bot
import feeds
import risk
from fake_exchange import T0, TICKER, make_exchange
from trader import Trader


SOL = "KXSOL15M-TEST"
XRP = "KXXRP15M-TEST"
ETH = "KXETH15M-TEST"


def test_coin_defaults_are_isolated_from_btc():
    rules, (eth, sol, xrp) = coin_bot.settings({"BTC_SAFETY_LIVE": "1", "BTC_ENTRY_CONTRACTS": "50",
                                                "COIN_XRP_CONTRACTS": "10%"})
    assert not rules.live
    assert (rules.subaccount, rules.exchange_index) == (1, 2)
    assert eth.size == sol.size == 1
    assert str(xrp.size) == "10%"
    assert eth.enabled and eth.early and eth.early_gap == Decimal("1.1428") and not eth.late.leader.enabled
    assert all(c.enabled and c.late.leader.enabled and not c.late.leader_require_calm for c in (sol, xrp))
    assert not any(c.early for c in (sol, xrp))
    assert not any(c.late.leader70.enabled or c.late.sniper.enabled for c in (eth, sol, xrp))


@pytest.fixture
def wallet(tmp_path):
    ex, client = make_exchange(env="demo", subaccount=1)
    ex.wallet(1)[2] = Decimal("20.00")
    ex.add_market(SOL, T0, T0 + 900, no=[("0.48", "100")])
    ex.add_market(XRP, T0, T0 + 900, no=[("0.48", "100")])
    ex.add_market(ETH, T0 + 100, T0 + 1000, no=[("0.48", "100")])
    db_file = tmp_path / "wallet.db"
    connect = lambda: sqlite3.connect(db_file)
    sol_risk, _ = coin_bot.settings({"COIN_LIVE": "1", "COIN_KALSHI_ENV": "demo"})
    t = Trader(sol_risk, connect=connect, client_factory=lambda _: client, clock=ex.clock, sleep=ex.sleep,
               coin_sizes={"KXSOL15M": 1, "KXXRP15M": risk.BalancePercent.parse("10%", "size"),
                           "KXETH15M": 1})
    btc = Trader(connect=connect, settings=risk.Settings(), clock=ex.clock, sleep=ex.sleep)
    return ex, t, btc


def enter(t, ticker):
    return t.enter(ticker, "UP", 49, 1, 0, 47, 49, T0 + 900)


def test_overlapping_coins_reconcile_shared_cash_without_touching_btc(wallet, caplog):
    ex, t, btc = wallet
    assert enter(btc, TICKER).client_order_id == f"b15:{TICKER}:yes"
    a = enter(t, SOL)
    assert a.status == "placed" and a.client_order_id == f"c15:{SOL}:yes"
    other_sol = SOL + "-OTHER"
    assert enter(t, other_sol).reason == "coin_slot_unreconciled"
    assert enter(t, TICKER).reason == "wrong_series"
    b = enter(t, XRP)
    assert b.status == "placed"
    assert [o.body["subaccount"] for o in ex.creates()] == [1, 1]
    assert [o.body["exchange_index"] for o in ex.creates()] == [2, 2]
    assert [Decimal(o.body["count"]) for o in ex.creates()] == [1, 3]
    ex.fill(a.order_id, taker=True, fee="0.02")
    ex.fill(b.order_id, taker=True, fee="0.06")
    ex.sleep(T0 + 901 - ex.now)
    ex.settle(SOL, "yes")
    assert t.manage()["reconciled"] == 0
    ex.settle(XRP, "no")
    with caplog.at_level("INFO"):
        assert t.manage()["reconciled"] == 2
    rows = t._q("SELECT ticker, result, pnl, error FROM trader_orders ORDER BY ticker")
    assert [(r["result"], float(r["pnl"]), r["error"]) for r in rows] == [
        ("yes", 0.49, None), ("no", -1.53, None)]
    assert t.blocked() is None
    assert len(btc.status()["recent"]) == 1
    assert "KXSOL15M | Early | 1 trades" in caplog.text
    assert "KXXRP15M | Early | 1 trades" in caplog.text


def test_early_order_queued_past_deadline_never_posts(wallet):
    ex, t, _ = wallet
    now = t._now()
    decision = dict(ticker=SOL, decision="UP", yes_bid=Decimal(".47"), yes_ask=Decimal(".49"),
                    spot_age_s=1, book_at=now, decided_at=now, close_time=T0 + 900,
                    scan_deadline=ex.now)
    assert t.enter_decision(decision).reason == "scan_entry_late"
    assert not ex.creates()


def test_sol_late80_signal_reaches_fake_exchange_without_calm_history(wallet):
    ex, t, _ = wallet
    _, (_, sol, _) = coin_bot.settings({})
    ex.sleep(T0 + 601 - ex.now)
    ex.set_book(SOL, [("0.84", "30")], [("0.15", "30")])
    clock = SimpleNamespace(now=t._now, epoch=ex.clock)
    opened = datetime.fromtimestamp(T0, timezone.utc)
    signals = coin_bot.Signals(sol, SOL, opened, t.settings,
                               lambda kind, event: coin_bot.dispatch(t, event, kind, clock), clock)
    book = feeds.parse_orderbook(ex._get_book(SOL).json(), SOL, clock.now())
    spot = feeds.Spot(Decimal("128"), clock.now(), clock.now())
    signals.observe(ex.now, Decimal("127"), spot, book)
    signals.observe(ex.now, Decimal("127"), spot, book)
    assert len(ex.creates()) == 1
    assert ex.creates()[0].body["client_order_id"] == f"c15L:{SOL}"
    assert ex.creates()[0].body["count"] == "1.00"

def test_eth_early_scan_reaches_fake_exchange_with_default_gap(wallet):
    ex, t, _ = wallet
    _, (eth, _, _) = coin_bot.settings({})
    ex.set_book(ETH, [("0.53", "30")], [("0.45", "30")])
    clock = SimpleNamespace(now=t._now, epoch=ex.clock)
    opened = datetime.fromtimestamp(T0 + 100, timezone.utc)
    signals = coin_bot.Signals(eth, ETH, opened, t.settings,
                               lambda kind, event: coin_bot.dispatch(t, event, kind, clock), clock)
    for mark in range(5, 61, 5):
        ex.sleep(T0 + 100 + mark + 0.1 - ex.now)
        book = feeds.parse_orderbook(ex._get_book(ETH).json(), ETH, clock.now())
        spot = feeds.Spot(Decimal("3001.20"), clock.now(), clock.now())
        signals.observe(ex.now, Decimal("3000"), spot, book)
    assert signals.scan.done
    assert [o.body["client_order_id"] for o in ex.creates()] == [f"c15:{ETH}:yes"]
    assert ex.creates()[0].body["count"] == "1.00"
