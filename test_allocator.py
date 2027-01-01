import threading
import time
import logging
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


def _holders(db_url):
    with closing(psycopg2.connect(db_url)) as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND classid = 0 "
                    "AND objid = %s AND objsubid = 1", (allocator.BTC_LEASE,))
        return cur.fetchone()[0]


_RIVALS = []


@pytest.fixture(autouse=True)
def _close_rivals():
    yield
    while _RIVALS:
        _RIVALS.pop().close()


def _ready(trader):
    with trader._db() as db:
        return allocator.btc_ready(db)


def _rival(db_url):
    conn = psycopg2.connect(db_url)
    _RIVALS.append(conn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(allocator.LEASE_SQL, (allocator.BTC_LEASE,))
        assert cur.fetchone()[0]
    return conn


def _spy(trader):
    opened, connect = [], trader._connect

    def tracked():
        opened.append(connect())
        return opened[-1]

    trader._connect = tracked
    return opened


def test_replacement_waits_for_the_old_replica_then_takes_the_lease(funding, db_url, caplog):
    caplog.set_level(logging.DEBUG)
    ex, btc, coins, alloc = funding
    old_replica = _rival(db_url)
    opened = _spy(btc)
    assert btc.join_allocator() is False
    assert btc.allocator_lease_state() == "waiting" and "lease unavailable | attempt=1" in caplog.text
    assert "retry_in=5s" in caplog.text and all(c.closed for c in opened)
    assert _ready(coins)                                  # the old replica is still a coordinated BTC worker
    assert enter(btc, TICKER).status == "placed"          # BTC itself keeps trading while it waits
    tried = len(opened)
    btc.join_allocator()
    btc.join_allocator()
    assert sum(1 for _ in caplog.records if "lease unavailable" in _.getMessage()) == 1
    ex.sleep(5)
    btc.join_allocator()
    assert "attempt=2" in caplog.text and "retry_in=10s" in caplog.text
    old_replica.close()                                   # the old replica exits; its session lock goes with it
    assert not _ready(coins) and _holders(db_url) == 0
    ex.sleep(10)
    btc.join_allocator()
    assert btc.allocator_lease_state() == "held" and "lease acquired | attempts=3 | waited=15s" in caplog.text
    assert [c for c in opened if not c.closed] == [btc._allocator_lease] and _holders(db_url) == 1
    tried = len(opened)
    for _ in range(3):
        ex.sleep(20)
        btc.join_allocator()
    assert btc.join_allocator() is True and _holders(db_url) == 1
    assert [c for c in opened[tried:] if c is btc._allocator_lease] == []
    assert _ready(coins)


def test_a_lost_lease_is_reacquired_only_once_it_is_free(funding, db_url, caplog):
    caplog.set_level(logging.INFO)
    ex, btc, coins, alloc = funding
    assert btc.join_allocator() is True
    with closing(psycopg2.connect(db_url)) as admin:
        admin.autocommit = True
        admin.cursor().execute("SELECT pg_terminate_backend(%s)", (btc._allocator_lease.info.backend_pid,))
    rival = _rival(db_url)
    ex.sleep(61)
    btc.join_allocator()
    assert "lease lost | reacquiring" in caplog.text
    assert btc.allocator_lease_state() == "waiting" and _holders(db_url) == 1
    rival.close()
    ex.sleep(5)
    btc.join_allocator()
    assert btc.allocator_lease_state() == "held" and _holders(db_url) == 1


def test_release_frees_the_lease_and_is_idempotent(funding, db_url):
    ex, btc, coins, alloc = funding
    assert btc.join_allocator() is True
    btc.release_allocator()
    btc.release_allocator()
    assert btc.allocator_lease_state() == "waiting" and _holders(db_url) == 0
    _rival(db_url).close()


def test_uncoordinated_btc_never_takes_the_lease(funding, db_url):
    ex, btc, coins, alloc = funding
    plain = Trader(Settings(live=True, subaccount=0), connect=lambda: psycopg2.connect(db_url),
                   client_factory=lambda _: make_client(ex, subaccount=0), clock=ex.clock, sleep=ex.sleep)
    assert plain.join_allocator() is False and plain.allocator_lease_state() == "off"
    plain.manage()
    assert _holders(db_url) == 0 and plain.status()["allocator_lease_holders"] == 0


def test_startup_with_the_lease_held_still_completes(funding, db_url, monkeypatch, caplog):
    import live_hook
    import trader as tr
    caplog.set_level(logging.INFO)
    ex, btc, coins, alloc = funding
    btc._lease_keeper = True
    monkeypatch.setattr(tr, "LEASE_RETRY_FIRST_S", 0.05)
    monkeypatch.setattr(tr, "_default", btc)
    monkeypatch.setenv("BTC_ALLOCATOR_COORDINATION", "1")
    rival = _rival(db_url)
    try:
        live_hook.startup()
        assert _wait(lambda: "lease unavailable | attempt=1" in caplog.text)
        assert btc.allocator_lease_state() == "waiting" and btc.status()["allocator_lease_holders"] == 1
        rival.close()                                      # the old replica exits
        assert _wait(lambda: btc.allocator_lease_state() == "held")
        assert "lease acquired" in caplog.text and _holders(db_url) == 1
    finally:
        btc.stop_allocator_keeper()
        rival.close()
    assert "startup report failed" not in caplog.text and "trade totals | All-time" in caplog.text
    assert not btc._keeper.is_alive() and _holders(db_url) == 0


class _FailsOnCommit:
    """A real lease connection whose transaction exit raises after the lock query has returned."""

    def __init__(self, conn):
        self.conn, self.closed = conn, False

    def cursor(self):
        return self.conn.cursor()

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, *exc):
        self.conn.__exit__(*exc)
        raise psycopg2.OperationalError("commit lost")

    def close(self):
        self.closed = True
        self.conn.close()


