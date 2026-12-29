import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import feeds
import manual_exit as me
import risk
from fake_exchange import T0, TICKER, make_exchange
from pgtest import db_url  # noqa: F401
from trader import Trader, iso


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path):
    if request.param == "postgres":
        import store
        request.getfixturevalue("db_url")
        return store.connect
    return lambda: sqlite3.connect(tmp_path / "manual.sqlite")


class Rig:
    def __init__(self, db, monkeypatch):
        monkeypatch.setenv("MANUAL_AUTO_SELL_ENABLED", "1")
        self.ex, self.client = make_exchange(subaccount=0, read_retries=0)
        self.db = db
        self.paused = False
        self.spot_gap = D(100)
        self.spot_age = 0
        self.restart()

    def now(self):
        return datetime.fromtimestamp(self.ex.now, timezone.utc)

    def restart(self):
        self.trader = Trader(risk.Settings(live=True, subaccount=0), connect=self.db,
                             client_factory=lambda _: self.client, clock=self.ex.clock, sleep=self.ex.sleep)
        self.ledger = self.trader.manual
        self.worker = me.Worker(self.trader, self.client, lambda: self.paused,
                                clock=SimpleNamespace(now=self.now), monotonic=self.ex.clock, spot=self.spot)

    def spot(self, **_):
        return feeds.Spot(D("87000.5") + self.spot_gap, self.now() - timedelta(seconds=self.spot_age), self.now())

    def manual(self, side="yes", n=1, approved=True, ticker=TICKER):
        response = self.client.create_order(ticker, side, 55, n, "ui:%s:%s" % (side, len(self.ex.orders)),
                                            post_only=False)
        oid = response["order_id"]
        if self.ex.orders[oid]["status"] == "resting":
            self.ex.fill(oid)
        if approved:
            self.ledger.approve(self.client.get_order(oid), oid, iso(self.now()))
        return oid

    def set_bid(self, side, price, size="10.00"):
        high, low = [(price, size)], [("0.0300", "10.00")]
        self.ex.set_book(TICKER, high if side == "yes" else low, low if side == "yes" else high)

    def exit_requests(self):
        return [r.body for r in self.ex.creates() if r.body.get("reduce_only")]


@pytest.mark.parametrize(("side", "book_side", "price"), [("yes", "ask", "0.9500"), ("no", "bid", "0.0500")])
def test_fractional_partial_exit_and_restart(db, monkeypatch, side, book_side, price):
    rig = Rig(db, monkeypatch)
    rig.manual(side, n=2)
    rig.ex.sleep(T0 + 600 - rig.ex.now)
    rig.set_bid(side, "0.9500", "0.75")
    rig.spot_gap = D(100) if side == "yes" else D(-100)
    rig.ex.inject("POST", "/portfolio/events/orders", "timeout_after")
    rig.worker.step()
    request, = rig.exit_requests()
    assert (request["side"], request["price"], request["count"], request["time_in_force"]) == (
        book_side, price, "2.00", "immediate_or_cancel")
    assert rig.ledger.pending()[0]["order_id"] is None

    rig.restart()
    rig.paused = True
    rig.worker.step()
    assert len(rig.exit_requests()) == 1
    rig.paused = False
    rig.ex.sleep(5)
    rig.set_bid(side, "0.8600")
    rig.worker.step()
    first, second = rig.exit_requests()
    assert second["count"] == "1.25" and second["client_order_id"] != first["client_order_id"]
    rig.worker.step()
    assert not rig.ledger.pending()
    assert not rig.client.list_positions(ticker=TICKER)


def test_unknown_without_order_is_never_reposted_after_restart(db, monkeypatch):
    rig = Rig(db, monkeypatch)
    rig.manual()
    rig.ex.sleep(T0 + 650 - rig.ex.now)
    rig.set_bid("yes", "0.9500")
    rig.ex.inject("POST", "/portfolio/events/orders", "timeout")
    rig.worker.step()
    rig.restart()
    rig.ex.sleep(90)
    rig.worker.step()
    assert len(rig.exit_requests()) == len(rig.ledger.pending()) == 1


