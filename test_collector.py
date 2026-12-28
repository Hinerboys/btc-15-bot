from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

import feeds
import pgtest
from collector import db, source
from collector.run import Collector, Settings, slot

OPEN = datetime(2026, 12, 28, 4, tzinfo=timezone.utc)
ETH = "KXETH15M"


def market(series=ETH):
    return source.parse_market({
        "ticker": f"{series}-26DEC272315-15",
        "open_time": OPEN.isoformat(),
        "close_time": (OPEN + timedelta(minutes=15)).isoformat(),
        "status": "initialized",
        "rules_primary": "CF Benchmarks",
    }, series, OPEN - timedelta(seconds=30))


@pytest.fixture
def collector_db(monkeypatch):
    # The canonical collector schema must never be created in a shared test database.
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    base = pgtest._base_url()
    if base is None:
        pytest.skip("install pgserver for an isolated collector database")
    admin = psycopg2.connect(base)
    admin.autocommit = True
    name = "collector_test_" + uuid4().hex
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        conn = db.connect(make_dsn(base, dbname=name))
        try:
            yield conn
        finally:
            conn.close()
            with admin.cursor() as cur:
                cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
    finally:
        admin.close()


def test_schema_bootstrap_and_restart_settlement(collector_db):
    conn = collector_db
    with conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE public.markets (btc_only TEXT)")
        cur.execute("INSERT INTO public.markets VALUES ('keep')")
    db.bootstrap(conn)
    db.bootstrap(conn)
    m = market()
    tick = db.snapshot(m, "open", OPEN, None, None, "spot:missing", "coinbase_exchange:ETH-USD")
    first_mark = replace(m, strike=Decimal("1563.45"), seen=OPEN + timedelta(seconds=11))
    db.save(conn, [m, first_mark], [tick, tick], [])
    graded = replace(m, status="finalized", result="yes", seen=m.closed + timedelta(seconds=31))
    now = m.closed + timedelta(minutes=1)
    assert db.next_settlement(conn, [ETH], now, now - timedelta(minutes=2)) == (ETH, m.ticker)
    db.save(conn, [graded], [], [(now, ETH, m.ticker)])
    assert db.next_settlement(conn, [ETH], now, now - timedelta(minutes=2)) is None
    later = now + timedelta(minutes=2)
    assert db.next_settlement(conn, [ETH], later, now) == (ETH, m.ticker)
    db.save(conn, [replace(graded, expiration=Decimal("1570"), seen=later), m], [], [])
    assert db.next_settlement(conn, [ETH], later, later) is None
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT strike, first_seen_at, strike_seen_at, settled_seen_at, result, status, expiration_value
                       FROM collector.markets""")
        assert cur.fetchone() == (first_mark.strike, m.seen, first_mark.seen,
                                  graded.seen, "yes", "finalized", Decimal("1570"))
        cur.execute("SELECT spot_source, strike FROM collector.snapshots")
        assert cur.fetchall() == [("coinbase_exchange:ETH-USD", None)]
        cur.execute("SELECT * FROM public.markets")
        assert cur.fetchall() == [("keep",)]
        cur.execute("SELECT to_regclass('public.snapshots')")
        assert cur.fetchone() == (None,)


def test_orderbook_prices_and_empty_book():
    book = feeds.parse_orderbook({"orderbook_fp": {"yes_dollars": [["0.4000", "12.5"]],
                                                  "no_dollars": [["0.5500", "2"]]}}, captured_at=OPEN)
    assert (book.yes_bid, book.yes_ask, book.yes_bid_size, book.yes_ask_size) == (
        Decimal("0.4000"), Decimal("0.4500"), Decimal("12.5"), Decimal("2"))
    assert feeds.parse_orderbook({"orderbook_fp": {"yes_dollars": None, "no_dollars": []}},
                                 captured_at=OPEN).yes_ask is None


@pytest.mark.parametrize("header,delay", [
    ("7200", 7200), ("Mon, 28 Dec 2026 04:02:00 GMT", 120), ("bad", 60),
])
def test_one_budget_and_hard_429_pause(header, delay):
    t = [0.0]
    starts = []

    def get(url, **kwargs):
        assert not kwargs["allow_redirects"]
        starts.append((t[0], url))
        limited = len(starts) in {2, 3}
        return SimpleNamespace(status_code=429 if limited else 200,
                               headers={"Retry-After": header if len(starts) == 2 else "1"}, json=dict)

    reader = source.ReadBudget(source.KALSHI, 1.5, SimpleNamespace(get=get),
                               monotonic=lambda: t[0], wall=lambda: OPEN.timestamp())
    reader.get("/markets")
    assert not reader.ready()
    t[0] = 1.5
    with pytest.raises(feeds.FeedError, match="rate_limited"):
        reader.get("/markets/current/orderbook")
    assert len(starts) == 2
    t[0] += delay - 0.1
    assert not reader.ready()
    t[0] += 0.1
    with pytest.raises(feeds.FeedError, match="rate_limited"):
        reader.get("/markets/closed")
    assert reader.cooldown_until == pytest.approx(t[0] + 120)
    t[0] = reader.cooldown_until
    reader.get("/markets")
    assert reader.failure_streak == 0
    assert all(url.startswith(source.KALSHI) for _, url in starts)


def test_slots_do_not_replay_and_end_at_close():
    settings = Settings.from_env({})
    m = market()
    assert slot(m, OPEN - timedelta(seconds=6), 0, settings) is None
    assert slot(m, OPEN - timedelta(seconds=5), 0, settings)[:2] == ("open", 0)
    assert slot(m, OPEN - timedelta(seconds=3), 0, settings) is None
    assert slot(m, OPEN + timedelta(seconds=119), 0, settings) is None
    assert slot(m, OPEN + timedelta(seconds=120), 0, settings)[:2] == ("late", 0)
    assert slot(m, m.closed, 0, settings) is None
    assert slot(replace(m, status="closed"), OPEN, 0, settings) is None


def test_series_expansion_preserves_fair_requests(monkeypatch):
    assert Settings.from_env({}).series == source.DEFAULT_SERIES
    for rejected in ("KXBTC15M", "KXGOLD15M"):
        with pytest.raises(ValueError, match=rejected):
            Settings.from_env({"COLLECTOR_SERIES": rejected})
    settings = Settings.from_env({"COLLECTOR_SERIES": ",".join(source.PRODUCTS)})
    assert settings.open_every == 22
    t = [-5.0]
    now = lambda: OPEN + timedelta(seconds=t[0])
    clock = SimpleNamespace(now=now, sync_if_due=lambda: None)
    calls = []

    def http_get(url, **kwargs):
        calls.append((t[0], url))
        return SimpleNamespace(status_code=200, json=dict)

    # Monotonic time is normally positive regardless of offset from market open.
    mono = lambda: 100 + t[0]
    kalshi = source.ReadBudget(source.KALSHI, settings.kalshi_gap, SimpleNamespace(get=http_get), monotonic=mono)
    worker = Collector(settings, kalshi, None, clock, monotonic=mono)
    worker.heartbeat_due = 1000
    worker.discovery = dict.fromkeys(settings.series, 1000)
    monkeypatch.setattr(worker, "flush", lambda *_: None)
    sampled = dict.fromkeys(settings.series, 0)

    def capture(window, candidate):
        assert candidate[0] == "open"
        kalshi.get(f"/markets/{window.market.ticker}/orderbook")
        sampled[window.market.series] += 1

    monkeypatch.setattr(worker, "capture", capture)
    for series in settings.series:
        worker.observe(replace(market(series), strike=Decimal(1)))
    for tick in range(-50, 1200):
        t[0] = tick / 10
        worker.step()
    assert min(sampled.values()) == 5
    assert max(sampled.values()) == 6
    assert all(b - a >= 1.5 for (a, _), (b, _) in zip(calls, calls[1:]))


def test_unlisted_coinbase_product_keeps_orderbook_collection(monkeypatch):
    worker = Collector(Settings.from_env({}), None, SimpleNamespace(ready=lambda: True), None, monotonic=lambda: 1)
    errors = []

    def missing_product(*_):
        raise feeds.FeedError("not_found")

    monkeypatch.setattr(source, "spot_at", missing_product)
    assert worker.capture_spot("ETH-USD", errors) == (None, "coinbase_exchange:ETH-USD:unavailable")
    assert errors == ["spot:product_unavailable"]
    monkeypatch.setattr(source, "spot_at", lambda *_: pytest.fail("unavailable product retried too soon"))
    assert worker.capture_spot("ETH-USD", []) == (None, "coinbase_exchange:ETH-USD:unavailable")
    assert worker.capture_spot(None, []) == (None, "unavailable:no_coinbase_product")


def test_capture_saves_spot_with_book_and_skips_an_expired_slot(monkeypatch):
    m = market()
    now = [OPEN]
    clock = SimpleNamespace(now=lambda: now[0])
    worker = Collector(Settings.from_env({}), None, SimpleNamespace(ready=lambda: True), clock)
    worker.observe(m)
    window = worker.windows[(ETH, m.ticker)]
    traded = OPEN - timedelta(seconds=1)
    book = feeds.parse_orderbook({"orderbook_fp": {"yes_dollars": [["0.4000", "1"]]}}, captured_at=OPEN)
    monkeypatch.setattr(source, "spot_at", lambda *_: (Decimal("1563.45"), traded))
    monkeypatch.setattr(source, "book_at", lambda *_: book)
    worker.capture(window, ("open", 0, OPEN))
    row, = worker.snapshots
    assert row[6] == Decimal("0.4000")
    assert row[12:17] == (Decimal("1563.45"), traded, 1, "coinbase_exchange:ETH-USD", None)
    now[0] += timedelta(seconds=2)
    monkeypatch.setattr(source, "book_at", lambda *_: pytest.fail("stale slot fetched a book"))
    worker.capture(window, ("open", 0, OPEN))
    assert len(worker.snapshots) == 1


@pytest.mark.parametrize("discovery_lead", [0, 0.25])
def test_recurring_discovery_does_not_starve_phase_zero(monkeypatch, discovery_lead):
    settings = Settings.from_env({})
    elapsed = [149.5]
    discovery_starts = []
    now = lambda: OPEN + timedelta(seconds=elapsed[0])
    clock = SimpleNamespace(now=now, sync_if_due=lambda: None, epoch=lambda: now().timestamp())

    def http_get(url, **kwargs):
        if url.endswith("/markets"):
            discovery_starts.append(elapsed[0])
            elapsed[0] += 2.2
            payload = {"markets": []}
        else:
            payload = {"orderbook_fp": {"yes_dollars": [["0.4000", "1"]]}}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    mono = lambda: elapsed[0]
    reader = source.ReadBudget(source.KALSHI, settings.kalshi_gap, SimpleNamespace(get=http_get), monotonic=mono)
    worker = Collector(settings, reader, SimpleNamespace(ready=lambda: False), clock, monotonic=mono)
    worker.heartbeat_due = 1000
    worker.discovery = dict.fromkeys(settings.series, 1000)
    worker.discovery[ETH] = 150 - discovery_lead
    monkeypatch.setattr(worker, "flush", lambda *_: None)
    for series in settings.series:
        worker.observe(replace(market(series), strike=Decimal(1)))
    while elapsed[0] < 218:
        worker.step()
        elapsed[0] += 0.125

    assert len(discovery_starts) == 3
    assert {series: sum(row[0] == series for row in worker.snapshots)
            for series in settings.series} == dict.fromkeys(settings.series, 3)