def test_a_failed_commit_after_a_granted_lock_is_not_an_acquisition(funding, db_url, caplog):
    caplog.set_level(logging.INFO)
    ex, btc, coins, alloc = funding
    wrapped = []
    connect = btc._connect
    btc._connect = lambda: wrapped.append(_FailsOnCommit(connect())) or wrapped[-1]
    assert btc.join_allocator() is False
    assert btc.allocator_lease_state() == "waiting" and wrapped[0].closed and _holders(db_url) == 0
    assert btc._lease_retry_at == ex.now + 5 and "lease acquired" not in caplog.text
    assert "could not check: OperationalError: commit lost" in caplog.text
    btc._connect = connect
    ex.sleep(5)
    btc.join_allocator()
    assert btc.allocator_lease_state() == "held" and _holders(db_url) == 1


def test_an_unverifiable_lease_is_kept_and_a_rival_holder_is_not_misreported(funding, db_url, caplog):
    caplog.set_level(logging.INFO)
    ex, btc, coins, alloc = funding
    assert btc.join_allocator() is True
    lease, connect = btc._allocator_lease, btc._connect

    def down():
        raise psycopg2.OperationalError("database unreachable")

    btc._connect = down
    ex.sleep(61)
    btc.join_allocator()
    assert btc._allocator_lease is lease and "lease check failed | keeping the lease" in caplog.text
    btc._connect = connect
    btc.release_allocator()
    _rival(db_url)
    caplog.clear()
    ex.sleep(61)
    btc.join_allocator()
    [line] = [r.getMessage() for r in caplog.records if "lease unavailable" in r.getMessage()]
    assert "another coordinated BTC worker" in line and "BTC trading continues | retry_in=" in line
    assert "coin" not in line and "transfer" not in line


def _wait(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def test_stalled_lease_io_never_holds_up_trading_or_management(funding, db_url, caplog):
    import live_hook
    caplog.set_level(logging.INFO)
    ex, btc, coins, alloc = funding
    btc._lease_keeper = True
    stalled, resume, connect = threading.Event(), threading.Event(), btc._connect

    def lease_io_stalls():
        if threading.current_thread().name == "btc-allocator-lease":
            stalled.set()
            resume.wait(10)
        return connect()

    btc._connect = lease_io_stalls
    try:
        assert btc.start_allocator_keeper() and btc.start_allocator_keeper()
        assert stalled.wait(5)
        started = time.monotonic()
        with live_hook._trade_lock:                        # the lock Scan._submit and enter_late need
            assert enter(btc, TICKER).status == "placed"
            assert "error" not in btc.manage()
        assert time.monotonic() - started < 3 and btc.allocator_lease_state() == "waiting"
        assert [t.name for t in threading.enumerate()].count("btc-allocator-lease") == 1
        resume.set()
        assert _wait(lambda: btc.allocator_lease_state() == "held")
    finally:
        resume.set()
        btc.stop_allocator_keeper()
    assert not btc._keeper.is_alive() and _holders(db_url) == 0
    assert btc.allocator_lease_state() == "waiting"

class _StallsInLeaseQuery:
    """A real connection whose lease query first sleeps on the server, as if the database had stalled."""

    def __init__(self, conn, started):
        self.conn, self.started = conn, started

    def __getattr__(self, name):                           # cancel, close, closed, get_backend_pid, ...
        return getattr(self.conn, name)

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, *exc):
        return self.conn.__exit__(*exc)

    def cursor(self):
        cur, started = self.conn.cursor(), self.started

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                cur.close()

            def execute(self, sql, args=None):
                if sql == allocator.LEASE_SQL:
                    started.set()
                    cur.execute("SELECT pg_sleep(60)")
                cur.execute(sql, args)

            def fetchone(self):
                return cur.fetchone()

        return Cursor()


def test_stopping_during_a_stalled_lease_query_cancels_it_and_keeps_no_lease(funding, db_url, caplog):
    caplog.set_level(logging.DEBUG)
    ex, btc, coins, alloc = funding
    btc._lease_keeper = True
    started, connect = threading.Event(), btc._connect
    btc._connect = lambda: _StallsInLeaseQuery(connect(), started)
    assert btc.start_allocator_keeper()
    assert started.wait(5)
    begun = time.monotonic()
    btc.stop_allocator_keeper()
    assert time.monotonic() - begun < 3                    # cancelled on the server, not left to run for 60 s
    assert not btc._keeper.is_alive() and btc._lease_io is None
    assert _holders(db_url) == 0 and "lease acquired" not in caplog.text
    assert "still finishing" not in caplog.text


def test_stopping_during_a_stalled_connect_waits_for_it_and_starts_no_lease_query(funding, db_url, caplog):
    caplog.set_level(logging.DEBUG)
    ex, btc, coins, alloc = funding
    btc._lease_keeper = True
    entered, finish, queries, connect = threading.Event(), threading.Event(), [], btc._connect

    def slow_connect():
        entered.set()
        finish.wait(10)
        conn = connect()
        queries.append(conn)
        return conn

    btc._connect = slow_connect
    assert btc.start_allocator_keeper()
    assert entered.wait(5)
    threading.Timer(0.5, finish.set).start()               # the connect completes while shutdown waits for it
    btc.stop_allocator_keeper()
    assert finish.is_set() and not btc._keeper.is_alive()
    assert all(conn.closed for conn in queries) and _holders(db_url) == 0
    assert "lease acquired" not in caplog.text and "still finishing" not in caplog.text