def test_arming_staleness_and_floor_persist_across_restart(db, monkeypatch):
    rig = Rig(db, monkeypatch)
    rig.manual()
    rig.ex.sleep(T0 + 599 - rig.ex.now)
    rig.set_bid("yes", "0.9700")
    rig.worker.step()
    assert not rig.trader._q("SELECT * FROM manual_positions")
    rig.ex.sleep(2)
    rig.spot_gap = D(101)
    rig.worker.step()
    assert rig.trader._q("SELECT status FROM manual_positions") == [{"status": "armed"}]
    rig.set_bid("yes", "0.9400")
    rig.spot_age = 30
    rig.worker.step()
    assert not rig.exit_requests()
    rig.spot_age = 0
    rig.set_bid("yes", "0.8490")
    rig.worker.step()
    assert rig.trader._q("SELECT status FROM manual_positions") == [{"status": "settle"}]
    rig.restart()
    rig.set_bid("yes", "0.9500")
    rig.spot_gap = D(0)
    rig.worker.step()
    assert not rig.exit_requests()


def test_armed_position_accepts_exact_floor_but_rejects_stale_book(monkeypatch, tmp_path):
    rig = Rig(lambda: sqlite3.connect(tmp_path / "manual.sqlite"), monkeypatch)
    rig.manual()
    rig.ex.sleep(T0 + 600 - rig.ex.now)
    rig.set_bid("yes", "0.9490")
    rig.worker.step()
    assert not rig.exit_requests()
    rig.set_bid("yes", "0.9500")
    rig.spot_gap = D(101)
    rig.worker.step()
    rig.set_bid("yes", "0.8500")
    book = rig.worker._book(TICKER)
    rig.ex.sleep(20)
    rig.worker.book = lambda _: book
    rig.worker.step()
    assert not rig.exit_requests()
    rig.worker.book = rig.worker._book
    rig.worker.step()
    exit_order, = rig.exit_requests()
    assert exit_order["price"] == "0.8500"


def test_approval_and_mixed_ownership_are_required(db, monkeypatch):
    rig = Rig(db, monkeypatch)
    oid = rig.manual(approved=False)
    rig.ex.sleep(T0 + 650 - rig.ex.now)
    rig.set_bid("yes", "0.9500")
    rig.worker.step()
    rig.ledger.approve(rig.client.get_order(oid), oid, iso(rig.now()))
    assert not rig.exit_requests()
    rig.trader._x("INSERT INTO manual_positions (scope, ticker, status, side) VALUES (%s, %s, 'entry', '')",
                  (rig.ledger.scope, TICKER))
    rig.client.create_order(TICKER, "yes", 98, 1, "b15:" + TICKER + ":yes", post_only=False)
    bot = list(rig.ex.orders)[-1]
    with pytest.raises(me.EvidenceError, match="not eligible"):
        rig.ledger.approve(rig.client.get_order(bot), bot, iso(rig.now()))
    rig.worker.step()
    assert not rig.exit_requests()


@pytest.mark.parametrize("approved", [True, False])
def test_bot_reconcile_does_not_write_off_unverified_cash(monkeypatch, tmp_path, approved):
    rig = Rig(lambda: sqlite3.connect(tmp_path / "manual.sqlite"), monkeypatch)
    result = rig.trader.enter(TICKER, "UP", 49, 0, 0, 47, 49)
    assert result.accepted
    other = "KXBTC15M-OTHER"
    rig.ex.add_market(other, T0, T0 + 900)
    rig.manual(approved=approved, ticker=other)
    rig.ex.settle(TICKER, "yes")
    rig.trader.manage()
    if approved:
        assert rig.trader.blocked() is None
        assert rig.trader._q("SELECT mismatch_kind FROM trader_orders") == [{"mismatch_kind": "balance_mismatch"}]
        assert rig.trader._q("SELECT ticker FROM manual_fills") == [{"ticker": other}]
        rig.ex.sleep(125)
        rig.trader.manage()
        assert rig.trader.status()["halt"].startswith("balance_mismatch")
    else:
        assert rig.trader.status()["halt"].startswith("unknown_fill")


def test_429_cooldown_does_not_consume_entry_or_poll_early(monkeypatch, tmp_path):
    rig = Rig(lambda: sqlite3.connect(tmp_path / "manual.sqlite"), monkeypatch)
    rig.ex.inject("GET", "/portfolio/positions", "status", status=429, code="too_many_requests")
    rig.worker.step()
    rig.ex.sleep(5)
    rig.worker.step()
    assert len(rig.ex.calls("GET", "/portfolio/positions")) == 1
    assert rig.trader.enter(TICKER, "UP", 49, 0, 0, 47, 49).accepted
    rig.ex.sleep(25)
    rig.worker.step()
    assert len(rig.ex.calls("GET", "/portfolio/positions")) == 2
