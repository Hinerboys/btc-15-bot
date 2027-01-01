import json
import logging
import os
import socket
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import requests

import kalshi_client as kc
import late_entry as late
import risk
import trader as tr
from fake_exchange import KEY_ID, NEXT_TICKER, T0, TICKER, FakeExchange, Probe, ed_key, pem, zulu

D = Decimal
PG_URL = os.getenv("TEST_DATABASE_URL")   # set it to run this whole module on PostgreSQL (a schema per test)
PG_SCHEMAS = []
ENV_NAMES = ("LIVE", "KILL_SWITCH", "KALSHI_ENV", "KALSHI_EXCHANGE_INDEX", "KALSHI_SUBACCOUNT", "CONTRACTS_PER_MARKET",
             "MIN_ENTRY_CENTS", "MAX_ENTRY_CENTS", "ENTRY_BUFFER_CENTS", "MAX_SPREAD_CENTS", "MAX_SPOT_AGE_S", "MAX_QUOTE_AGE_S",
             "ORDER_TTL_S", "CANCEL_BEFORE_CLOSE_S", "DAILY_LOSS_LIMIT", "MAX_CONSECUTIVE_LOSSES",
             "BALANCE_TOLERANCE_CENTS", "MAX_API_ERRORS", "MAX_CLOCK_SKEW_S", "KALSHI_API_KEY_ID",
             "KALSHI_PRIVATE_KEY", "MAX_ENTRY_CENTS_STRONG", "STRONG_TAKER")


def at(ts):
    return tr.iso(datetime.fromtimestamp(ts, timezone.utc))


@pytest.fixture(autouse=True)
def _drop_postgres_schemas():
    yield
    while PG_SCHEMAS:
        import psycopg2
        admin = psycopg2.connect(PG_URL)
        admin.autocommit = True
        admin.cursor().execute("DROP SCHEMA %s CASCADE" % PG_SCHEMAS.pop())
        admin.close()


class Rig:
    """A Trader on sqlite (or on PostgreSQL when TEST_DATABASE_URL is set), using the real KalshiClient against the
    fake exchange. Time only moves when a test calls rig.ex.sleep()."""

    def __init__(self, tmp_path, live=True, client=True, via_default_client=False, **env):
        self.ex = FakeExchange(key=ed_key())
        self.probe = Probe(self.ex)
        self.client = kc.KalshiClient(KEY_ID, ed_key(), session=self.probe, clock=self.ex.clock,
                                      sleep=self.ex.sleep)
        self.has_client = client
        self.via_default_client = via_default_client    # build the client the way production does (needs the key env)
        self.seeded = 0
        if PG_URL:
            import psycopg2
            from psycopg2.extensions import make_dsn
            schema = "t_" + uuid.uuid4().hex[:12]
            admin = psycopg2.connect(PG_URL)
            admin.autocommit = True
            admin.cursor().execute("CREATE SCHEMA %s" % schema)
            admin.close()
            PG_SCHEMAS.append(schema)
            self.url = make_dsn(PG_URL, options="-csearch_path=%s" % schema)
            self.connect = lambda: psycopg2.connect(self.url)
        else:
            self.path = str(tmp_path / "trader.db")
            self.connect = lambda: sqlite3.connect(self.path)
        self.t = self.trader(live, **env)
        with self.t._db():
            pass                                       # create the tables

    def _factory(self, settings):
        assert self.has_client, "the Kalshi client must not be built here"
        if not self.via_default_client:
            return self.client
        client = tr._default_client(settings)           # what production builds, pointed at the fake exchange
        client._session, client._clock, client._sleep = self.probe, self.ex.clock, self.ex.sleep
        return client

    def trader(self, live=True, **env):
        environ = {"LIVE": "1" if live else "0"}
        environ.update({k: str(v) for k, v in env.items()})
        return tr.Trader(risk.Settings.from_env(environ), connect=lambda: self.connect(),
                         client_factory=self._factory, clock=self.ex.clock, sleep=self.ex.sleep)

    def sql(self, query, params=()):
        if PG_URL:
            import psycopg2
            import psycopg2.extras
            conn = psycopg2.connect(self.url)
            try:
                cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                cur.execute(query.replace("?", "%s"), params or None)
                rows = [dict(r) for r in cur.fetchall()] if cur.description else []
                conn.commit()
                return rows
            finally:
                conn.close()
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(query, params)]
            conn.commit()
            return rows
        finally:
            conn.close()

    def order(self, ticker=TICKER):
        rows = self.sql("SELECT * FROM trader_orders WHERE ticker = ?", (ticker,))
        assert len(rows) == 1, rows
        return rows[0]

    def halt_text(self):
        rows = self.sql("SELECT value FROM trader_state WHERE name = 'halt'")
        return rows[0]["value"] if rows else None

    def seed(self, *, ticker=None, mode="live", status="filled", filled=1, pnl=None, reconciled=None):
        """A finished order from earlier, written straight into the table."""
        self.seeded += 1
        self.sql("INSERT INTO trader_orders (client_order_id, ticker, direction, outcome, book_side, price_cents, "
                 "yes_price_cents, contracts, mode, status, filled, created_at, updated_at, reconciled_at, pnl) "
                 "VALUES (?, ?, 'UP', 'yes', 'bid', 48, 48, 1, ?, ?, ?, ?, ?, ?, ?)",
                 ("seed-%d" % self.seeded, ticker or "KXBTC15M-SEED%03d" % self.seeded, mode, status, filled,
                  at(T0), at(T0), None if reconciled is None else at(reconciled), pnl))


def enter(t, ticker=TICKER, direction="UP", limit=48, spot=2, quote=1, bid=47, ask=49, close=None):
    return t.enter(ticker, direction, limit, spot, quote, bid, ask, close)


def late_order(rig, direction="UP", *, rule="sniper", price=85, **overrides):
    bid, ask = (price - 1, price) if direction == "UP" else (100 - price, 101 - price)
    bid, ask = D(bid) / 100, D(ask) / 100
    row = dict(captured_at=at(rig.ex.now), yes_bid=bid, yes_ask=ask, spot_age_s=1)
    verdict = late.Verdict(rule, "trigger", row, direction, D(price) / 100)
    settings = late.Settings.from_env({"BTC_LATE_MODE": "on", **overrides})
    return rig.t.enter_late(TICKER, at(T0 + 900), verdict, settings)


@pytest.mark.parametrize("rule,seconds_left,ask,cap", [
    ("leader", 240, 87, 90),
    ("leader70", 90, 79, 80),
    ("sniper", 60, 92, 93),
])
@pytest.mark.parametrize("buffer", [None, 0, 2, 10])
def test_late_price_buffer_is_separate_and_capped(tmp_path, caplog, rule, seconds_left, ask, cap, buffer):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path, ENTRY_BUFFER_CENTS=1)
    rig.ex.sleep(T0 + 900 - seconds_left - rig.ex.now)
    settings = {"BTC_LATE_CONTRACTS_70": "1", "BTC_LATE_SNIPER_MAX_PRICE_CENTS": "93"}
    if buffer is not None:
        settings["BTC_LATE_PRICE_BUFFER_CENTS"] = str(buffer)
    assert late_order(rig, rule=rule, price=ask, **settings).status == "placed"
    expected = min(ask + (buffer or 0), cap)
    [create] = rig.ex.creates()
    assert create.body["price"] == f"{D(expected) / 100:.4f}"
    assert rig.order()["price_cents"] == expected
    order_log = messages(caplog, "order")[0]
    assert f"observed_ask_cents={ask} | buffer={buffer or 0} | price_cents={expected} |" in order_log
    assert f" | cap={cap} |" in order_log


@pytest.mark.parametrize("size,balance,expected", [("5%", "97.31", 9), ("100%", "2.50", 4), ("5", "97.31", 5)])
def test_opening_size_uses_preflight_cash_and_buffered_limit(tmp_path, caplog, size, balance, expected):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path, BTC_ENTRY_CONTRACTS=size, BTC_EXECUTION_PRICE_BUFFER_CENTS=2)
    rig.ex.balances[2] = D(balance)
    assert enter(rig.t).status == "placed"
    [create] = rig.ex.creates()
    assert (create.body["price"], create.body["count"]) == ("0.5000", f"{expected}.00")
    assert rig.order()["contracts"] == expected
    reads = rig.ex.calls("GET", "/portfolio/balance")
    assert len(reads) == 1 and reads[0].params["exchange_index"] == 2
    order_log = messages(caplog, "order")[0]
    assert f"contracts={expected} |" in order_log
    if size.endswith("%"):
        assert f" | size_pct={size} | balance={D(balance):.4f}" in order_log
    else:
        assert "size_pct=" not in order_log


@pytest.mark.parametrize("rule,seconds_left,ask,limit,key,balance,expected", [
    ("leader", 240, 87, 89, "BTC_LATE_CONTRACTS", "26.40", 2),
    ("leader70", 90, 79, 80, "BTC_LATE_CONTRACTS_70", "23.90", 2),
    ("sniper", 60, 92, 94, "BTC_LATE_CONTRACTS", "28.00", 2),
    ("sniper", 60, 92, 94, "BTC_LATE_CONTRACTS_SNIPER", "28.00", 2),
])
def test_late_percent_uses_each_rules_buffered_limit(tmp_path, rule, seconds_left, ask, limit, key, balance, expected):
    rig = Rig(tmp_path)
    rig.ex.balances[2] = D(balance)
    rig.ex.sleep(T0 + 900 - seconds_left - rig.ex.now)
    assert late_order(rig, rule=rule, price=ask, **{key: "10%", "BTC_LATE_PRICE_BUFFER_CENTS": "2"}).status == "placed"
    assert rig.order()["contracts"] == expected
    assert rig.order()["price_cents"] == limit


def test_percent_below_one_skips_without_reserving(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path, BTC_ENTRY_CONTRACTS="2.5%")
    rig.ex.balances[2] = D("10")
    result = enter(rig.t)
    assert (result.status, result.reason) == ("skipped", "size_below_one")
    assert "size_pct=2.5% | balance=10.0000 | price_cents=48 | contracts=0" in caplog.text
    assert not rig.ex.creates() and not rig.sql("SELECT * FROM trader_orders")
    assert rig.halt_text() is None


def test_paper_percent_skips_without_a_balance_request(tmp_path):
    rig = Rig(tmp_path, live=False, client=False, BTC_ENTRY_CONTRACTS="5%")
    result = enter(rig.t)
    assert (result.status, result.reason) == ("skipped", "size_requires_live_balance")
    assert not rig.sql("SELECT * FROM trader_orders")


@pytest.mark.parametrize("with_opening", [False, True])
def test_distinct_late_slots_reconcile_together_after_restart(tmp_path, caplog, with_opening):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    rig.ex.set_book(TICKER, [("0.10", "20")], [("0.10", "20")])
    if with_opening:
        opening = enter(rig.t)
        rig.ex.fill(opening.order_id, fee="0.01")
    rig.ex.sleep(T0 + 660 - rig.ex.now)
    leader = late_order(rig, rule="leader", BTC_LATE_CONTRACTS_80="3")
    assert leader.status == "placed" and leader.client_order_id == "b15L:" + TICKER
    rig.ex.fill(leader.order_id, fee="0.02")

    rig.ex.sleep(T0 + 810 - rig.ex.now)
    assert rig.t.manage()["reconciled"] == 0
    if with_opening:
        rig.ex.inject("POST", "/portfolio/events/orders", "timeout_after")
    leader70 = late_order(rig, "DOWN", rule="leader70", price=75, BTC_LATE_CONTRACTS_70="4")
    assert leader70.status == ("unknown" if with_opening else "placed")
    assert leader70.client_order_id == "b15L70:" + TICKER
    [order70] = [o for o in rig.ex.orders.values() if o["client_order_id"] == leader70.client_order_id]
    rig.ex.fill(order70["order_id"], fee="0.03")
    rig.ex.sleep(T0 + 840 - rig.ex.now)
    assert late_order(rig, rule="leader70", price=75, BTC_LATE_CONTRACTS_70="4").reason == "already_attempted"
    assert late_order(rig).reason == "already_attempted"
    assert enter(rig.t, NEXT_TICKER).reason == "other_market_open"

    rig.ex.sleep(T0 + 901 - rig.ex.now)
    rig.ex.settle(TICKER, "yes")
    restarted = rig.trader()
    assert restarted.manage()["reconciled"] == 2 + with_opening
    assert restarted.manage()["reconciled"] == 0
    assert restarted.blocked() is None
    orders = {r["entry_kind"]: r for r in rig.sql("SELECT * FROM trader_orders")}
    assert all(r["reconciled_at"] for r in orders.values())
    assert (orders["late"]["contracts"], orders["late70"]["contracts"]) == (3, 4)
    assert len(rig.sql("SELECT * FROM trader_fills")) == 2 + with_opening
    pnl = {key: D(value) for key, value in restarted.status()["pnl_today_live_by_entry"].items()}
    assert pnl == {"opening": D("0.51") if with_opening else D(0), "late": D("0.43"), "late70": D("-3.03")}
    assert rig.ex.balances[2] == 20 + sum(pnl.values())
    assert "Late 80 | 1 trades | W/L 1/0 (100.0%) | P&L +$0.43 | 3 contracts filled" in caplog.text
    assert "Late 70 | 1 trades | W/L 0/1 (0.0%) | P&L -$3.03 | 4 contracts filled" in caplog.text
    assert sum("All-time" in line for line in messages(caplog, "totals")) == 1


