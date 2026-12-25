"""store.py against a real PostgreSQL (see pgtest.py; skipped when none is available)."""
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg2
import pytest
from psycopg2.errors import LockNotAvailable

import store
from pgtest import conn, db_url  # noqa: F401

T0 = datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)
TICKER = "KXBTC15M-26DEC241115-15"


def at(seconds):
    return T0 + timedelta(seconds=seconds)


def market(ticker=TICKER, opened=T0, **kw):
    m = {"ticker": ticker, "open_time": opened, "close_time": opened + timedelta(minutes=15), "target_price": None,
         "result": None, "status": "active", "expiration_value": None}
    m.update(kw)
    return m


def columns(conn, table):
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT column_name FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name = %s""", (table,))
        return {r[0] for r in cur.fetchall()}


def one(conn, sql, *params):
    with conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def tables(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
        return {r[0] for r in cur.fetchall()}


def test_upgrade_keeps_existing_rows_and_old_statements_working(conn):
    with conn, conn.cursor() as cur:
        cur.execute(store.SCHEMA)  # what the deployed database has today
        cur.execute("INSERT INTO markets (ticker, open_time, close_time, target_price, result, status) "
                    "VALUES ('OLD-1', %s, %s, 100.5, 'yes', 'settled')", (T0, at(900)))
        cur.execute("INSERT INTO predictions (ticker, decision, reason, decided_at, correct) "
                    "VALUES ('OLD-1', 'UP', 'old reason', %s, TRUE)", (T0,))
    store.init(conn)
    store.init(conn)  # a restart runs it again
    assert one(conn, "SELECT decision, reason, correct, model_version, spot FROM predictions") == (
        "UP", "old reason", True, None, None)
    assert one(conn, "SELECT target_price, result, first_seen_at, expiration_value FROM markets") == (
        Decimal("100.5000"), "yes", None, None)
    with conn, conn.cursor() as cur:  # the statements of the version still running during a rolling deploy
        cur.execute("INSERT INTO markets (ticker, open_time, close_time, target_price, result, status) "
                    "VALUES ('OLD-2', %s, %s, NULL, NULL, 'active')", (at(900), at(1800)))
        cur.execute("INSERT INTO predictions (ticker, decision, reason, decided_at) VALUES ('OLD-2', 'DOWN', 'x', %s) "
                    "ON CONFLICT (ticker) DO NOTHING", (at(960),))
    assert {c for c, _ in store.MARKET_COLUMNS} <= columns(conn, "markets")
    assert {c for c, _ in store.PREDICTION_COLUMNS} <= columns(conn, "predictions")
    assert {"skip_log", "snapshots", "model_versions"} <= tables(conn)


def test_upgraded_database_needs_no_table_locks(conn):
    store.init(conn)
    reader = store.connect()  # the previous version leaves a read transaction open, which holds ACCESS SHARE
    try:
        with reader.cursor() as cur:
            cur.execute("SELECT count(*) FROM predictions")
            cur.execute("SELECT count(*) FROM markets")
        with pytest.raises(LockNotAvailable):  # why migrate() only alters what is missing
            with conn, conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = 300")
                cur.execute("ALTER TABLE predictions ADD COLUMN IF NOT EXISTS model_version TEXT")
        started = time.monotonic()
        store.migrate(conn, attempts=1, lock_timeout_ms=300)
        assert time.monotonic() - started < 2
    finally:
        reader.rollback()
        reader.close()


def test_first_upgrade_waits_for_a_busy_table_and_then_succeeds(conn):
    with conn, conn.cursor() as cur:
        cur.execute(store.SCHEMA)
    reader = store.connect()
    with reader.cursor() as cur:
        cur.execute("SELECT count(*) FROM predictions")
    errors = []

    def upgrade():
        try:
            store.migrate(conn, attempts=200, pause=0.05, lock_timeout_ms=100)
        except Exception as exc:  # pragma: no cover - reported by the assert below
            errors.append(exc)

    thread = threading.Thread(target=upgrade)
    thread.start()
    time.sleep(0.6)
    assert thread.is_alive()  # retrying, not failed
    reader.rollback()
    thread.join(15)
    reader.close()
    assert not thread.is_alive() and not errors
    assert "model_version" in columns(conn, "predictions")


def test_migrate_gives_up_after_the_last_attempt(conn):
    with conn, conn.cursor() as cur:
        cur.execute(store.SCHEMA)
    reader = store.connect()
    try:
        with reader.cursor() as cur:
            cur.execute("SELECT count(*) FROM predictions")
        with pytest.raises(LockNotAvailable):
            store.migrate(conn, attempts=2, pause=0.01, lock_timeout_ms=100)
    finally:
        reader.rollback()
        reader.close()


def test_save_prediction_reports_only_real_inserts(conn):
    store.init(conn)
    store.upsert_markets(conn, [market()], T0)
    extra = {"model_version": "m-1", "seconds_since_open": Decimal("62.5"), "spot": Decimal("49635.91"),
             "spot_time": at(61), "spot_age_s": Decimal("1.2"), "strike": Decimal("49375.05"),
             "strike_distance": Decimal("260.86"), "yes_bid": Decimal("0.55"), "yes_ask": Decimal("0.56"),
             "yes_bid_size": Decimal("10"), "yes_ask_size": Decimal("12"), "spread": Decimal("0.01"),
             "book_at": at(62), "d300": Decimal("12.5"), "range_pct": Decimal("0.4")}
    assert store.save_prediction(conn, TICKER, "UP", "first", at(62), extra) is True
    assert store.save_prediction(conn, TICKER, "DOWN", "second", at(70), extra) is False
    assert one(conn, "SELECT decision, reason, model_version, spot, strike_distance, yes_ask, spread FROM predictions"
               ) == ("UP", "first", "m-1", Decimal("49635.9100"), Decimal("260.8600"), Decimal("0.5600"),
                     Decimal("0.0100"))
    with pytest.raises(ValueError):
        store.save_prediction(conn, TICKER, "UP", "x", at(62), {"not_a_column": 1})


def test_save_prediction_without_extra_columns_is_the_old_call(conn):
    store.init(conn)
    store.upsert_markets(conn, [market()], T0)
    assert store.save_prediction(conn, TICKER, "STAY", "old style", at(62)) is True
    assert one(conn, "SELECT decision, model_version, spot FROM predictions") == ("STAY", None, None)


def test_predicted_tickers(conn):
    store.init(conn)
    other = "KXBTC15M-26DEC241130-30"
    store.upsert_markets(conn, [market(), market(other, at(900))], T0)
    store.save_prediction(conn, TICKER, "UP", "r", at(62))
    assert store.predicted_tickers(conn, [TICKER, other]) == {TICKER}
    assert store.predicted_tickers(conn, []) == set()


def test_log_skip_counts_repeats_and_keeps_the_first_time(conn):
    store.init(conn)
    store.log_skip(conn, TICKER, "spot_stale", "last trade 31.0s old", at(61))
    store.log_skip(conn, TICKER, "spot_stale", "last trade 51.0s old", at(81))
    store.log_skip(conn, TICKER, "candles_stale", "newest candle 400s ago", at(81))
    assert one(conn, "SELECT detail, first_at, last_at, n FROM skip_log WHERE reason = 'spot_stale'") == (
        "last trade 51.0s old", at(61), at(81), 2)
    assert one(conn, "SELECT count(*) FROM skip_log") == (2,)


def snapshot(captured_at, kind="open", **kw):
    row = {"ticker": TICKER, "kind": kind, "captured_at": captured_at, "seconds_from_open": Decimal("1.0"),
           "strike_known": False}
    row.update(kw)
    return row


def test_snapshots_are_idempotent_and_the_strike_is_backfilled_into_open_rows_only(conn):
    store.init(conn)
    depth = {"yes_bids": [[0.55, 100.0]], "no_bids": [[0.44, 80.0]]}
    rows = [snapshot(at(-1), yes_bid=Decimal("0.55"), yes_ask=Decimal("0.56"), depth=depth, spot=Decimal("50000")),
            snapshot(at(5), strike=Decimal("49900"), strike_known=True, spot=Decimal("50000"),
                     strike_distance=Decimal("100")),
            snapshot(at(6), spot=None),
            snapshot(at(62), kind="decision", spot=Decimal("50010"))]
    store.save_snapshots(conn, rows)
    store.save_snapshots(conn, rows)  # replayed after a failed write: nothing is duplicated
    store.save_snapshots(conn, [])
    assert one(conn, "SELECT count(*) FROM snapshots") == (4,)
    assert one(conn, "SELECT depth, yes_ask FROM snapshots WHERE captured_at = %s", at(-1)) == (depth, Decimal("0.5600"))
    assert store.backfill_snapshot_strike(conn, TICKER, Decimal("49900")) == 2  # the -1 s and +6 s open rows
    assert one(conn, "SELECT strike, strike_distance, strike_known FROM snapshots WHERE captured_at = %s", at(-1)) == (
        Decimal("49900.0000"), Decimal("100.0000"), False)
    assert one(conn, "SELECT strike, strike_distance FROM snapshots WHERE captured_at = %s", at(6)) == (
        Decimal("49900.0000"), None)  # no spot, no distance
    assert one(conn, "SELECT strike, strike_known FROM snapshots WHERE kind = 'decision'") == (None, False)
    assert store.backfill_snapshot_strike(conn, TICKER, Decimal("49900")) == 0


def test_upsert_markets_records_when_things_first_showed_up(conn):
    store.init(conn)
    seen = lambda: one(conn, "SELECT first_seen_at, strike_seen_at, settled_seen_at, target_price, expiration_value "
                             "FROM markets")
    store.upsert_markets(conn, [market()], at(1))
    assert seen() == (at(1), None, None, None, None)
    store.upsert_markets(conn, [market(target_price=49900.5)], at(5))  # the strike appears
    assert seen() == (at(1), at(5), None, Decimal("49900.5000"), None)
    store.upsert_markets(conn, [market(target_price=49900.5)], at(25))
    assert seen()[:3] == (at(1), at(5), None)
    store.upsert_markets(conn, [market(target_price=None, result="yes", status="settled",
                                       expiration_value=Decimal("50123.45"))], at(920))
    assert seen() == (at(1), at(5), at(920), Decimal("49900.5000"), Decimal("50123.4500"))  # strike kept (COALESCE)
    store.upsert_markets(conn, [market(result="yes", status="settled")], at(1000))
    assert seen()[:3] == (at(1), at(5), at(920))


def test_market_first_seen_with_everything_present_and_rows_from_before_the_upgrade(conn):
    store.init(conn)
    with conn, conn.cursor() as cur:  # stored by the previous version: strike present, new columns NULL
        cur.execute("INSERT INTO markets (ticker, open_time, close_time, target_price, status) "
                    "VALUES (%s, %s, %s, 49900, 'active')", (TICKER, T0, at(900)))
    store.upsert_markets(conn, [market(target_price=49900)], at(30))
    assert one(conn, "SELECT first_seen_at, strike_seen_at FROM markets") == (None, None)  # never guessed
    nxt = "KXBTC15M-26DEC241130-30"
    store.upsert_markets(conn, [market(nxt, at(900), target_price=50000)], at(905))
    assert one(conn, "SELECT first_seen_at, strike_seen_at FROM markets WHERE ticker = %s", nxt) == (at(905), at(905))


def test_latest_settled_close(conn):
    store.init(conn)
    assert store.latest_settled_close(conn) is None
    store.upsert_markets(conn, [market(result="no", status="settled"), market("KXBTC15M-26DEC241130-30", at(900))], T0)
    assert store.latest_settled_close(conn) == at(900)  # the open market (no result) does not count


def test_grading_and_record_on_the_upgraded_schema(conn):
    store.init(conn)
    names = ["KXBTC15M-26DEC241115-15", "KXBTC15M-26DEC241130-30", "KXBTC15M-26DEC241145-45"]
    store.upsert_markets(conn, [market(n, at(900 * i), result="yes", status="settled") for i, n in enumerate(names)],
                         T0)
    for name, decision in zip(names, ("UP", "DOWN", "STAY")):
        store.save_prediction(conn, name, decision, "r", T0)
    assert store.grade(conn) == 2
    assert store.record(conn) == (1, 2, 1)  # one right, two graded, one STAY
    assert store.recent_results(conn) == ["yes", "yes", "yes"]


def test_register_model_version_is_idempotent(conn):
    store.init(conn)
    store.register_model_version(conn, "mastermind-v1-abc", "mastermind-v1", {"cap": 3.0, "stay_band": 0.5})
    store.register_model_version(conn, "mastermind-v1-abc", "mastermind-v1", {"cap": 9.9})
    assert one(conn, "SELECT label, params FROM model_versions") == ("mastermind-v1", {"cap": 3.0, "stay_band": 0.5})
    assert one(conn, "SELECT count(*) FROM model_versions") == (1,)


def test_connect_requires_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError):
        store.connect()


def test_statement_timeout_is_applied(db_url):
    c = store.connect(statement_timeout_ms=200)
    try:
        with pytest.raises(psycopg2.errors.QueryCanceled):
            with c, c.cursor() as cur:
                cur.execute("SELECT pg_sleep(2)")
    finally:
        c.close()


def test_path_snapshots_are_idempotent(conn):
    store.init(conn)
    store.init(conn)  # the upgrade can run again
    rows = [snapshot(at(300), kind="path", yes_bid=Decimal("0.55"), spot=Decimal("50000")), snapshot(at(315), kind="path")]
    store.save_path_snapshots(conn, rows)
    store.save_path_snapshots(conn, rows)
    store.save_path_snapshots(conn, [])
    assert one(conn, "SELECT count(*) FROM path_snapshots") == (2,)
    assert one(conn, "SELECT yes_bid, spot FROM path_snapshots WHERE captured_at = %s", at(300)) == (
        Decimal("0.5500"), Decimal("50000.0000"))
