from contextlib import closing
from dataclasses import replace
from decimal import Decimal

import psycopg2
import pytest

import allocator
from fake_exchange import TICKER, make_client, make_exchange
from pgtest import db_url  # noqa: F401
from risk import Settings
from test_coin_bot import SOL, enter
from trader import Trader


@pytest.fixture
def funding(db_url):
    ex, client = make_exchange()
    ex.wallet(1)
    ex.add_market(SOL, ex.now - 100, ex.now + 800)

    def instance(account, **kwargs):
        return Trader(Settings(live=True, subaccount=account), connect=lambda: psycopg2.connect(db_url),
                      client_factory=lambda _: make_client(ex, subaccount=account),
                      clock=ex.clock, sleep=ex.sleep, **kwargs)

    btc = instance(0, btc_allocation=True)
    coins = instance(1, coin_sizes={"KXSOL15M": 1})
    btc.initialize()
    coins.initialize()
    alloc = allocator.Allocator(coins, allocator.Settings(True, 50, 200, 250), client)
    try:
        yield ex, btc, coins, alloc
    finally:
        if btc._allocator_lease is not None:
            btc._allocator_lease.close()


def test_allocator_waits_for_upgraded_btc_and_unreconciled_slots(funding):
    ex, btc, coins, alloc = funding
    alloc.step()
    assert enter(coins, SOL).reason == "btc_wallet_isolation_unverified"
    assert not ex.writes
    btc.join_allocator()
    assert enter(btc, TICKER).status == "placed"
    alloc.step()
    assert not ex.transfers
    with coins._db() as db:
        assert allocator.fence(db) == (0, False)


def test_ledger_commits_before_post_and_bounds_daily_volume(funding, monkeypatch):
    ex, btc, coins, alloc = funding
    btc.join_allocator()
    post = alloc.client.transfer_subaccounts
    calls = []

    def witnessed(source, dest, amount, cid, shard):
        with closing(coins._connect()) as conn, conn.cursor() as cur:
            cur.execute("SELECT status, amount_cents FROM allocation_transfers WHERE client_transfer_id = %s", (cid,))
            assert cur.fetchone() == ("prepared", amount)
        assert enter(btc, TICKER).reason == "allocation_pending"
        assert enter(coins, SOL).reason == "allocation_pending"
        calls.append((source, dest, amount, shard))
        return post(source, dest, amount, cid, shard)

    monkeypatch.setattr(alloc.client, "transfer_subaccounts", witnessed)
    for _ in range(6):
        alloc.step()
    assert calls == [(0, 1, 200, 2), (0, 1, 50, 2)]
    assert (ex.wallet(0)[2], ex.wallet(1)[2]) == (Decimal("17.50"), Decimal("2.50"))
    ex.sleep(1)
    assert enter(coins, SOL).status == "placed"
    ex.sleep(1)
    assert enter(btc, TICKER).status == "placed"
    assert coins.status()["open_orders"][0]["contracts"] == 1
    assert btc.status()["open_orders"][0]["ticker"] == TICKER


def test_lost_transfer_response_never_reposts_even_after_restart(funding):
    ex, btc, coins, alloc = funding
    btc.join_allocator()
    endpoint = "/portfolio/subaccounts/transfer"
    ex.inject("POST", endpoint, "timeout_after")
    alloc.step()
    allocator.Allocator(coins, alloc.settings, alloc.client).step()
    assert len(ex.calls("POST", endpoint)) == 1
    assert ex.wallet(1)[2] == 2
    assert enter(btc, TICKER).reason == "allocation_pending"
    assert enter(coins, SOL).reason == "allocation_pending"


def test_transfer_waits_for_coin_reconciliation_and_can_return_funds(funding):
    ex, btc, coins, alloc = funding
    btc.join_allocator()
    ex.wallet(1)[2] = Decimal("4")
    alloc.settings = replace(alloc.settings, coin_percent=0)
    order = enter(coins, SOL)
    assert order.status == "placed"
    alloc.step()
    assert not ex.transfers
    ex.sleep(800)
    ex.settle(SOL, "yes")
    assert coins.manage()["reconciled"] == 1
    alloc.step()
    ex.sleep(1)
    alloc.step()
    assert ex.wallet(0)[2] == 22
    assert coins.blocked() is None


def test_stale_preflight_balance_cannot_reserve_after_confirmed_transfer(funding, monkeypatch):
    ex, btc, coins, alloc = funding
    btc.join_allocator()
    client = btc._get_client()
    read = client.get_balance

    def balance_then_transfer(*args, **kwargs):
        stale = read(*args, **kwargs)
        alloc.step()
        ex.sleep(1)
        alloc.step()
        return stale

    monkeypatch.setattr(client, "get_balance", balance_then_transfer)
    alloc.settings = replace(alloc.settings, max_daily_cents=200)
    assert enter(btc, TICKER).reason == "entry_reservation_changed"
    assert len(ex.transfers) == 1
    assert not ex.creates()


def test_allocator_config_defaults_to_disabled_btc_only_and_validates_targets():
    assert allocator.Settings.from_env({}) == allocator.Settings(False, 0, 1000, 2500)
    with pytest.raises(ValueError, match="add to 100"):
        allocator.Settings.from_env({"ALLOCATOR_TARGETS": "0:90,1:20"})