@pytest.mark.parametrize("old_slots", [False, True])
def test_migration_preserves_existing_late_order_and_adds_attribution(tmp_path, old_slots):
    rig = Rig(tmp_path)
    rig.sql("DROP TABLE trader_orders")
    schema = tr.SCHEMA[0].replace(",\n        late_rule TEXT", "")
    if old_slots:
        schema = schema.replace(tr.ENTRY_KIND_CHECK, "CHECK (entry_kind IN ('opening', 'late'))")
    rig.sql(schema)
    rig.sql("CREATE UNIQUE INDEX trader_order_slot ON trader_orders (ticker, entry_kind)")
    rig.seed(ticker=TICKER, mode="paper", status="paper", reconciled=T0)
    rig.sql("UPDATE trader_orders SET entry_kind = 'late', client_order_id = ?",
            ("b15L:" + TICKER,))
    rig.t = rig.trader(live=False)
    rig.ex.sleep(T0 + 810 - rig.ex.now)
    assert late_order(rig, rule="leader70", price=75, BTC_LATE_CONTRACTS_70="4").status == "paper"
    with rig.trader()._db():
        pass
    assert rig.sql("SELECT entry_kind, late_rule, client_order_id FROM trader_orders ORDER BY entry_kind") == [
        {"entry_kind": "late", "late_rule": None, "client_order_id": "b15L:" + TICKER},
        {"entry_kind": "late70", "late_rule": "leader70", "client_order_id": "b15L70:" + TICKER},
    ]


@pytest.mark.parametrize("direction,result,late_pnl,timeout,drift", [
    ("UP", "yes", "1.21", False, False), ("DOWN", "yes", "-8.79", True, False),
    ("UP", "yes", "1.21", False, True),
])
def test_opening_and_late_orders_share_cash_reconciliation(tmp_path, direction, result, late_pnl, timeout, drift):
    rig = Rig(tmp_path, ENTRY_BUFFER_CENTS=2)
    rig.ex.sleep(60)
    opening = enter(rig.t, limit=46)
    rig.ex.fill(opening.order_id, fee="0.01")
    rig.ex.sleep(T0 + 840 - rig.ex.now)
    # Both orders rest first; this drives a known fee and avoids relying on the fake's taker fee rounding.
    rig.ex.set_book(TICKER, [("0.10", "20")], [("0.10", "20")])
    if timeout:
        rig.ex.inject("POST", "/portfolio/events/orders", "timeout_after")
    entry = late_order(rig, direction, BTC_LATE_PRICE_BUFFER_CENTS="2")
    assert (entry.status, entry.client_order_id) == ("unknown" if timeout else "placed", "b15L:" + TICKER)
    assert rig.ex.creates()[-1].body["expiration_time"] == int(T0 + 870)
    assert late_order(rig, "DOWN" if direction == "UP" else "UP").reason == "already_attempted"
    assert enter(rig.t, NEXT_TICKER).reason == "other_market_open"
    [late_exchange_order] = [o for o in rig.ex.orders.values() if o["client_order_id"] == entry.client_order_id]
    rig.ex.fill(late_exchange_order["order_id"], fee="0.09")
    rig.ex.sleep(61)
    rig.ex.settle(TICKER, result)
    if drift:
        rig.ex.balances[2] += D("1")
        assert rig.t.manage()["reconciled"] == 0
        rig.ex.sleep(121)
    fill_reads = len(rig.ex.calls("GET", "/portfolio/fills"))
    assert rig.t.manage()["reconciled"] == 2
    assert len(rig.ex.calls("GET", "/portfolio/fills")) == fill_reads + 1
    orders = {r["entry_kind"]: r for r in rig.sql("SELECT * FROM trader_orders")}
    assert orders["opening"]["balance_before"] != orders["late"]["balance_before"]
    assert orders["late"]["contracts"] == 10 and orders["late"]["price_cents"] == 87
    assert D(str(orders["late"]["pnl"])) == D(late_pnl)
    assert D(str(orders["opening"]["pnl"])) == D("0.51")
    assert len(rig.sql("SELECT * FROM trader_fills")) == 2
    if drift:
        assert {r["error"] for r in orders.values()} == {"balance_mismatch"}
    else:
        assert orders["opening"]["error"] is None
        assert not orders["late"]["error"] or orders["late"]["error"].startswith("outcome_unknown:")
    assert rig.t.blocked() == ("halted" if drift else None)


def test_late_order_refuses_cutoff_and_unresolved_opening(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.inject("POST", "/portfolio/events/orders", "timeout_after")
    assert enter(rig.t).status == "unknown"
    rig.ex.sleep(T0 + 840 - rig.ex.now)
    assert late_order(rig).reason == "unresolved_sibling"
    rig.ex.sleep(26)
    assert late_order(rig).reason == "late_too_late"
    assert len(rig.ex.creates()) == 1


@pytest.mark.parametrize("delay_at", ["reservation", "clock_check"])
def test_late_order_rechecks_expiry_at_transport(tmp_path, monkeypatch, delay_at):
    rig = Rig(tmp_path)
    rig.ex.sleep(T0 + 864 - rig.ex.now)
    insert = rig.t._insert

    def slow_insert(*args, **kwargs):
        stored = insert(*args, **kwargs)
        if delay_at == "reservation":
            rig.ex.sleep(2)
        else:
            rig.client._clock_ok_until = 0
            rig.probe.before = lambda method, endpoint: rig.ex.sleep(2) if endpoint == "/exchange/status" else None
        return stored

    monkeypatch.setattr(rig.t, "_insert", slow_insert)
    assert late_order(rig).reason == "late_too_late"
    assert rig.ex.creates() == []
    assert rig.order()["error"] == "late_too_late" and rig.order()["reconciled_at"] is not None


def messages(caplog, event):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("trade %s |" % event)]


def refuse_dns(*args, **kwargs):
    raise AssertionError("network used where none is allowed")


# ---- paper mode

def test_paper_mode_records_the_intent_and_never_touches_the_network(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    monkeypatch.setattr(requests.Session, "request", refuse_dns)
    monkeypatch.setattr(socket.socket, "connect", refuse_dns)
    rig = Rig(tmp_path, live=False, client=False)
    res = enter(rig.t)
    assert (res.status, res.mode, res.reason, res.accepted) == ("paper", "paper", "", True)
    assert res.client_order_id == "b15:%s:yes" % TICKER
    row = rig.order()
    assert (row["mode"], row["status"], row["direction"], row["outcome"], row["book_side"], row["price_cents"],
            row["yes_price_cents"], row["contracts"]) == ("paper", "paper", "UP", "yes", "bid", 48, 48, 1)
    assert row["exchange_order_id"] is None and row["reconciled_at"] is not None

    down = enter(rig.t, NEXT_TICKER, "DOWN", 46)
    assert down.status == "paper"
    row = rig.order(NEXT_TICKER)
    assert (row["outcome"], row["book_side"], row["price_cents"], row["yes_price_cents"]) == ("no", "ask", 46, 54)

    assert rig.t.manage() == {"orders": 0, "cancels": 0, "reconciled": 0}
    assert rig.ex.log == []
    assert len(messages(caplog, "paper")) == 2


def test_paper_mode_is_one_attempt_per_market(tmp_path):
    rig = Rig(tmp_path, live=False, client=False)
    assert enter(rig.t).status == "paper"
    for again in (enter(rig.t), enter(rig.t, direction="DOWN", limit=46), enter(rig.trader(live=False))):
        assert (again.status, again.reason) == ("skipped", "already_attempted")
    assert len(rig.sql("SELECT * FROM trader_orders")) == 1


@pytest.mark.parametrize("kwargs,reason", [
    (dict(limit=70), "price_out_of_band"), (dict(spot=16), "spot_stale"), (dict(quote=None), "quote_age_unknown"),
    (dict(bid=40, ask=49), "spread_too_wide"), (dict(direction="SIDEWAYS"), "bad_direction"),
    (dict(ticker="KXETH15M-26DEC241145-45"), "wrong_series"),
    (dict(close=T0 + 100 + 59), "too_close_to_close")])
def test_entry_guards_skip_without_recording_anything(tmp_path, kwargs, reason):
    rig = Rig(tmp_path, live=False, client=False)
    res = enter(rig.t, **kwargs)
    assert (res.status, res.reason, res.accepted) == ("skipped", reason, False)
    assert rig.sql("SELECT * FROM trader_orders") == []


def test_stop_switches_block_even_paper_entries(tmp_path):
    rig = Rig(tmp_path, live=False, client=False)
    rig.t.kill()
    assert (enter(rig.t).status, enter(rig.t).reason) == ("halted", "kill_switch")
    rig.t.unkill()
    assert enter(rig.t, NEXT_TICKER).status == "paper"
    assert enter(rig.trader(live=False, KILL_SWITCH=1), "KXBTC15M-OTHER").reason == "kill_switch"
    assert rig.t.halt("test", "why") is True and rig.t.halt("again") is False
    res = enter(rig.t, "KXBTC15M-OTHER")
    assert (res.status, res.reason) == ("halted", "halted")
    assert rig.halt_text() == "test: why", "the first reason is kept"
    rig.t.resume()
    assert enter(rig.t, "KXBTC15M-OTHER").status == "paper"


def test_enter_never_raises_even_when_the_database_is_down(tmp_path):
    rig = Rig(tmp_path)

    def down():
        raise sqlite3.OperationalError("disk I/O error")

    rig.connect = down
    res = enter(rig.t)
    assert (res.status, res.reason, res.accepted) == ("error", "OperationalError", False)
    assert rig.ex.log == [], "nothing may be sent when the state cannot be read"
    assert rig.t.manage() == {"error": "OperationalError"}


# ---- live entry

def test_live_up_places_a_non_post_only_yes_limit(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path)
    res = enter(rig.t)
    assert (res.status, res.mode, res.reason, res.accepted) == ("placed", "live", "", True)
    (create,) = rig.ex.creates()
    assert create.body == {"ticker": TICKER, "client_order_id": "b15:%s:yes" % TICKER, "side": "bid",
                           "count": "1.00", "price": "0.4800", "time_in_force": "good_till_canceled",
                           "self_trade_prevention_type": "taker_at_cross", "post_only": False,
                           "exchange_index": 2, "expiration_time": int(T0 + 100 + 45)}
    order = rig.ex.orders[res.order_id]
    assert (order["status"], order["outcome_side"], order["yes_price_dollars"]) == ("resting", "yes", "0.4800")
    assert rig.ex.balances[2] == D("19.52")
    row = rig.order()
    assert (row["status"], row["exchange_order_id"], row["mode"]) == ("resting", res.order_id, "live")
    assert D(str(row["balance_before"])) == 20 and row["reconciled_at"] is None
    assert row["expires_at"] == at(T0 + 145) and row["close_time"] == at(T0 + 900)
    assert [(r.method, r.endpoint) for r in rig.ex.log if r.endpoint != "/exchange/status"] == [
        ("GET", "/markets/" + TICKER), ("GET", "/portfolio/orders"), ("GET", "/portfolio/balance"),
        ("POST", "/portfolio/events/orders"), ("GET", "/portfolio/orders/" + res.order_id)]
    assert any("status=submitting" in m for m in messages(caplog, "order"))
    assert any("status=resting" in m for m in messages(caplog, "order"))


def test_live_down_rests_a_no_bid_expressed_as_a_yes_ask(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t, direction="DOWN", limit=46)
    assert res.status == "placed"
    (create,) = rig.ex.creates()
    assert (create.body["side"], create.body["price"]) == ("ask", "0.5400")
    order = rig.ex.orders[res.order_id]
    assert (order["outcome_side"], order["no_price_dollars"], order["yes_price_dollars"]) == ("no", "0.4600", "0.5400")
    assert rig.ex.balances[2] == D("19.54"), "buying NO at 46 cents risks 46 cents"
    assert kc.order_problem(rig.client.get_order(res.order_id), TICKER, "no", 46, 1) is None
    row = rig.order()
    assert (row["direction"], row["outcome"], row["book_side"], row["price_cents"], row["yes_price_cents"]) == (
        "DOWN", "no", "ask", 46, 54)


def test_the_order_row_is_written_before_the_order_is_sent(tmp_path):
    rig = Rig(tmp_path)
    seen = []

    def before(method, endpoint):
        if method == "POST":
            seen.append(rig.sql("SELECT client_order_id, status FROM trader_orders"))

    rig.probe.before = before
    assert enter(rig.t).status == "placed"
    assert seen == [[{"client_order_id": "b15:%s:yes" % TICKER, "status": "submitting"}]]


def test_a_new_row_has_every_column_of_the_table(tmp_path):
    rig = Rig(tmp_path)
    if PG_URL:
        found = rig.sql("SELECT column_name AS name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'trader_orders'")
    else:
        found = rig.sql("PRAGMA table_info(trader_orders)")
    columns = [r["name"] for r in found]
    row = rig.t._new_row(TICKER, "UP", "yes", "cid", 48, "live", "submitting", rig.t._now(), None, None, None, 1)
    assert sorted(row) == sorted(columns)


def test_one_attempt_per_market_even_across_restarts_and_directions(tmp_path):
    rig = Rig(tmp_path)
    assert enter(rig.t).status == "placed"
    for again in (enter(rig.t), enter(rig.t, direction="DOWN", limit=46), enter(rig.trader())):
        assert (again.status, again.reason) == ("skipped", "already_attempted")
    assert len(rig.ex.creates()) == 1


def test_a_lost_database_cannot_double_order(tmp_path):
    rig = Rig(tmp_path)
    enter(rig.t)
    rig.sql("DELETE FROM trader_orders")
    res = enter(rig.t)                                  # Kalshi still shows the first order
    assert (res.status, res.reason) == ("halted", "unowned_orders")
    assert len(rig.ex.creates()) == 1 and rig.sql("SELECT 1 AS one FROM trader_orders") == []
    assert rig.halt_text().startswith("unowned_orders")


def test_an_unowned_filled_order_blocks_the_opposite_side_too(tmp_path):
    rig = Rig(tmp_path)
    first = enter(rig.t)
    rig.ex.fill(first.order_id)
    rig.sql("DELETE FROM trader_orders")
    res = enter(rig.t, direction="DOWN", limit=46)
    assert (res.status, res.reason) == ("halted", "unowned_orders")
    assert len(rig.ex.creates()) == 1


def test_a_cancelled_unfilled_order_on_the_market_is_not_exposure(tmp_path):
    rig = Rig(tmp_path)
    first = enter(rig.t)
    rig.client.cancel_order(first.order_id, TICKER)
    rig.sql("DELETE FROM trader_orders")
    assert enter(rig.t).status == "placed"
    assert len(rig.ex.creates()) == 2


def test_an_orders_read_that_fails_is_not_trusted_as_empty(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.inject("GET", "/portfolio/orders", "status", status=503, code="service_unavailable", times=30)
    res = enter(rig.t)
    assert not res.accepted and rig.ex.creates() == []
    assert rig.sql("SELECT 1 AS one FROM trader_orders") == []


def test_a_lost_insert_race_sends_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.seed(ticker=TICKER, mode="paper", status="paper", reconciled=T0)
    real, seen = rig.t._q, []

    def hide_once(sql, params=()):
        if "SELECT 1 AS one" in sql and not seen:
            seen.append(1)
            return []
        return real(sql, params)

    rig.t._q = hide_once
    res = enter(rig.t)
    assert (res.status, res.reason) == ("skipped", "already_attempted")
    assert rig.ex.creates() == []


def test_the_database_refuses_a_second_open_live_order(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    rig.seed(ticker="KXBTC15M-OPEN", status="resting", filled=0)
    real, seen = rig.t._q, []

    def hide_the_open_row_once(sql, params=()):
        if "AND reconciled_at IS NULL" in sql and not seen:
            seen.append(1)
            return []
        return real(sql, params)

    rig.t._q = hide_the_open_row_once
    res = rig.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=5)
    assert (res.status, res.reason) == ("skipped", "other_market_open")
    assert rig.ex.creates() == [] and rig.sql("SELECT 1 AS one FROM trader_orders WHERE ticker = ?", (TICKER,)) == []


def test_a_kill_switch_thrown_during_the_preflight_stops_the_send(tmp_path):
    rig = Rig(tmp_path)

    def before(method, endpoint):
        if endpoint == "/portfolio/balance":
            rig.sql("INSERT INTO trader_state (name, value, updated_at) VALUES ('kill_switch', '1', 'now')")

    rig.probe.before = before
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "kill_switch")
    assert rig.ex.creates() == []
    row = rig.order()
    assert row["status"] == "rejected" and row["reconciled_at"] is not None


def test_ages_are_judged_again_after_a_slow_preflight(tmp_path):
    rig = Rig(tmp_path)

    def before(method, endpoint):
        if endpoint == "/portfolio/balance":
            rig.ex.sleep(10)

    rig.probe.before = before
    res = enter(rig.t, spot=8, quote=1)                 # fresh when called, 18 s old by the time it would be sent
    assert (res.status, res.reason) == ("skipped", "spot_stale")
    assert rig.ex.creates() == [] and rig.sql("SELECT 1 AS one FROM trader_orders") == []


def test_a_failure_after_the_order_was_accepted_is_unknown_and_resolved_by_manage(tmp_path):
    rig = Rig(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("reply handling broke")

    rig.t._after_create = boom
    res = enter(rig.t)
    assert (res.status, res.reason) == ("unknown", "unexpected_RuntimeError")
    assert len(rig.ex.creates()) == 1 and rig.order()["status"] == "submitting"
    assert rig.halt_text().startswith("unexpected_RuntimeError")
    rig.t.manage()                                      # reads the order back by client_order_id; the halt cancels it
    row = rig.order()
    assert row["exchange_order_id"] and row["status"] in ("cancel_requested", "canceled")
    assert not rig.ex.resting()


def test_one_market_at_a_time(tmp_path):
    rig = Rig(tmp_path)
    assert enter(rig.t).status == "placed"
    rig.ex.add_market(NEXT_TICKER, T0 + 900, T0 + 1800, status="active")
    res = enter(rig.t, NEXT_TICKER)
    assert (res.status, res.reason) == ("skipped", "other_market_open")
    rig.ex.sleep(50)                                    # the first order expires and is reconciled
    assert rig.t.manage()["reconciled"] == 1
    assert enter(rig.t, NEXT_TICKER).status == "placed"
    assert len(rig.ex.creates()) == 2


def test_a_filled_unsettled_order_blocks_the_next_market(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(5)
    assert rig.t.manage()["reconciled"] == 0
    rig.ex.sleep(900)
    rig.ex.add_market(NEXT_TICKER, T0 + 900, T0 + 1800)
    blocked = enter(rig.t, NEXT_TICKER)
    assert (blocked.status, blocked.reason) == ("skipped", "previous_unreconciled")
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    assert enter(rig.t, NEXT_TICKER).status == "placed"


def test_contracts_per_market_is_configurable(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=3)
    assert enter(rig.t).status == "placed"
    assert rig.ex.creates()[0].body["count"] == "3.00"
    assert rig.ex.balances[2] == D("18.56")
    assert rig.order()["contracts"] == 3


def test_a_requested_size_is_used_and_capped_by_contracts_per_market(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    assert rig.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=4).status == "placed"
    assert rig.ex.creates()[0].body["count"] == "4.00"
    assert rig.order()["contracts"] == 4
    (tmp_path / "capped").mkdir()
    capped = Rig(tmp_path / "capped", live=False, client=False, CONTRACTS_PER_MARKET=2)
    assert capped.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=5).status == "paper"
    assert capped.order()["contracts"] == 2


@pytest.mark.parametrize("bad", [0, -1, 2.5, True, "3"])
def test_an_invalid_requested_size_is_skipped(tmp_path, bad):
    rig = Rig(tmp_path, live=False, client=False, CONTRACTS_PER_MARKET=5)
    res = rig.t.enter_decision(decision(contracts=bad))
    assert (res.status, res.reason) == ("skipped", "bad_contracts")
    assert rig.sql("SELECT * FROM trader_orders") == []


def test_requested_size_the_balance_cannot_cover_is_reduced_not_halted(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    rig.ex.balances = {0: D(0), 2: D("1.00")}
    res = rig.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=5)
    assert res.status == "placed" and rig.halt_text() in (None, "")
    assert rig.ex.creates()[0].body["count"] == "2.00"
    assert rig.order()["contracts"] == 2


def test_large_configured_size_is_reduced_to_fee_inclusive_affordability(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=2147483647)
    rig.ex.balances = {0: D(0), 2: D("1.00")}
    assert enter(rig.t).status == "placed"
    assert rig.ex.creates()[0].body["count"] == "2.00"
    assert rig.order()["contracts"] == 2


@pytest.mark.parametrize("balance,expected", [("0.49", 0), ("0.50", 1), ("0.99", 1), ("1.00", 2),
                                                ("1.99", 4), ("2.49", 5)])
def test_sized_live_orders_obey_taker_fee_affordability_boundaries(tmp_path, balance, expected):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    rig.ex.balances = {0: D(0), 2: D(balance)}
    result = rig.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=5)
    if expected == 0:
        assert (result.status, result.reason) == ("halted", "insufficient_funds")
        assert not rig.ex.creates()
    else:
        assert result.status == "placed" and rig.order()["contracts"] == expected
        assert rig.ex.creates()[0].body["count"] == "%.2f" % expected


@pytest.mark.parametrize("balances", [{0: D(20), 2: D(0)}, {0: D(0), 2: D("0.30")}], ids=["money_on_other_shard",
                                                                                         "too_little"])
def test_not_enough_money_halts_and_sends_nothing(tmp_path, balances):
    rig = Rig(tmp_path)
    rig.ex.balances = balances
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "insufficient_funds")
    assert rig.ex.creates() == [] and rig.sql("SELECT * FROM trader_orders") == []
    assert rig.halt_text().startswith("insufficient_funds")
    assert enter(rig.t).reason == "halted"


@pytest.mark.parametrize("change,reason", [
    (lambda ex: ex.markets[TICKER].update(status="initialized", _open=T0 + 500), "market_not_active"),
    (lambda ex: ex.markets[TICKER].update(status="closed"), "market_not_active"),
    (lambda ex: ex.markets[TICKER].update(exchange_index=0), "wrong_exchange_index"),
    (lambda ex: ex.markets[TICKER].update(close_time=""), "no_close_time"),
    (lambda ex: ex.sleep(741), "too_close_to_close")], ids=["initialized", "closed", "shard", "no_close", "late"])
def test_the_market_itself_is_checked_before_any_order(tmp_path, change, reason):
    rig = Rig(tmp_path)
    change(rig.ex)
    res = enter(rig.t)
    assert (res.status, res.reason) == ("skipped", reason)
    assert rig.ex.creates() == [] and rig.ex.calls("GET", "/portfolio/balance") == []
    assert rig.sql("SELECT * FROM trader_orders") == []


def test_non_post_only_limit_fills_when_a_stale_quote_is_marketable(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.set_book(TICKER, [("0.4700", "10.00")], [("0.5200", "10.00")])      # the real YES ask is 48
    res = enter(rig.t)                                                         # the caller still believes 49
    assert res.status == "placed"
    row = rig.order()
    assert row["status"] == "filled" and row["reconciled_at"] is None
    assert rig.t.blocked() is None and rig.ex.balances[2] < 20
    assert enter(rig.t).reason == "already_attempted"
    assert len(rig.ex.creates()) == 1


@pytest.mark.parametrize("http,code,status,reason,halts", [
    (409, "market_inactive", "skipped", "market_inactive", False),
    (429, "too_many_requests", "skipped", "rate_limited", False),
    (401, "authentication_error", "halted", "auth_failed", True),
    (403, "permission_denied", "halted", "auth_failed", True),
    (404, "insufficient_shard_balance", "halted", "insufficient_funds", True),
    (400, "insufficient_balance", "halted", "insufficient_funds", True),
    (400, "invalid_parameters", "halted", "unexpected_invalid_parameters", True)])
def test_a_definite_refusal_closes_the_market_and_halts_only_when_it_should(tmp_path, http, code, status, reason,
                                                                           halts):
    rig = Rig(tmp_path)
    rig.ex.inject("POST", "/portfolio/events/orders", "status", status=http, code=code, times=3)
    res = enter(rig.t)
    assert (res.status, res.reason, res.accepted) == (status, reason, False)
    row = rig.order()
    assert row["status"] == "rejected" and row["reconciled_at"] is not None and reason in row["error"]
    assert len(rig.ex.creates()) == 1
    assert (rig.t.blocked() == "halted") is halts
    if halts:
        assert rig.halt_text().startswith(reason)
    assert enter(rig.t).reason == ("halted" if halts else "already_attempted")
    assert len(rig.ex.creates()) == 1


@pytest.mark.parametrize("kind,kw,processed", [
    ("timeout", {}, False), ("timeout_after", {}, True),
    ("status", dict(status=503, code="service_unavailable"), False),
    ("status", dict(status=408, code="request_timeout"), False),
    ("status_after", dict(status=500, code="internal_error"), True)])
def test_a_lost_reply_leaves_the_order_unknown_and_it_is_never_resent(tmp_path, kind, kw, processed):
    rig = Rig(tmp_path)
    rig.ex.honor_expiration = False
    rig.ex.inject("POST", "/portfolio/events/orders", kind, times=5, **kw)
    res = enter(rig.t)
    assert (res.status, res.reason, res.accepted) == ("unknown", "outcome_unknown", False)
    assert rig.order()["status"] == "unknown"
    assert enter(rig.t).reason == "already_attempted"

    rig.t.manage()
    if processed:
        row = rig.order()
        assert row["status"] == "resting" and row["exchange_order_id"] in rig.ex.orders
        rig.ex.sleep(50)
        assert rig.t.manage()["cancels"] == 1
        assert rig.ex.calls("DELETE")[0].endpoint.endswith(row["exchange_order_id"])
    else:
        assert rig.order()["status"] == "unknown"
        rig.ex.sleep(130)
        assert rig.t.manage()["reconciled"] == 1
        row = rig.order()
        assert row["status"] == "not_found" and row["reconciled_at"] is not None
        assert rig.ex.orders == {}
    assert len(rig.ex.creates()) == 1, "an order whose outcome is unknown must never be sent again"


def test_repeated_api_errors_halt_trading(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.inject("POST", "/portfolio/events/orders", "timeout")
    assert enter(rig.t).status == "unknown"                                    # create_order: 1 error
    rig.ex.inject("GET", "/portfolio/orders", "status", status=503, code="service_unavailable", times=30)
    rig.t.manage()                                                             # list_orders: error 1
    rig.t.manage()                                                             # error 2
    assert rig.t.blocked() is None
    rig.t.manage()                                                             # error 3: the same operation
    assert rig.t.blocked() == "halted" and rig.halt_text().startswith("repeated_api_errors")
    assert enter(rig.t, NEXT_TICKER).reason == "halted"


def test_a_failing_operation_halts_even_while_other_calls_succeed(tmp_path):
    rig = Rig(tmp_path, MAX_API_ERRORS=2)
    rig.ex.inject("GET", "/portfolio/balance", "status", status=503, code="service_unavailable", times=30)
    assert enter(rig.t).status == "error"               # the orders read succeeds, the balance read fails
    assert rig.t.blocked() is None
    assert enter(rig.t).status == "error"               # the orders read succeeded again in between
    assert rig.t.blocked() == "halted" and rig.halt_text().startswith("repeated_api_errors")
    assert rig.ex.creates() == []


def test_a_successful_call_resets_the_error_count(tmp_path):
    rig = Rig(tmp_path, MAX_API_ERRORS=2)
    rig.ex.inject("GET", "/portfolio/balance", "status", status=503, code="service_unavailable", times=3)
    assert enter(rig.t).status == "error"                                      # 3 attempts inside the client = 1 error
    assert enter(rig.t).status == "placed"                                     # success resets the count
    assert rig.t.blocked() is None


def test_an_unexpected_exception_while_sending_is_unknown_and_halts(tmp_path):
    rig = Rig(tmp_path)

    def explode(method, endpoint):
        if method == "POST":
            raise RuntimeError("disk on fire")

    rig.probe.before = explode
    res = enter(rig.t)
    assert (res.status, res.reason) == ("unknown", "unexpected_RuntimeError")
    assert "RuntimeError" in rig.order()["error"] and rig.order()["status"] == "unknown"
    assert rig.halt_text().startswith("unexpected_RuntimeError")


def test_a_wrong_side_read_back_halts_and_cancels(tmp_path):
    rig = Rig(tmp_path)

    def corrupt(method, endpoint, resp):
        if method == "POST" and resp.status_code == 201:
            rig.ex.orders[resp.json()["order_id"]]["book_side"] = "ask"

    rig.probe.after = corrupt
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "order_mismatch")
    assert rig.halt_text().startswith("order_mismatch") and "book_side" in rig.halt_text()
    assert rig.ex.orders[res.order_id]["status"] == "canceled"
    assert rig.order()["status"] == "cancel_requested"
    rig.t.manage()
    assert rig.order()["reconciled_at"] is not None


def test_an_echoed_client_order_id_that_differs_halts(tmp_path):
    rig = Rig(tmp_path)

    def echo_wrong(method, endpoint, resp):
        if method == "POST" and resp.status_code == 201:
            resp._content = json.dumps(dict(resp.json(), client_order_id="someone-else")).encode()

    rig.probe.after = echo_wrong
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "order_mismatch")
    assert rig.t.manage()["cancels"] == 1, "a halted trader cancels what it left resting"


def test_an_order_cancelled_by_kalshi_on_placement_is_rejected_not_placed(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path)

    def cancel_at_once(method, endpoint, resp):
        if method == "POST" and resp.status_code == 201:
            rig.ex._cancel(rig.ex.orders[resp.json()["order_id"]])

    rig.probe.after = cancel_at_once
    res = enter(rig.t)
    assert (res.status, res.reason) == ("rejected", "canceled_on_placement") and not res.accepted
    assert res.order_id == "order-1" and rig.order()["status"] == "canceled" and rig.t.blocked() is None
    assert any("reason=canceled_on_placement" in m for m in messages(caplog, "order"))
    assert rig.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 1}, "the row closes on the next manage"
    assert rig.order()["reconciled_at"] is not None and rig.ex.balances[2] == 20
    assert enter(rig.t).reason == "already_attempted" and len(rig.ex.creates()) == 1


def test_a_partly_filled_order_that_kalshi_cancels_is_still_a_position(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=3)

    def fill_some_and_cancel(method, endpoint, resp):
        if method == "POST" and resp.status_code == 201:
            order_id = resp.json()["order_id"]
            rig.ex.fill(order_id, 1)
            rig.ex._cancel(rig.ex.orders[order_id])

    rig.probe.after = fill_some_and_cancel
    res = enter(rig.t)
    assert (res.status, res.reason) == ("placed", "canceled_after_partial_fill")
    row = rig.order()
    assert row["status"] == "canceled" and D(str(row["filled"])) == 1 and row["reconciled_at"] is None


def test_an_accepted_order_that_cannot_be_confirmed_is_unknown_not_placed(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.new_order_404_reads = 5

    def without_counts(method, endpoint, resp):
        if method == "POST" and resp.status_code == 201:
            body = {k: v for k, v in resp.json().items() if k not in ("fill_count", "remaining_count")}
            resp._content = json.dumps(body).encode()

    rig.probe.after = without_counts
    res = enter(rig.t)
    assert (res.status, res.reason) == ("unknown", "unconfirmed") and res.order_id == "order-1"
    assert rig.order()["status"] == "unknown"
    assert enter(rig.t).status == "skipped", "an unconfirmed order is never entered again"


def test_new_orders_that_are_not_readable_yet_are_tolerated(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.new_order_404_reads = 2
    res = enter(rig.t)
    assert res.status == "placed" and rig.order()["status"] == "resting"
    assert len(rig.ex.calls("GET", "/portfolio/orders/")) == 3

    slow = Rig(tmp_path / "slow") if (tmp_path / "slow").mkdir() is None else None
    slow.ex.new_order_404_reads = 4
    assert enter(slow.t).status == "placed"
    assert slow.t.manage()["cancels"] == 0 and slow.order()["status"] == "resting"
    assert slow.t.manage()["cancels"] == 0 and slow.t.blocked() is None


def test_an_order_that_vanishes_becomes_unknown_then_not_found(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.orders.pop(res.order_id)
    rig.ex.balances[2] += D("0.48")
    rig.ex.sleep(5)
    rig.t.manage()
    assert rig.order()["status"] == "resting", "a young order may simply not be readable yet"
    rig.ex.sleep(30)
    rig.t.manage()
    assert rig.order()["status"] == "unknown" and "404" in rig.order()["error"]
    rig.ex.sleep(100)
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["status"] == "not_found" and rig.t.blocked() is None


def test_missing_credentials_is_an_error_not_an_order(tmp_path):
    rig = Rig(tmp_path)

    def missing(settings):
        raise kc.KalshiConfigError("KALSHI_API_KEY_ID is not set")

    rig.t._client_factory = missing
    res = enter(rig.t)
    assert (res.status, res.reason) == ("error", "no_credentials")
    assert rig.ex.log == [] and rig.sql("SELECT * FROM trader_orders") == []

    ok = Rig(tmp_path / "ok") if (tmp_path / "ok").mkdir() is None else None
    assert enter(ok.t).status == "placed"
    ok.t._client, ok.t._client_factory = None, missing
    assert ok.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 0, "error": "no_credentials"}


def test_a_slow_clock_halts_loudly_before_anything_is_signed(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path)
    rig.ex.local_offset = -44.0
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "clock_skew")
    assert rig.ex.creates() == [] and rig.sql("SELECT * FROM trader_orders") == []
    assert all(r.endpoint in ("/exchange/status",) or r.endpoint.startswith("/markets") for r in rig.ex.log)
    assert any("behind" in m for m in messages(caplog, "error"))
    assert rig.t.blocked() == "halted"
    assert enter(rig.t).status == "halted"


# ---- optional loss limits

def test_loss_limits_are_off_unless_set(tmp_path):
    rig = Rig(tmp_path)
    for i in range(5):
        rig.seed(pnl="-10", reconciled=T0 - 600 * (i + 1))
    assert enter(rig.t).status == "placed"


def test_daily_loss_limit_counts_todays_new_york_losses_only(tmp_path):
    rig = Rig(tmp_path, DAILY_LOSS_LIMIT="1.00")
    rig.seed(pnl="-5", reconciled=T0 - 12 * 3600)       # 11:30 pm yesterday in New York: not today
    rig.seed(pnl="-0.50", reconciled=T0 - 3600)
    rig.seed(pnl="-0.50", reconciled=T0 - 1800)
    res = enter(rig.t)
    assert (res.status, res.reason) == ("skipped", "daily_loss_limit") and rig.ex.log == []
    assert rig.t.blocked() is None, "the daily limit is a skip, not a halt"
    rig.seed(pnl="0.01", reconciled=T0 - 900)
    assert enter(rig.t).status == "placed"


def test_deploy_loss_limit_nets_wins_and_losses(tmp_path, caplog):
    rig = Rig(tmp_path, BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD="200")
    started = rig.ex.now
    rig.seed(pnl="-1000", reconciled=started - 1)
    rig.seed(pnl="400", reconciled=started)
    rig.seed(pnl="-200", reconciled=started)
    rig.seed(pnl="-1000", mode="paper", reconciled=started)
    with caplog.at_level(logging.INFO):
        rig.t.log_totals()
    assert "Deploy | net +$200.00 | room $400.00 | limit $200.00" in caplog.text
    assert enter(rig.t).status == "placed"


def test_deploy_loss_limit_latches_for_all_entries_and_clears_on_restart(tmp_path, caplog):
    config = {"BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD": "200"}
    rig = Rig(tmp_path, **config)
    rig.seed(pnl="-200", reconciled=rig.ex.now)
    rig.ex.sleep(T0 + 810 - rig.ex.now)
    assert enter(rig.t).reason == "deploy_loss_limit"
    assert late_order(rig, rule="leader70", price=75, BTC_LATE_CONTRACTS_70="4").reason == "deploy_loss_limit"
    rig.seed(pnl="400", reconciled=rig.ex.now)
    assert late_order(rig).reason == "deploy_loss_limit"
    assert rig.halt_text() is None and not rig.ex.creates()
    assert caplog.text.count("live entries blocked until restart") == 1
    rig.ex.sleep(1)
    rig.t = rig.trader(**config)
    assert late_order(rig, rule="leader70", price=75, BTC_LATE_CONTRACTS_70="4").status == "placed"


def test_settlement_latches_deploy_loss_before_the_next_entry(tmp_path, caplog):
    rig = Rig(tmp_path, BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD="0.48")
    order = enter(rig.t)
    rig.ex.fill(order.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "no")
    with caplog.at_level(logging.INFO):
        assert rig.t.manage()["reconciled"] == 1
    assert "Deploy | net -$0.48 | room $0.00 | limit $0.48 | blocked until restart" in caplog.text
    assert enter(rig.t, NEXT_TICKER).reason == "deploy_loss_limit"
    assert rig.halt_text() is None



def test_totals_show_the_daily_loss_beside_the_deploy_loss_across_redeploys(tmp_path, caplog):
    config = {"DAILY_LOSS_LIMIT": "400", "BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD": "200"}
    rig = Rig(tmp_path, **config)
    day = risk.et_day_start(datetime.fromtimestamp(rig.ex.now, timezone.utc)).timestamp()
    rig.seed(pnl="-500", reconciled=day - 1)               # before 9 PM Pacific: yesterday
    rig.seed(pnl="-150", reconciled=day)                   # today, settled under an earlier deploy
    rig.seed(pnl="-900", mode="paper", reconciled=day)
    rig.ex.sleep(1)
    rig.t = rig.trader(**config)                           # a redeploy resets only the deploy counter
    rig.seed(pnl="-50", reconciled=rig.ex.now)
    with caplog.at_level(logging.INFO):
        rig.t.log_totals()
    assert messages(caplog, "totals")[-2:] == [
        "trade totals | Today | net -$200.00 | room $200.00 | limit $400.00 | since Dec 23 9:00 PM PST",
        "trade totals | Deploy | net -$50.00 | room $150.00 | limit $200.00"]
    status = rig.t.status()
    assert (status["pnl_today_live"], status["pnl_today_since"], status["daily_loss_limit"]) == (
        "-200", "2026-12-23 21:00 PST", "400")
    rig.seed(pnl="-200", reconciled=rig.ex.now)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rig.t.log_totals()
    assert "Today | net -$400.00 | room $0.00 | limit $400.00 | blocked until 9 PM Pacific | since Dec 23" in caplog.text
    assert enter(rig.t).reason == "deploy_loss_limit"

def test_consecutive_loss_limit_halts_until_resumed(tmp_path):
    rig = Rig(tmp_path, MAX_CONSECUTIVE_LOSSES=2)
    rig.seed(pnl="-0.48", reconciled=T0 - 3000)
    rig.seed(pnl="0", filled=0, status="canceled", reconciled=T0 - 2500)      # unfilled: does not break the run
    rig.seed(pnl="-0.48", reconciled=T0 - 2000)
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "max_consecutive_losses") and rig.ex.log == []
    assert rig.halt_text().startswith("max_consecutive_losses")
    assert enter(rig.t).reason == "halted"
    rig.t.resume()
    assert enter(rig.t).status == "placed", "resume restarts the count"


def test_a_win_breaks_the_losing_run(tmp_path):
    rig = Rig(tmp_path, MAX_CONSECUTIVE_LOSSES=2)
    rig.seed(pnl="-0.48", reconciled=T0 - 3000)
    rig.seed(pnl="0.52", reconciled=T0 - 2000)
    rig.seed(pnl="-0.48", reconciled=T0 - 1000)
    assert enter(rig.t).status == "placed"


# ---- manage: cancel

def test_nothing_to_manage_means_no_client_and_no_network(tmp_path):
    rig = Rig(tmp_path, client=False)
    rig.seed(mode="paper", status="paper", reconciled=T0)
    assert rig.t.manage() == {"orders": 0, "cancels": 0, "reconciled": 0}
    assert rig.ex.log == []


def test_an_unfilled_order_is_cancelled_after_the_ttl_and_reconciled(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="btc15.trader")
    rig = Rig(tmp_path)
    rig.ex.honor_expiration = False
    res = enter(rig.t)
    rig.ex.sleep(10)
    assert rig.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 0}
    assert rig.ex.calls("DELETE") == []
    rig.ex.sleep(40)                                                           # past the 45 s TTL
    assert rig.t.manage() == {"orders": 1, "cancels": 1, "reconciled": 1}
    (delete,) = rig.ex.calls("DELETE")
    assert delete.endpoint == "/portfolio/events/orders/" + res.order_id
    assert delete.params == {"market_ticker": TICKER}
    row = rig.order()
    assert row["status"] == "canceled" and row["reconciled_at"] is not None and D(str(row["pnl"])) == 0
    assert rig.ex.balances[2] == 20
    assert rig.t.manage() == {"orders": 0, "cancels": 0, "reconciled": 0}
    assert any("reason=ttl" in m for m in messages(caplog, "cancel"))
    assert any("result=confirmed" in m for m in messages(caplog, "cancel"))
    assert len(messages(caplog, "reconcile")) == 1
    assert not messages(caplog, "result") and not messages(caplog, "totals")
    assert len(rig.ex.calls("DELETE")) == 1, "one cancel is enough; confirming it must not send another"


def test_an_order_that_expired_on_the_exchange_is_reconciled_after_a_harmless_cancel(tmp_path):
    rig = Rig(tmp_path)
    enter(rig.t)
    rig.ex.sleep(46)                                    # Kalshi expires the order on its own
    assert rig.t.manage() == {"orders": 1, "cancels": 1, "reconciled": 1}
    assert len(rig.ex.calls("DELETE")) == 1 and rig.order()["status"] == "canceled"
    assert rig.t.blocked() is None


def test_cancel_reasons():
    rig = tr.Trader(risk.Settings.from_env({}), connect=lambda: None)
    now = datetime.fromtimestamp(T0 + 100, timezone.utc)
    row = {"status": "resting", "expires_at": None, "close_time": tr.iso(now + timedelta(seconds=100)),
           "cancel_requested_at": None}
    assert rig._cancel_reason(row, now + timedelta(seconds=69), None) is None
    assert rig._cancel_reason(row, now + timedelta(seconds=70), None) == "close"       # 30 s before the close
    assert rig._cancel_reason(dict(row, expires_at=tr.iso(now)), now, None) == "ttl"
    assert rig._cancel_reason(row, now, "halted") == "halted"
    pending = dict(row, status="cancel_requested", cancel_requested_at=tr.iso(now))
    assert rig._cancel_reason(pending, now + timedelta(seconds=14), "halted") is None
    assert rig._cancel_reason(pending, now + timedelta(seconds=15), "halted") == "cancel_pending"


@pytest.mark.parametrize("how,reason", [("db_kill", "kill_switch"), ("env_kill", "kill_switch"),
                                        ("halt", "halted"), ("live_off", "live_off")])
def test_every_way_of_stopping_cancels_what_is_resting(tmp_path, caplog, how, reason):
    caplog.set_level(logging.INFO, logger="btc15.trader")
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.sleep(5)                                     # well inside the TTL
    stopped = rig.t
    if how == "db_kill":
        rig.t.kill()
    elif how == "halt":
        rig.t.halt("manual")
    elif how == "env_kill":
        stopped = rig.trader(KILL_SWITCH=1)
    else:
        stopped = rig.trader(live=False)
    assert stopped.manage()["cancels"] == 1
    assert rig.ex.orders[res.order_id]["status"] == "canceled"
    assert any("reason=%s" % reason in m for m in messages(caplog, "cancel"))


def test_manage_fails_closed_when_the_stop_flags_cannot_be_read(tmp_path):
    rig = Rig(tmp_path)
    enter(rig.t)
    rig.ex.sleep(5)
    calls = {"n": 0}
    real = rig.connect

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:                             # the read of the kill switch and halt flags
            raise OSError("database is locked")
        return real()

    rig.connect = flaky
    assert rig.t.manage()["cancels"] == 1
    assert len(rig.ex.calls("DELETE")) == 1


def test_a_cancel_that_loses_the_race_to_a_fill_is_handled(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.honor_expiration = False
    res = enter(rig.t)
    rig.ex.sleep(50)

    def fill_first(method, endpoint):
        if method == "DELETE" and rig.ex.orders[res.order_id]["status"] == "resting":
            rig.ex.fill(res.order_id)

    rig.probe.before = fill_first
    assert rig.t.manage()["cancels"] == 1               # the cancel answered 404: already gone
    row = rig.order()
    assert row["status"] == "filled" and D(str(row["filled"])) == 1 and row["cancel_attempts"] == 1
    assert rig.t.blocked() is None and len(rig.ex.calls("DELETE")) == 1
    rig.t.manage()
    assert rig.order()["status"] == "filled" and len(rig.ex.calls("DELETE")) == 1


def test_a_slow_cancel_confirmation_does_not_trigger_a_second_cancel(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.honor_expiration = False
    rig.ex.cancel_lag_reads = 3
    enter(rig.t)
    rig.ex.sleep(50)
    assert rig.t.manage()["cancels"] == 1
    assert rig.order()["status"] == "cancel_requested"
    for _ in range(2):
        assert rig.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 0}
    assert rig.t.manage()["reconciled"] == 1
    assert len(rig.ex.calls("DELETE")) == 1 and rig.t.blocked() is None


@pytest.mark.parametrize("how", ["ttl", "halt"])
def test_an_overdue_cancel_is_sent_before_a_read_that_fails(tmp_path, how):
    rig = Rig(tmp_path, MAX_API_ERRORS=100)
    rig.ex.honor_expiration = False
    res = enter(rig.t)
    rig.ex.sleep(50 if how == "ttl" else 5)
    if how == "halt":
        rig.t.halt("manual")
    rig.ex.inject("GET", "/portfolio/orders/" + res.order_id, "status", status=503, code="service_unavailable",
                  times=30)
    sent = len(rig.ex.log)
    assert rig.t.manage() == {"orders": 1, "cancels": 1, "reconciled": 0}
    first = rig.ex.log[sent]
    assert (first.method, first.endpoint) == ("DELETE", "/portfolio/events/orders/" + res.order_id)
    assert len(rig.ex.calls("DELETE")) == 1 and rig.ex.orders[res.order_id]["status"] == "canceled"
    assert rig.order()["status"] == "cancel_requested", "the read failed, so nothing confirms the cancel yet"


def test_a_cancel_that_cannot_be_confirmed_is_sent_again_after_the_recheck_wait(tmp_path):
    rig = Rig(tmp_path, MAX_API_ERRORS=100)
    rig.ex.honor_expiration = False
    res = enter(rig.t)
    rig.ex.sleep(50)
    rig.ex.inject("GET", "/portfolio/orders/" + res.order_id, "status", status=503, code="service_unavailable",
                  times=30)
    assert rig.t.manage() == {"orders": 1, "cancels": 1, "reconciled": 0}
    rig.ex.sleep(5)
    assert rig.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 0}
    rig.ex.sleep(11)                                                           # 16 s since the cancel
    assert rig.t.manage() == {"orders": 1, "cancels": 1, "reconciled": 0}
    assert len(rig.ex.calls("DELETE")) == 2 and rig.order()["cancel_attempts"] == 2
    rig.ex.faults.clear()
    rig.ex.sleep(16)
    assert rig.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 1}
    assert rig.order()["status"] == "canceled" and rig.t.blocked() is None


def test_repeated_cancel_failures_halt_trading(tmp_path):
    rig = Rig(tmp_path, MAX_API_ERRORS=100)
    rig.ex.honor_expiration = False
    enter(rig.t)
    rig.ex.sleep(50)
    rig.ex.inject("DELETE", "/portfolio/events/orders", "status", status=503, code="service_unavailable", times=10)
    for attempt in (1, 2):
        rig.t.manage()
        assert rig.t.blocked() is None and rig.order()["cancel_attempts"] == attempt
    rig.t.manage()
    assert rig.halt_text().startswith("cancel_failed") and len(rig.ex.calls("DELETE")) == 3
    rig.ex.faults.clear()
    rig.t.manage()
    row = rig.order()
    assert row["status"] == "canceled" and row["reconciled_at"] is not None, "halted, but still cancelling"


def test_an_unexpected_exception_in_manage_halts_and_does_not_raise(tmp_path):
    rig = Rig(tmp_path)
    enter(rig.t)
    rig.ex.sleep(5)

    def explode(method, endpoint):
        if endpoint.startswith("/portfolio/orders/"):
            raise RuntimeError("boom")

    rig.probe.before = explode
    assert rig.t.manage()["orders"] == 1
    assert rig.halt_text().startswith("unexpected_RuntimeError")
    rig.probe.before = None
    assert rig.t.manage()["cancels"] == 1, "halted, so the resting order is cancelled on the next cycle"


def test_an_order_changed_on_the_exchange_halts_and_cancels(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.orders[res.order_id]["yes_price_dollars"] = "0.4900"
    rig.ex.sleep(5)
    rig.t.manage()
    assert rig.halt_text().startswith("order_mismatch") and "price" in rig.halt_text()
    assert rig.ex.orders[res.order_id]["status"] == "canceled"


# ---- manage: fills, settlement, reconcile

@pytest.mark.parametrize("direction,limit,result,fee,payout,pnl", [
    ("UP", 48, "yes", "0", 1, "0.52"), ("UP", 48, "no", "0", 0, "-0.48"),
    ("DOWN", 46, "no", "0", 1, "0.54"), ("DOWN", 46, "yes", "0", 0, "-0.46"),
    ("UP", 48, "yes", "0.02", 1, "0.50")],
    ids=["up_wins", "up_loses", "down_wins", "down_loses", "fee_is_counted"])
def test_a_filled_order_is_settled_and_reconciled_against_the_balance(tmp_path, caplog, direction, limit, result,
                                                                      fee, payout, pnl):
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path)
    res = enter(rig.t, direction=direction, limit=limit)
    rig.ex.fill(res.order_id, fee=fee)
    rig.ex.sleep(5)
    assert rig.t.manage()["reconciled"] == 0 and rig.order()["status"] == "filled"
    rig.ex.sleep(900)                                                          # the market closes
    rig.ex.determine(TICKER, result)
    assert rig.t.manage()["reconciled"] == 0, "a result without the payout would look like a balance mismatch"
    rig.ex.finalize(TICKER)
    assert rig.t.manage() == {"orders": 1, "cancels": 0, "reconciled": 1}
    row = rig.order()
    assert row["result"] == result and D(str(row["payout"])) == payout and D(str(row["pnl"])) == D(pnl)
    assert D(str(row["cost"])) == D(limit) / 100 and D(str(row["fees"])) == D(fee)
    assert D(str(row["filled"])) == 1 and row["reconciled_at"] is not None and row["error"] is None
    (fill,) = rig.sql("SELECT * FROM trader_fills")
    assert fill["outcome"] == ("yes" if direction == "UP" else "no")
    assert D(str(fill["price"])) == D(limit) / 100 and D(str(fill["fee"])) == D(fee)
    assert rig.ex.balances[2] == 20 + D(pnl)
    assert rig.t.blocked() is None
    assert any("pnl=%s" % D(pnl) in m for m in messages(caplog, "reconcile"))
    [trade_result] = messages(caplog, "result")
    assert ("ticker=%s | mode=live | side=%s | price=%sc | filled=1" % (TICKER, direction, limit)) in trade_result
    assert "outcome=%s" % ("WIN" if payout else "LOSS") in trade_result
    assert "pnl=%s$%.2f" % ("+" if D(pnl) >= 0 else "-", abs(D(pnl))) in trade_result
    assert "fees=$%.2f" % D(fee) in trade_result
    totals = messages(caplog, "totals")[0]
    assert "All-time | 1 trades | W/L %d/%d (%s)" % (
        payout, 1 - payout, "100.0%" if payout else "0.0%") in totals
    assert caplog.records.index(next(r for r in caplog.records if r.getMessage() == totals)) == (
        caplog.records.index(next(r for r in caplog.records if r.getMessage() == trade_result)) + 1)
    rig.t.manage()
    assert len(messages(caplog, "result")) == 1
    assert KEY_ID not in caplog.text
    assert "".join(pem(ed_key()).splitlines()[1:-1])[:20] not in caplog.text
    for req in rig.ex.log:
        signature = req.headers.get("KALSHI-ACCESS-SIGNATURE")
        assert signature is None or signature not in caplog.text


def test_totals_exclude_unfilled_paper_and_unreconciled_and_disclose_incomplete(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    rig.seed(pnl="0.50", reconciled=T0)
    rig.seed(pnl="-0.48", reconciled=T0)
    rig.seed(pnl="3.00", mode="paper", reconciled=T0)
    rig.seed(pnl="2.00", filled=0, reconciled=T0)
    rig.seed(pnl="1.00", reconciled=None)
    rig.seed(pnl=None, reconciled=T0)
    rig.sql("UPDATE trader_orders SET result = ?, fees = ? WHERE client_order_id = ?", ("yes", "0.02", "seed-1"))
    rig.sql("UPDATE trader_orders SET result = ?, fees = ? WHERE client_order_id = ?", ("no", "0.01", "seed-2"))
    rig.t.log_totals()
    assert messages(caplog, "totals")[0] == (
        "trade totals | All-time | 2 trades | W/L 1/1 (50.0%) | P&L +$0.02 | 4 contracts filled | 1 incomplete")


def test_contract_totals_include_fractional_and_incomplete_live_fills(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    for filled in (1, 2, 3, 4, 5, 5, "1.5", 6):
        rig.seed(filled=filled, reconciled=T0)
    rig.seed(filled=0, status="canceled", reconciled=T0)
    rig.seed(filled=5, mode="paper", reconciled=T0)
    rig.seed(filled=5, reconciled=None)
    rig.t.log_totals()
    assert "32.5 contracts filled | 8 incomplete" in messages(caplog, "totals")[0]


def test_totals_split_legacy_late_orders_without_guessing(tmp_path, caplog):
    rig = Rig(tmp_path)
    for i, (kind, rule) in enumerate((("opening", None), ("late", "leader"), ("late70", None),
                                     ("late", "sniper"), ("late", None)), 1):
        rig.seed(filled=i, pnl=str(i), reconciled=T0)
        rig.sql("UPDATE trader_orders SET entry_kind = ?, late_rule = ?, fees = 0, result = 'yes' "
                "WHERE client_order_id = ?", (kind, rule, f"seed-{i}"))
    with caplog.at_level(logging.INFO):
        rig.t.log_totals()
    assert messages(caplog, "totals") == [
        f"trade totals | {label} | {count} trades | W/L {count}/0 (100.0%) | P&L +${pnl}.00 | {pnl} contracts filled"
        for label, count, pnl in [("All-time", 5, 15), ("Early", 1, 1), ("Late 80", 1, 2), ("Late 70", 1, 3),
                                  ("Sniper", 1, 4), ("Late 80/sniper (pre-split)", 1, 5)]
    ] + ["trade totals | Today | net +$15.00 | limit off | since Dec 23 9:00 PM PST"]


def test_totals_read_failure_does_not_change_reconciliation(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")

    def broken():
        raise RuntimeError("no summary")

    monkeypatch.setattr(rig.t, "log_totals", broken)
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["reconciled_at"] is not None
    assert rig.t.blocked() is None
    assert len(messages(caplog, "result")) == 1
    assert "trade error | result logging failed" in caplog.text


def test_totals_do_not_create_trader_tables(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    path = str(tmp_path / "empty.db")
    sqlite3.connect(path).close()
    instance = tr.Trader(risk.Settings.from_env({"LIVE": "0"}), connect=lambda: sqlite3.connect(path))
    instance.log_totals()
    assert "trade totals | unavailable | OperationalError" in caplog.text
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_a_partial_fill_that_is_then_cancelled_settles_only_what_filled(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=3)
    rig.ex.honor_expiration = False
    res = enter(rig.t)
    rig.ex.fill(res.order_id, 1)
    rig.ex.sleep(5)
    rig.t.manage()
    row = rig.order()
    assert row["status"] == "partial" and D(str(row["filled"])) == 1
    rig.ex.sleep(45)
    assert rig.t.manage()["cancels"] == 1
    rig.t.manage()
    row = rig.order()
    assert row["status"] == "canceled" and D(str(row["filled"])) == 1 and row["reconciled_at"] is None
    rig.ex.sleep(900)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert (D(str(row["cost"])), D(str(row["payout"])), D(str(row["pnl"]))) == (D("0.48"), D(1), D("0.52"))
    assert rig.t.blocked() is None


@pytest.mark.parametrize("fill_count,result,expected_pnl,expected_outcome", [
    (2, "yes", "1.02", "WIN"), (5, "no", "-2.42", "LOSS"),
])
def test_sized_live_order_result_and_totals_use_actual_fills(tmp_path, caplog, fill_count, result,
                                                              expected_pnl, expected_outcome):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    placed = rig.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=5)
    assert placed.status == "placed" and rig.order()["contracts"] == 5
    rig.ex.fill(placed.order_id, fill_count, fee="0.02")
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, result)
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert D(str(row["filled"])) == fill_count and D(str(row["pnl"])) == D(expected_pnl)
    [line] = messages(caplog, "result")
    assert "price=48c" in line and "filled=%s" % fill_count in line
    assert "outcome=%s" % expected_outcome in line
    assert "pnl=%s$%.2f" % ("+" if D(expected_pnl) >= 0 else "-", abs(D(expected_pnl))) in line
    totals = messages(caplog, "totals")[0]
    assert "All-time | 1 trades" in totals
    assert "%d contracts filled" % fill_count in totals
    assert "sizes" not in totals
    assert rig.t.blocked() is None


@pytest.mark.parametrize("difference,halted", [("0.10", False), ("0.11", True)])
def test_five_contract_reconciliation_uses_order_size_for_balance_tolerance(tmp_path, difference, halted):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=5)
    placed = rig.t.enter(TICKER, "UP", 48, 2, 1, 47, 49, contracts=5)
    rig.ex.fill(placed.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    rig.ex.balances[2] += D(difference)
    first = rig.t.manage()
    if halted:
        assert first["reconciled"] == 0
        rig.ex.sleep(121)
        assert rig.t.manage()["reconciled"] == 1
        assert rig.t.blocked() == "halted" and rig.order()["error"] == "balance_mismatch"
    else:
        assert first["reconciled"] == 1
        assert rig.t.blocked() is None and rig.order()["error"] is None


def test_a_balance_that_does_not_match_halts_after_the_grace_period(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    rig.ex.balances[2] += 5
    assert rig.t.manage()["reconciled"] == 0 and rig.t.blocked() is None
    assert rig.t.manage()["reconciled"] == 0, "still inside the 120 s grace period"
    rig.ex.sleep(121)
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert row["error"] == "balance_mismatch" and D(str(row["pnl"])) == D("0.52")
    assert rig.t.blocked() == "halted" and rig.halt_text().startswith("balance_mismatch")


def test_a_small_balance_difference_within_tolerance_is_fine(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    rig.ex.balances[2] += D("0.03")
    assert rig.t.manage()["reconciled"] == 1 and rig.t.blocked() is None


def test_fills_that_do_not_add_up_halt_after_the_grace_period(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.fills.clear()
    rig.ex.sleep(5)
    assert rig.t.manage()["reconciled"] == 0 and rig.t.blocked() is None
    rig.ex.sleep(121)
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert row["error"] == "fills_mismatch" and row["pnl"] is None
    assert rig.halt_text().startswith("fills_mismatch")


def test_a_different_kind_of_mismatch_starts_its_own_grace_period(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    rig.ex.balances[2] += 5
    rig.t.manage()
    first = rig.order()
    assert first["mismatch_kind"] == "balance_mismatch" and first["mismatch_since"] is not None
    rig.ex.sleep(100)
    rig.ex.fills.clear()                                # now the fills do not add up either
    rig.t.manage()
    second = rig.order()
    assert second["mismatch_kind"] == "fills_mismatch" and second["mismatch_since"] != first["mismatch_since"]
    rig.ex.sleep(30)                                    # 130 s after the balance mismatch began, 30 s after this
    assert rig.t.manage()["reconciled"] == 0 and rig.t.blocked() is None
    rig.ex.sleep(100)
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] == "fills_mismatch" and rig.halt_text().startswith("fills_mismatch")


def test_a_check_that_passes_again_clears_its_clock(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(5)
    fills = list(rig.ex.fills)
    rig.ex.fills.clear()
    rig.t.manage()
    assert rig.order()["mismatch_kind"] == "fills_mismatch"
    rig.ex.sleep(60)
    rig.ex.fills.extend(fills)                          # the fills show up after all
    rig.t.manage()
    row = rig.order()
    assert row["mismatch_since"] is None and row["mismatch_kind"] is None and row["reconciled_at"] is None
    rig.ex.sleep(40)
    rig.ex.fills.clear()                                # and vanish again: a new mismatch, a new clock
    rig.t.manage()
    assert rig.order()["mismatch_kind"] == "fills_mismatch"
    rig.ex.sleep(30)                                    # 130 s after the first mismatch began, 30 s after this
    assert rig.t.manage()["reconciled"] == 0 and rig.t.blocked() is None
    rig.ex.sleep(100)
    assert rig.t.manage()["reconciled"] == 1 and rig.order()["error"] == "fills_mismatch"


def test_a_finished_order_keeps_no_mismatch_clock(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    rig.ex.balances[2] += 5
    rig.t.manage()
    assert rig.order()["mismatch_kind"] == "balance_mismatch"
    rig.ex.sleep(121)
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert row["error"] == "balance_mismatch" and row["mismatch_since"] is None and row["mismatch_kind"] is None


def test_legacy_unique_ticker_is_migrated_without_losing_orders(tmp_path):
    rig = Rig(tmp_path)
    legacy = tr.SCHEMA[0].split(",\n        mismatch_kind TEXT", 1)[0].replace(
        "ticker TEXT NOT NULL,", "ticker TEXT NOT NULL UNIQUE,") + "\n    )"
    assert "mismatch_kind" not in legacy
    rig.sql("DROP TABLE trader_orders")
    rig.sql(legacy)
    rig.sql("CREATE UNIQUE INDEX trader_one_open_live ON trader_orders (mode) "
            "WHERE mode = 'live' AND reconciled_at IS NULL")
    rig.seed()
    for _ in range(3):                                  # every later start finds the column and changes nothing
        with rig.trader()._db():
            pass
    assert rig.sql("SELECT client_order_id, mismatch_kind, entry_kind FROM trader_orders") == [
        {"client_order_id": "seed-1", "mismatch_kind": None, "entry_kind": "opening"}]
    with rig.trader()._db() as db:
        db.run("UPDATE trader_orders SET ticker = %s", (TICKER,))
    rig.ex.sleep(T0 + 840 - rig.ex.now)
    assert late_order(rig).status == "placed"
    assert len(rig.sql("SELECT * FROM trader_orders WHERE ticker = ?", (TICKER,))) == 2


def test_a_fill_from_another_order_halts_at_once(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    own = rig.ex.fills[0]["fill_id"]
    rig.ex.fills.append(dict(rig.ex.fills[0], fill_id="fill-by-hand", order_id="order-by-hand"))
    rig.ex.sleep(5)
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] == "unknown_fill" and rig.halt_text().startswith("unknown_fill")
    assert [f["fill_id"] for f in rig.sql("SELECT fill_id FROM trader_fills")] == [own]


def test_a_fill_on_another_market_since_the_order_was_created_halts_at_once(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    own = rig.ex.fills[0]["fill_id"]
    rig.ex.fills.append(dict(rig.ex.fills[0], fill_id="fill-by-hand", order_id="order-by-hand", ticker=NEXT_TICKER))
    rig.ex.sleep(5)
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] == "unknown_fill"
    assert rig.halt_text().startswith("unknown_fill") and "order-by-hand on %s" % NEXT_TICKER in rig.halt_text()
    assert [f["fill_id"] for f in rig.sql("SELECT fill_id FROM trader_fills")] == [own]


def test_reconcile_asks_for_every_fill_since_just_before_the_order_was_created(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(5)
    rig.t.manage()
    calls = rig.ex.calls("GET", "/portfolio/fills")
    assert calls, "reconcile must read the fills"
    created = int(tr.parse_time(rig.order()["created_at"]).timestamp())
    for call in calls:
        assert call.params["min_ts"] == created - 15, "the 10 s clock-skew limit plus 5 s"
        assert not call.params.get("ticker") and not call.params.get("order_id")


@pytest.mark.parametrize("seconds_before,error", [(60, None), (10, "unknown_fill")],
                         ids=["older_than_the_window", "just_before_the_order"])
def test_only_fills_from_around_the_orders_lifetime_count_as_foreign(tmp_path, seconds_before, error):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    created = tr.parse_time(rig.order()["created_at"]).timestamp()
    rig.ex.fills.append(dict(rig.ex.fills[0], fill_id="fill-by-hand", order_id="order-by-hand", ticker=NEXT_TICKER,
                             created_time=zulu(created - seconds_before)))
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] == error and (rig.t.blocked() == "halted") == (error is not None)


@pytest.mark.parametrize("offset", [9.0, -9.0], ids=["clock_ahead", "clock_behind"])
def test_a_clock_a_few_seconds_off_does_not_hide_the_orders_own_fills(tmp_path, offset):
    rig = Rig(tmp_path)
    rig.ex.local_offset = offset
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] is None and rig.t.blocked() is None


def test_an_order_that_is_never_paid_out_halts_but_stays_open(tmp_path):
    rig = Rig(tmp_path)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(1350)                                  # 550 s after the close
    rig.t.manage()
    assert rig.t.blocked() is None
    rig.ex.sleep(100)
    rig.t.manage()
    assert rig.halt_text().startswith("settlement_overdue") and rig.order()["reconciled_at"] is None
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    assert rig.t.blocked() == "halted", "the halt stays until an operator resumes"


# ---- the bot.hand_to_trader adapter

def dt(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def decision(**over):
    """The dict bot.hand_to_trader receives: Decimal dollar prices, aware datetimes, spot_age_s as a float."""
    d = {"ticker": TICKER, "decision": "UP", "reason": "score 3.2", "decided_at": dt(T0 + 100),
         "open_time": dt(T0), "close_time": dt(T0 + 900), "yes_bid": D("0.47"), "yes_ask": D("0.49"),
         "yes_bid_size": D("150.00"), "yes_ask_size": D("120.00"), "spread": D("0.02"), "book_at": dt(T0 + 99),
         "spot": D("87012.34"), "spot_time": dt(T0 + 98), "spot_age_s": 2.0, "strike": D("87000.50"),
         "seconds_since_open": 100}
    d.update(over)
    return d


@pytest.mark.parametrize("direction,bid,ask,buffer,expected,side,wire", [
    ("UP", "0.63", "0.64", 0, 64, "bid", "0.6400"),
    ("UP", "0.63", "0.64", 2, 66, "bid", "0.6600"),
    ("UP", "0.68", "0.69", 2, 70, "bid", "0.7000"),
    ("DOWN", "0.36", "0.37", 2, 66, "ask", "0.3400"),
    ("DOWN", "0.31", "0.32", 2, 70, "ask", "0.3000"),
])
def test_buffered_limit_uses_eligible_ask_and_cap(tmp_path, caplog, direction, bid, ask, buffer, expected, side, wire):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, MAX_ENTRY_CENTS=70, ENTRY_BUFFER_CENTS=buffer)
    rig.ex.set_book(TICKER, [(bid, "20")], [(str(D(1) - D(ask)), "20")])
    out = rig.t.enter_decision(decision(decision=direction, yes_bid=D(bid), yes_ask=D(ask)))
    assert out.status == "placed"
    [create] = rig.ex.creates()
    assert (create.body["side"], create.body["price"]) == (side, wire)
    assert create.body["client_order_id"] == "b15:%s:%s" % (TICKER, "yes" if direction == "UP" else "no")
    assert create.body["expiration_time"] == int(rig.ex.now + 45)
    assert rig.order()["price_cents"] == expected
    observed = int(D(ask) * 100) if direction == "UP" else 100 - int(D(bid) * 100)
    assert any("observed_ask_cents=%d | price_cents=%d" % (observed, expected) in line
               for line in messages(caplog, "order"))


@pytest.mark.parametrize("direction,bid,ask", [
    ("UP", "0.38", "0.39"), ("UP", "0.70", "0.71"),
    ("DOWN", "0.61", "0.62"), ("DOWN", "0.29", "0.30"),
])
def test_buffer_does_not_make_an_out_of_band_ask_eligible(tmp_path, direction, bid, ask):
    rig = Rig(tmp_path, MAX_ENTRY_CENTS=70, ENTRY_BUFFER_CENTS=2)
    out = rig.t.enter_decision(decision(decision=direction, yes_bid=D(bid), yes_ask=D(ask)))
    assert (out.status, out.reason) == ("skipped", "price_out_of_band")
    assert not rig.ex.creates()


def test_buffered_affordability_reserves_at_the_limit(tmp_path):
    rig = Rig(tmp_path, ENTRY_BUFFER_CENTS=2, CONTRACTS_PER_MARKET=2)
    rig.ex.balances[2] = D("1.00")
    assert enter(rig.t, limit=48).status == "placed"
    assert rig.ex.creates()[0].body["count"] == "1.00"
    assert rig.order()["price_cents"] == 50


def test_paper_entry_records_buffered_limit(tmp_path):
    rig = Rig(tmp_path, live=False, client=False, ENTRY_BUFFER_CENTS=2)
    assert rig.t.enter_decision(decision()).status == "paper"
    assert rig.order()["price_cents"] == 51


@pytest.mark.parametrize("direction,bid,ask", [
    ("UP", "0.47", "0.49"), ("DOWN", "0.47", "0.49"),
])
def test_buffered_reconciliation_uses_actual_better_fill_price(tmp_path, direction, bid, ask):
    rig = Rig(tmp_path, ENTRY_BUFFER_CENTS=2)
    rig.ex.set_book(TICKER, [(bid, "20")], [(str(D(1) - D(ask)), "20")])
    out = rig.t.enter_decision(decision(decision=direction, yes_bid=D(bid), yes_ask=D(ask)))
    assert out.status == "placed" and rig.order()["status"] == "filled"
    fill = rig.ex.fills[0]
    observed = D(ask) if direction == "UP" else D(1) - D(bid)
    fill["yes_price_dollars"] = str(observed if direction == "UP" else D(1) - observed)
    fill["no_price_dollars"] = str(D(1) - observed if direction == "UP" else observed)
    rig.ex.balances[2] += D("0.02")
    fee = D(fill["fee_cost"])
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes" if direction == "UP" else "no")
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert D(str(row["cost"])) == observed
    assert D(str(row["fees"])) == fee
    assert D(str(row["pnl"])) == D(1) - observed - fee
    assert row["error"] is None and rig.t.blocked() is None


@pytest.mark.parametrize("direction,yes_bid,yes_ask,side,wire_price", [
    ("UP", "0.56", "0.58", "bid", "0.5800"),
    ("DOWN", "0.42", "0.44", "ask", "0.4200"),
])
def test_down_taker_fills_at_chosen_side_ask_and_reconciles_fee(
        tmp_path, caplog, direction, yes_bid, yes_ask, side, wire_price):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=1)
    rig.ex.set_book(TICKER, [(yes_bid, "20")], [(str(D(1) - D(yes_ask)), "20")])
    out = rig.t.enter_decision(decision(decision=direction, yes_bid=D(yes_bid), yes_ask=D(yes_ask),
                                        contracts=3))
    assert out.status == "placed" and out.entry == "taker" and out.cap == 60
    [create] = rig.ex.creates()
    assert (create.body["side"], create.body["price"], create.body["count"], create.body["post_only"]) == (
        side, wire_price, "1.00", False)
    assert create.body["time_in_force"] == "good_till_canceled"
    assert create.body["self_trade_prevention_type"] == "taker_at_cross"
    assert create.body["expiration_time"] and rig.order()["status"] == "filled"
    assert rig.ex.fills[0]["is_taker"] is True
    assert "entry=taker | cap=60" in caplog.text
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes" if direction == "UP" else "no")
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert D(str(row["fees"])) == D("0.02") and D(str(row["pnl"])) == D("0.40")
    assert rig.t.blocked() is None


@pytest.mark.parametrize("direction,bid,ask,expected,price", [
    ("UP", "0.58", "0.60", "paper", 60),
    ("UP", "0.59", "0.61", "skipped", None),
    ("DOWN", "0.40", "0.42", "paper", 60),
    ("DOWN", "0.39", "0.41", "skipped", None),
])
def test_every_entry_uses_the_standard_band_and_a_taker_limit(tmp_path, direction, bid, ask, expected, price):
    rig = Rig(tmp_path, live=False, client=False)
    result = rig.t.enter_decision(decision(decision=direction, yes_bid=D(bid), yes_ask=D(ask)))
    assert result.status == expected
    if expected == "paper":
        order = rig.order()
        assert order["price_cents"] == price
    else:
        assert result.reason == "price_out_of_band"
        assert not rig.sql("SELECT * FROM trader_orders")


@pytest.mark.parametrize("direction,bid,ask,outcome,price,band_reason", [
    ("DOWN", "0.39", "0.40", "no", 61, "above_cap"),
    ("UP", "0.60", "0.61", "yes", 61, "above_cap"),
    ("UP", "0.38", "0.39", "yes", 39, "below_min"),
    ("DOWN", "0.61", "0.62", "no", 39, "below_min"),
    ("UP", "0.58", "0.59", "yes", 59, "in_band"),
    ("DOWN", "0.41", "0.42", "no", 59, "in_band"),
    ("UP", "0.58", "0.60", "yes", 60, "in_band"),
    ("DOWN", "0.40", "0.42", "no", 60, "in_band"),
])
def test_price_band_skip_logs_the_checked_price_and_quotes(
        tmp_path, caplog, direction, bid, ask, outcome, price, band_reason):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, live=False, client=False)
    result = rig.t.enter_decision(decision(decision=direction, yes_bid=D(bid), yes_ask=D(ask)))
    expected_status = "skipped" if band_reason in ("below_min", "above_cap") else "paper"
    assert result.status == expected_status
    if expected_status == "paper":
        assert not any(r.getMessage().startswith("trade skip |") for r in caplog.records)
    else:
        [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("trade skip |")]
        assert line == (f"trade skip | ticker={TICKER} | reason=price_out_of_band | mode=paper | outcome={outcome}"
                        f" | entry=taker | price_cents={price} | yes_bid_cents={int(D(bid) * 100)}"
                        f" | yes_ask_cents={int((D(ask) * 100).to_integral_value(rounding='ROUND_CEILING'))}"
                        f" | min_cents=40 | cap_cents=60 | band_reason={band_reason}")
        assert not rig.sql("SELECT * FROM trader_orders")


def test_repeated_out_of_band_skips_log_each_checked_price(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    rig = Rig(tmp_path, live=False, client=False)
    for bid, ask in (("0.34", "0.35"), ("0.33", "0.34")):
        result = rig.t.enter_decision(decision(decision="DOWN", yes_bid=D(bid), yes_ask=D(ask)))
        assert result.reason == "price_out_of_band"
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("trade skip |")]
    assert len(lines) == 2 and "price_cents=66" in lines[0] and "price_cents=67" in lines[1]


def test_legacy_strong_settings_are_ignored_and_every_order_is_taker(tmp_path):
    rig = Rig(tmp_path, STRONG_TAKER="invalid", MAX_ENTRY_CENTS_STRONG="invalid")
    rig.ex.set_book(TICKER, [("0.57", "20")], [("0.41", "20")])
    result = rig.t.enter_decision(decision(yes_bid=D("0.57"), yes_ask=D("0.59")))
    assert result.status == "placed" and (result.entry, result.cap) == ("taker", 60)
    [create] = rig.ex.creates()
    assert create.body["post_only"] is False and create.body["price"] == "0.5900"
    assert rig.order()["status"] == "filled"


@pytest.mark.parametrize("balance,expected", [
    ("0.59", 0), ("0.60", 1), ("1.19", 1), ("1.20", 2), ("1.80", 3),
])
def test_taker_affordability_reserves_fee_before_sizing(tmp_path, balance, expected):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=3)
    rig.ex.balances = {0: D(0), 2: D(balance)}
    rig.ex.set_book(TICKER, [("0.56", "20")], [("0.42", "20")])
    result = rig.t.enter_decision(decision(contracts=3, yes_bid=D("0.56"), yes_ask=D("0.58")))
    if expected:
        assert result.status == "placed" and rig.order()["contracts"] == expected
    else:
        assert (result.status, result.reason) == ("halted", "insufficient_funds")
        assert not rig.ex.creates()


def test_partial_taker_fill_cancels_remainder_then_reconciles_actual_fill(tmp_path):
    rig = Rig(tmp_path, CONTRACTS_PER_MARKET=3)
    rig.ex.set_book(TICKER, [("0.56", "20")], [("0.42", "1")])
    out = rig.t.enter_decision(decision(contracts=3, yes_bid=D("0.56"), yes_ask=D("0.58")))
    assert out.status == "placed" and rig.order()["filled"] == 1
    assert rig.ex.orders[out.order_id]["remaining_count_fp"] == "2.00"
    rig.ex.sleep(46)
    assert rig.t.manage()["cancels"] == 1
    rig.ex.sleep(860)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert (row["filled"], D(str(row["fees"])), D(str(row["pnl"]))) == (1, D("0.02"), D("0.40"))
    assert rig.t.blocked() is None


@pytest.mark.parametrize("over,reason", [
    (dict(spot_age_s=20), "spot_stale"),
    (dict(book_at=dt(T0 + 90)), "quote_stale"),
    (dict(yes_bid=D("0.60"), yes_ask=D("0.63")), "spread_too_wide"),
    (dict(close_time=dt(T0 + 150)), "too_close_to_close"),
    (dict(yes_bid=None), "no_quote"),
])
def test_taker_entries_preserve_entry_guards(tmp_path, over, reason):
    rig = Rig(tmp_path, live=False, client=False)
    out = rig.t.enter_decision(decision(**over))
    assert (out.status, out.reason, out.entry, out.cap) == ("skipped", reason, "taker", 60)
    assert not rig.sql("SELECT * FROM trader_orders")


def test_up_and_down_decisions_buy_at_the_selected_side_ask(tmp_path):
    rig = Rig(tmp_path, live=False, client=False)
    up = rig.t.enter_decision(decision())
    assert (up.status, up.mode, up.client_order_id) == ("paper", "paper", "b15:%s:yes" % TICKER)
    row = rig.order()
    assert (row["direction"], row["outcome"], row["book_side"], row["price_cents"], row["yes_price_cents"],
            row["close_time"]) == ("UP", "yes", "bid", 49, 49, at(T0 + 900))
    down = rig.t.enter_decision(decision(ticker=NEXT_TICKER, decision=" down "))
    assert (down.status, down.client_order_id) == ("paper", "b15:%s:no" % NEXT_TICKER)
    row = rig.order(NEXT_TICKER)
    assert (row["direction"], row["outcome"], row["book_side"], row["price_cents"], row["yes_price_cents"]) == (
        "DOWN", "no", "ask", 53, 47), "NO is bought at 100 minus the YES bid"


@pytest.mark.parametrize("direction,outcome,side,price,no_price,balance", [
    ("UP", "yes", "bid", "0.4900", "0.5100", "19.49"), ("DOWN", "no", "ask", "0.4700", "0.5300", "19.45")])
def test_a_live_decision_reaches_the_exchange_as_the_right_side_and_price(tmp_path, direction, outcome, side,
                                                                          price, no_price, balance):
    rig = Rig(tmp_path)
    res = rig.t.enter_decision(decision(decision=direction))
    assert res.status == "placed"
    (create,) = rig.ex.creates()
    assert (create.body["side"], create.body["price"], create.body["count"]) == (side, price, "1.00")
    order = rig.ex.orders[res.order_id]
    assert (order["outcome_side"], order["yes_price_dollars"], order["no_price_dollars"]) == (outcome, price, no_price)
    assert rig.ex.balances[2] == D(balance), "the cost of the contract bought is what is at risk"


def test_a_stay_decision_is_skipped_without_a_trace(tmp_path):
    rig = Rig(tmp_path, live=False, client=False)
    res = rig.t.enter_decision(decision(decision="STAY"))
    assert (res.status, res.reason, res.accepted) == ("skipped", "stay", False)
    assert rig.sql("SELECT * FROM trader_orders") == []


@pytest.mark.parametrize("over,reason", [
    (dict(decision="SIDEWAYS"), "bad_direction"), (dict(decision=None), "bad_direction"),
    (dict(yes_bid=None), "no_quote"), (dict(yes_ask=None), "no_quote"),
    (dict(yes_bid=None, yes_ask=None), "no_quote"),
    (dict(yes_bid=47, yes_ask=49), "bad_price"), (dict(yes_bid=D("0")), "bad_price"),
    (dict(yes_ask=D("1")), "bad_price"), (dict(yes_bid=D("NaN")), "bad_price"), (dict(yes_bid="abc"), "bad_price"),
    (dict(yes_bid=True), "bad_price"), (dict(yes_bid=D("0.49"), yes_ask=D("0.47")), "crossed_book"),
    (dict(yes_bid=D("0.45")), "spread_too_wide"), (dict(yes_bid=D("0.69"), yes_ask=D("0.70")), "price_out_of_band"),
    (dict(book_at=None), "quote_age_unknown"), (dict(decided_at=None), "quote_age_unknown"),
    (dict(book_at=dt(T0 + 101)), "quote_age_unknown"), (dict(book_at=dt(T0 + 94)), "quote_stale"),
    (dict(spot_age_s=None), "spot_age_unknown"), (dict(spot_age_s="2"), "spot_age_unknown"),
    (dict(spot_age_s=True), "spot_age_unknown"), (dict(spot_age_s=16.0), "spot_stale"),
    (dict(ticker="KXETH15M-26DEC241145-45"), "wrong_series"), (dict(ticker=None), "wrong_series"),
    (dict(close_time=dt(T0 + 159)), "too_close_to_close")])
def test_a_decision_with_a_missing_or_unusable_field_is_skipped_and_nothing_is_recorded(tmp_path, over, reason):
    rig = Rig(tmp_path, live=False, client=False)
    res = rig.t.enter_decision(decision(**over))
    assert (res.status, res.reason, res.accepted) == ("skipped", reason, False)
    assert rig.sql("SELECT * FROM trader_orders") == []


def test_sub_cent_prices_are_rounded_so_the_order_is_never_more_aggressive_than_the_book(tmp_path):
    rig = Rig(tmp_path, live=False, client=False)
    # The YES ask rounds up to a whole cent and is the UP taker price.
    assert rig.t.enter_decision(decision(yes_bid=D("0.4799"), yes_ask=D("0.4801"))).status == "paper"
    assert rig.order()["price_cents"] == 49
    assert rig.t.enter_decision(decision(ticker=NEXT_TICKER, decision="DOWN", yes_bid=D("0.4799"),
                                         yes_ask=D("0.4801"))).status == "paper"
    assert rig.order(NEXT_TICKER)["price_cents"] == 53
    # 0.57 is not exact as a float; it must still mean 57 cents, not 56
    assert rig.t.enter_decision(decision(ticker="KXBTC15M-OTHER", yes_bid=0.57, yes_ask=0.59)).status == "paper"
    assert rig.order("KXBTC15M-OTHER")["price_cents"] == 59


def test_other_number_and_time_types_are_accepted(tmp_path):
    rig = Rig(tmp_path, live=False, client=False)
    res = rig.t.enter_decision(decision(spot_age_s=D("2.000"), book_at=at(T0 + 99), decided_at=T0 + 100,
                                        close_time=at(T0 + 900), yes_bid="0.47", yes_ask="0.49"))
    assert res.status == "paper" and rig.order()["price_cents"] == 49


def test_enter_decision_never_raises(tmp_path, monkeypatch):
    rig = Rig(tmp_path, live=False, client=False)
    for junk in (None, [], "UP", 42):
        res = rig.t.enter_decision(junk)
        assert (res.status, res.reason) == ("skipped", "bad_decision")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(tr.Trader, "enter", boom)
    res = rig.t.enter_decision(decision())
    assert (res.status, res.reason, res.ticker, res.accepted) == ("error", "RuntimeError", TICKER, False)


def test_the_module_level_decision_entry_point_reads_its_settings_from_the_environment(tmp_path, monkeypatch):
    clean_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(requests.Session, "request", refuse_dns)
    in_ten_minutes = datetime.now(timezone.utc) + timedelta(minutes=10)    # this one runs on the real clock
    res = tr.enter_decision(decision(close_time=in_ten_minutes))
    assert (res.status, res.mode) == ("paper", "paper")
    assert tr.enter_decision(decision(close_time=in_ten_minutes)).reason == "already_attempted"
    assert tr.enter_decision(None).reason == "bad_decision"
    monkeypatch.setattr(tr, "_default", None)
    monkeypatch.setenv("LIVE", "maybe")
    res = tr.enter_decision(decision(ticker=NEXT_TICKER))
    assert (res.status, res.reason, res.ticker) == ("error", "bad_settings", NEXT_TICKER)
    assert tr.enter_decision(None).reason == "bad_settings"


@pytest.mark.skipif(not PG_URL, reason="needs PostgreSQL: set TEST_DATABASE_URL")
def test_the_production_connection_has_a_statement_timeout(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    conn = tr._default_connect()
    try:
        cur = conn.cursor()
        cur.execute("SHOW statement_timeout")
        assert cur.fetchone()[0] == "%ds" % (tr.STATEMENT_TIMEOUT_MS // 1000)
    finally:
        conn.close()


# ---- operating it

def test_resume_clears_the_halt_and_restarts_the_loss_count(tmp_path):
    rig = Rig(tmp_path)
    rig.t.halt("manual", "test")
    assert enter(rig.t).status == "halted"
    rig.t.resume()
    assert rig.halt_text() == ""
    assert rig.sql("SELECT value FROM trader_state WHERE name = 'loss_reset_at'")[0]["value"] == at(T0 + 100)
    assert enter(rig.t).status == "placed"


def test_status_reports_the_state_without_secrets(tmp_path):
    rig = Rig(tmp_path)
    enter(rig.t)
    s = rig.t.status()
    assert (s["mode"], s["halt"], s["kill_switch_db"], s["kill_switch_env"]) == ("live", None, False, False)
    assert [o["ticker"] for o in s["open_orders"]] == [TICKER] and s["recent"][0]["status"] == "resting"
    assert (s["settings"]["contracts"], s["settings"]["live"], s["pnl_today_live"]) == (1, True, "0")
    text = json.dumps(s, default=str)
    assert KEY_ID not in text and "BEGIN" not in text
    rig.t.halt("x")
    assert rig.t.status()["halt"] == "x"


def clean_environment(monkeypatch, tmp_path):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    path = str(tmp_path / "default.db")
    monkeypatch.setattr(tr, "_default", None)
    monkeypatch.setattr(tr, "_default_connect", lambda: sqlite3.connect(path))
    return path


def test_the_module_level_api_reads_its_settings_from_the_environment(tmp_path, monkeypatch):
    clean_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("LIVE", "maybe")
    res = tr.enter(TICKER, "UP", 48, 2, 1, 47, 49)
    assert (res.status, res.reason) == ("error", "bad_settings")
    assert tr.manage() == {"error": "bad_settings"}
    monkeypatch.delenv("LIVE")
    monkeypatch.setattr(requests.Session, "request", refuse_dns)
    res = tr.enter(TICKER, "UP", 48, 2, 1, 47, 49)
    assert (res.status, res.mode) == ("paper", "paper")
    assert tr.manage() == {"orders": 0, "cancels": 0, "reconciled": 0}
    in_ten_minutes = tr.iso(datetime.now(timezone.utc) + timedelta(minutes=10))
    assert tr.enter(TICKER, "UP", 48, 2, 1, 47, 49, close_time=in_ten_minutes).reason == "already_attempted"


def test_the_command_line_controls_only_the_database_flags(tmp_path, monkeypatch, capsys):
    path = clean_environment(monkeypatch, tmp_path)
    watcher = tr.Trader(risk.Settings.from_env({}), connect=lambda: sqlite3.connect(path))
    assert tr.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "paper"
    assert tr.main(["kill"]) == 0 and watcher.blocked() == "kill_switch"
    assert tr.main(["unkill"]) == 0 and watcher.blocked() is None
    capsys.readouterr()
    assert tr.main(["halt", "testing"]) == 0 and "halted" in capsys.readouterr().out
    assert watcher.blocked() == "halted"
    assert tr.main(["halt", "again"]) == 0 and "already halted" in capsys.readouterr().out
    assert tr.main(["resume"]) == 0 and watcher.blocked() is None
    assert tr.main(["manage"]) == 0 and json.loads(capsys.readouterr().out.splitlines()[-1])["orders"] == 0
    monkeypatch.setattr(tr, "_default_connect", lambda: (_ for _ in ()).throw(RuntimeError("no database")))
    assert tr.main(["status"]) == 1 and "no database" in capsys.readouterr().err


def test_the_default_client_is_built_from_the_environment(monkeypatch):
    monkeypatch.setenv("KALSHI_API_KEY_ID", "abcdefgh-1234-ijkl")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()).replace("\n", "\\n"))
    client = tr._default_client(risk.Settings.from_env({"KALSHI_ENV": "demo"}))
    assert (client.env, client.exchange_index, client.key_type) == ("demo", 2, "ed25519")
    assert "abcdefgh" not in repr(client)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY")
    with pytest.raises(kc.KalshiConfigError):
        tr._default_client(risk.Settings.from_env({}))


# ---- KALSHI_SUBACCOUNT

def subaccount_rig(tmp_path, monkeypatch, money_in=0, restricted_to=None, **env):
    """A live trader built the way production builds it (key from the environment, subaccount from the setting),
    talking to the fake exchange with its $20 in subaccount `money_in`."""
    monkeypatch.setenv("KALSHI_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()).replace("\n", "\\n"))
    rig = Rig(tmp_path, via_default_client=True, **env)
    rig.ex.restricted_to = restricted_to
    if money_in:
        rig.ex.wallet(money_in)[2], rig.ex.balances[2] = rig.ex.balances[2], D(0)
    return rig


def named(request):
    return request.params.get("subaccount", (request.body or {}).get("subaccount"))


@pytest.mark.parametrize("env,expected", [({}, None), ({"KALSHI_SUBACCOUNT": "0"}, 0), ({"KALSHI_SUBACCOUNT": "3"}, 3)])
def test_the_default_client_carries_the_subaccount_setting(monkeypatch, env, expected):
    monkeypatch.setenv("KALSHI_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()).replace("\n", "\\n"))
    assert tr._default_client(risk.Settings.from_env(env)).subaccount == expected


def test_without_the_setting_no_request_of_a_whole_trade_names_a_subaccount(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1 and rig.order()["error"] is None
    assert len(rig.ex.log) > 8 and [r for r in rig.ex.log if named(r) is not None] == []
    assert rig.ex.orders[res.order_id]["_sub"] == 0 and rig.ex.balances[2] == D("20.52")


def test_with_the_setting_the_orders_money_fills_and_payout_stay_in_that_subaccount(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch, money_in=3, KALSHI_SUBACCOUNT=3)
    res = enter(rig.t)
    assert res.status == "placed"
    (create,) = rig.ex.creates()
    assert create.body["subaccount"] == 3 and rig.ex.orders[res.order_id]["_sub"] == 3
    assert rig.ex.wallet(3)[2] == D("19.52") and rig.ex.balances[2] == 0
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    row = rig.order()
    assert (D(str(row["pnl"])), row["error"], rig.t.blocked()) == (D("0.52"), None, None)
    assert rig.ex.wallet(3)[2] == D("20.52") and rig.ex.balances[2] == 0
    money = [r for r in rig.ex.log
             if r.endpoint.startswith("/portfolio") and not r.endpoint.startswith("/portfolio/orders/")]
    assert len(money) > 4 and [r.endpoint for r in money if named(r) != 3] == []


def test_a_resting_order_in_a_subaccount_is_cancelled_in_that_subaccount(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch, money_in=3, KALSHI_SUBACCOUNT=3)
    rig.ex.honor_expiration = False                    # only the bot's own cancel can remove the order
    res = enter(rig.t)
    rig.ex.sleep(46)
    assert rig.t.manage()["cancels"] == 1
    assert rig.ex.orders[res.order_id]["status"] == "canceled" and rig.ex.wallet(3)[2] == 20
    (cancel,) = rig.ex.calls("DELETE")
    assert cancel.params["subaccount"] == 3 and rig.t.blocked() is None


def test_a_subaccount_without_money_places_nothing_even_when_the_primary_has_it(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch, KALSHI_SUBACCOUNT=3)      # the $20 stays in the primary
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "insufficient_funds")
    assert rig.ex.creates() == [] and rig.halt_text().startswith("insufficient_funds")


def test_only_fills_in_the_chosen_subaccount_are_checked_against_the_order(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch, money_in=3, KALSHI_SUBACCOUNT=3)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.fills.append(dict(rig.ex.fills[0], fill_id="fill-by-hand", order_id="order-by-hand", subaccount_number=4))
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] is None and rig.t.blocked() is None


def test_without_the_setting_a_fill_in_any_subaccount_is_foreign(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch)
    res = enter(rig.t)
    rig.ex.fill(res.order_id)
    rig.ex.fills.append(dict(rig.ex.fills[0], fill_id="fill-by-hand", order_id="order-by-hand", subaccount_number=4))
    rig.ex.sleep(5)
    assert rig.t.manage()["reconciled"] == 1
    assert rig.order()["error"] == "unknown_fill" and rig.halt_text().startswith("unknown_fill")


def test_a_key_locked_to_a_subaccount_works_when_the_setting_is_left_out(tmp_path, monkeypatch):
    rig = subaccount_rig(tmp_path, monkeypatch, money_in=3, restricted_to=3)
    res = enter(rig.t)
    assert res.status == "placed" and rig.ex.orders[res.order_id]["_sub"] == 3
    rig.ex.fill(res.order_id)
    rig.ex.sleep(905)
    rig.ex.settle(TICKER, "yes")
    assert rig.t.manage()["reconciled"] == 1 and rig.t.blocked() is None
    assert [r for r in rig.ex.log if named(r) is not None] == []
    assert rig.ex.wallet(3)[2] == D("20.52")


def test_a_key_locked_to_another_subaccount_halts_trading_with_its_own_reason(tmp_path, monkeypatch, caplog):
    rig = subaccount_rig(tmp_path, monkeypatch, money_in=3, restricted_to=3, KALSHI_SUBACCOUNT=5)
    res = enter(rig.t)
    assert (res.status, res.reason) == ("halted", "subaccount_restricted")
    assert rig.ex.creates() == [] and rig.halt_text().startswith("subaccount_restricted")
    assert rig.t.blocked() == "halted"
    assert KEY_ID not in caplog.text
