"""PostgreSQL storage. DATABASE_URL comes from the environment.

SCHEMA is the original schema, unchanged. Everything added for data capture is additive and idempotent (see migrate):
nothing is dropped, renamed or rewritten, so the deployed database keeps working before, during and after the upgrade
and an older bot can run beside this one while a deploy rolls over.
"""
import os
import time
from datetime import datetime, timezone

import psycopg2
from psycopg2.errors import DeadlockDetected, LockNotAvailable
from psycopg2.extras import Json, execute_batch, execute_values

import capture_config as cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY,
    open_time TIMESTAMPTZ NOT NULL,
    close_time TIMESTAMPTZ NOT NULL,
    target_price NUMERIC(20,4),
    result TEXT,
    status TEXT
);
CREATE TABLE IF NOT EXISTS predictions (
    ticker TEXT PRIMARY KEY REFERENCES markets(ticker),
    decision TEXT NOT NULL CHECK (decision IN ('UP','DOWN','STAY')),
    reason TEXT,
    decided_at TIMESTAMPTZ NOT NULL,
    correct BOOLEAN
);
"""

# Columns added to the existing tables. NULL means "not recorded": every row written before the upgrade keeps NULLs.
MARKET_COLUMNS = (
    ("first_seen_at", "TIMESTAMPTZ"),    # when the bot first saw the market (set once, on insert)
    ("strike_seen_at", "TIMESTAMPTZ"),   # when the strike first showed in the Kalshi data we poll
    ("settled_seen_at", "TIMESTAMPTZ"),  # when the official result first showed
    ("expiration_value", "NUMERIC(20,4)"),  # settlement value: the 60 s BRTI average at close; the next market's strike
)
PREDICTION_COLUMNS = (
    ("model_version", "TEXT"),                  # see model_versions
    ("seconds_since_open", "NUMERIC(10,3)"),
    ("spot", "NUMERIC(20,4)"),                  # Coinbase BTC-USD last trade used for the decision
    ("spot_time", "TIMESTAMPTZ"),               # when that trade happened
    ("spot_age_s", "NUMERIC(12,3)"),            # decided_at - spot_time
    ("strike", "NUMERIC(20,4)"),                # Kalshi floor_strike
    ("strike_distance", "NUMERIC(20,4)"),       # spot - strike (positive = BTC above the strike = currently YES)
    ("yes_bid", "NUMERIC(8,4)"),                # Kalshi order book at decision time, dollars per contract (0-1)
    ("yes_ask", "NUMERIC(8,4)"),                # = 1 - best NO bid
    ("yes_bid_size", "NUMERIC(20,2)"),
    ("yes_ask_size", "NUMERIC(20,2)"),
    ("spread", "NUMERIC(8,4)"),
    ("book_at", "TIMESTAMPTZ"),
    ("volume", "NUMERIC(20,2)"),                # contracts traded so far, from the cached market list (up to ~15 s old)
    ("open_interest", "NUMERIC(20,2)"),
    ("score_total", "NUMERIC(10,3)"),           # Mastermind total; the inputs it was built from follow
    ("d300", "NUMERIC(14,4)"),
    ("d600", "NUMERIC(14,4)"),
    ("d900", "NUMERIC(14,4)"),
    ("d1800", "NUMERIC(14,4)"),
    ("d3600", "NUMERIC(14,4)"),
    ("range_pct", "NUMERIC(10,4)"),
)
PREDICTION_EXTRA = frozenset(name for name, _ in PREDICTION_COLUMNS)

NEW_TABLES = """
CREATE TABLE IF NOT EXISTS skip_log (
    ticker TEXT NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT,
    first_at TIMESTAMPTZ NOT NULL,
    last_at TIMESTAMPTZ NOT NULL,
    n INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (ticker, reason)
);
CREATE TABLE IF NOT EXISTS skip_filter_shadow (
    ticker TEXT NOT NULL,
    decided_at TIMESTAMPTZ NOT NULL,
    buy_mark_s INTEGER,
    entry_eligible BOOLEAN NOT NULL,
    direction TEXT NOT NULL,
    would_skip BOOLEAN NOT NULL,
    fired TEXT[] NOT NULL,
    unavailable TEXT[] NOT NULL,
    streak INTEGER,
    streak_source TEXT NOT NULL,
    range_pct NUMERIC,
    trend_1h_usd NUMERIC,
    PRIMARY KEY (ticker, decided_at)
);
CREATE TABLE IF NOT EXISTS snapshots (
    id BIGSERIAL PRIMARY KEY,
    ticker TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'open' CHECK (kind IN ('open','decision')),
    captured_at TIMESTAMPTZ NOT NULL,
    seconds_from_open NUMERIC(10,3),
    yes_bid NUMERIC(8,4),
    yes_bid_size NUMERIC(20,2),
    yes_ask NUMERIC(8,4),
    yes_ask_size NUMERIC(20,2),
    spread NUMERIC(8,4),
    depth JSONB,
    book_ms NUMERIC(10,1),
    spot NUMERIC(20,4),
    spot_time TIMESTAMPTZ,
    spot_age_s NUMERIC(12,3),
    strike NUMERIC(20,4),
    strike_known BOOLEAN NOT NULL DEFAULT FALSE,
    strike_distance NUMERIC(20,4),
    error TEXT,
    UNIQUE (ticker, kind, captured_at)
);
CREATE TABLE IF NOT EXISTS late_entry_verdicts (
    ticker TEXT NOT NULL,
    rule TEXT NOT NULL,
    mode TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    captured_at TIMESTAMPTZ,
    side TEXT,
    ask NUMERIC,
    spot NUMERIC,
    strike NUMERIC,
    spot_range NUMERIC,
    yes_bid NUMERIC,
    yes_ask NUMERIC,
    spot_age_s NUMERIC,
    execution_status TEXT,
    execution_reason TEXT,
    PRIMARY KEY (ticker, rule, mode)
);
CREATE TABLE IF NOT EXISTS model_versions (
    version TEXT PRIMARY KEY,
    label TEXT,
    params JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
SNAPSHOT_COLUMNS = ("ticker", "kind", "captured_at", "seconds_from_open", "yes_bid", "yes_bid_size", "yes_ask",
                    "yes_ask_size", "spread", "depth", "book_ms", "spot", "spot_time", "spot_age_s", "strike",
                    "strike_known", "strike_distance", "error")
MIGRATION_LOCK = 1550001501  # pg_advisory_xact_lock key: two instances starting together migrate one after the other


def connect(connect_timeout=10, statement_timeout_ms=None):
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is missing")
    conn = psycopg2.connect(url, connect_timeout=connect_timeout)
    if statement_timeout_ms:
        with conn, conn.cursor() as cur:
            cur.execute("SET statement_timeout = %d" % int(statement_timeout_ms))
    return conn


def init(conn):
    with conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
    migrate(conn)


def migrate(conn, attempts=6, pause=3.0, lock_timeout_ms=5000):
    """Add the data-capture columns and tables. Only what is missing is touched, so a database that is already
    migrated takes no table locks: ALTER TABLE needs ACCESS EXCLUSIVE and would queue behind another instance's open
    transaction while a deploy rolls over. If a lock cannot be had within `lock_timeout_ms` the attempt is retried."""
    for attempt in range(1, attempts + 1):
        try:
            _migrate_once(conn, lock_timeout_ms)
            return
        except (LockNotAvailable, DeadlockDetected):
            if attempt == attempts:
                raise
            time.sleep(pause)


def _migrate_once(conn, lock_timeout_ms):
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = %d" % int(lock_timeout_ms))
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        cur.execute("""SELECT table_name, column_name FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name IN ('markets', 'predictions')""")
        have = set(cur.fetchall())
        for table, columns in (("markets", MARKET_COLUMNS), ("predictions", PREDICTION_COLUMNS)):
            for name, sql_type in columns:
                if (table, name) not in have:
                    cur.execute("ALTER TABLE %s ADD COLUMN IF NOT EXISTS %s %s" % (table, name, sql_type))
        cur.execute(NEW_TABLES)


def save_late_verdict(conn, ticker, mode, verdict, row):
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO late_entry_verdicts
                       (ticker, rule, mode, reason, captured_at, side, ask, spot, strike, spot_range, yes_bid,
                        yes_ask, spot_age_s)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (ticker, verdict.rule, mode, verdict.reason, row.get("captured_at"), verdict.direction,
                     verdict.ask, row.get("spot"), verdict.strike, verdict.width, row.get("yes_bid"),
                     row.get("yes_ask"), row.get("spot_age_s")))
        return cur.rowcount == 1


def save_late_execution(conn, ticker, mode, rule, status, reason):
    with conn, conn.cursor() as cur:
        cur.execute("""UPDATE late_entry_verdicts SET execution_status = %s, execution_reason = %s
                       WHERE ticker = %s AND mode = %s AND rule = %s""", (status, reason, ticker, mode, rule))


MARKET_UPSERT = """
INSERT INTO markets (ticker, open_time, close_time, target_price, result, status, expiration_value,
                     first_seen_at, strike_seen_at, settled_seen_at)
VALUES (%(ticker)s, %(open_time)s, %(close_time)s, %(target_price)s, %(result)s, %(status)s, %(expiration_value)s,
        %(seen_at)s, %(strike_seen_at)s, %(settled_seen_at)s)
ON CONFLICT (ticker) DO UPDATE SET
    result = EXCLUDED.result,
    status = EXCLUDED.status,
    target_price = COALESCE(EXCLUDED.target_price, markets.target_price),
    expiration_value = COALESCE(EXCLUDED.expiration_value, markets.expiration_value),
    strike_seen_at = COALESCE(markets.strike_seen_at,
                              CASE WHEN markets.target_price IS NULL THEN EXCLUDED.strike_seen_at END),
    settled_seen_at = COALESCE(markets.settled_seen_at,
                               CASE WHEN markets.result IS NULL THEN EXCLUDED.settled_seen_at END)
"""


def _market_params(m, seen_at):
    return {"ticker": m["ticker"], "open_time": m["open_time"], "close_time": m["close_time"],
            "target_price": m.get("target_price"), "result": m.get("result"), "status": m.get("status"),
            "expiration_value": m.get("expiration_value"), "seen_at": seen_at,
            "strike_seen_at": seen_at if m.get("target_price") is not None else None,
            "settled_seen_at": seen_at if m.get("result") else None}


def upsert_markets(conn, markets, seen_at=None):
    """Insert or refresh every market in one transaction. first_seen_at is set only on insert; strike_seen_at and
    settled_seen_at only when the strike / result first appears (rows stored before the upgrade stay NULL)."""
    seen_at = seen_at or datetime.now(timezone.utc)
    with conn, conn.cursor() as cur:
        execute_batch(cur, MARKET_UPSERT, [_market_params(m, seen_at) for m in markets], page_size=100)


def upsert_market(conn, m, seen_at=None):
    upsert_markets(conn, [m], seen_at)


def save_prediction(conn, ticker, decision, reason, decided_at, extra=None):
    """One prediction per market; the first one is kept. `extra` holds PREDICTION_COLUMNS values.
    Returns True only when this call inserted the row (False when the market already had a prediction)."""
    values = {"ticker": ticker, "decision": decision, "reason": reason, "decided_at": decided_at}
    unknown = set(extra or ()) - PREDICTION_EXTRA
    if unknown:
        raise ValueError("unknown prediction columns: %s" % ", ".join(sorted(unknown)))
    values.update(extra or {})
    sql = "INSERT INTO predictions (%s) VALUES (%s) ON CONFLICT (ticker) DO NOTHING" % (
        ", ".join(values), ", ".join("%%(%s)s" % name for name in values))
    with conn, conn.cursor() as cur:
        cur.execute(sql, values)
        return cur.rowcount == 1


def predicted_tickers(conn, tickers):
    """The subset of `tickers` that already has a prediction."""
    if not tickers:
        return set()
    with conn, conn.cursor() as cur:
        cur.execute("SELECT ticker FROM predictions WHERE ticker = ANY(%s)", (list(tickers),))
        return {row[0] for row in cur.fetchall()}


def latest_settled_close(conn):
    """Close time of the newest market with an official result, or None. Bounds the settled-market paging."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT MAX(close_time) FROM markets WHERE result IN ('yes','no')")
        return cur.fetchone()[0]


def entry_filter_markets(conn, opened, limit):
    """Past KXBTC15M rows, including the just-closed market before it settles."""
    with conn.cursor() as cur:
        cur.execute("""SELECT close_time, result, target_price FROM markets
                       WHERE ticker LIKE %s AND close_time <= %s
                       ORDER BY close_time DESC LIMIT %s""", (cfg.SERIES + "-%", opened, limit))
        return {closed: (result, strike) for closed, result, strike in cur.fetchall()}


def log_skip(conn, ticker, reason, detail, at):
    """Record a prediction, snapshot or entry skip. One row per (market, reason); repeats bump n."""
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO skip_log (ticker, reason, detail, first_at, last_at) VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (ticker, reason) DO UPDATE
                       SET detail = EXCLUDED.detail, last_at = EXCLUDED.last_at, n = skip_log.n + 1""",
                    (ticker, reason, detail, at, at))


def save_shadow_verdict(conn, ticker, at, mark, eligible, direction, would_skip, fired, unavailable,
                        streak, source, range_pct, trend):
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO skip_filter_shadow
                       (ticker, decided_at, buy_mark_s, entry_eligible, direction, would_skip, fired, unavailable,
                        streak, streak_source, range_pct, trend_1h_usd)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (ticker, decided_at) DO NOTHING""",
                    (ticker, at, mark, eligible, direction, would_skip, fired, unavailable,
                     streak, source, range_pct, trend))


def save_snapshots(conn, rows):
    """Insert snapshot rows (dicts keyed by SNAPSHOT_COLUMNS; missing keys are NULL). Replays are ignored."""
    if not rows:
        return
    values = [tuple(Json(r[c]) if c == "depth" and r.get(c) is not None else r.get(c) for c in SNAPSHOT_COLUMNS)
              for r in rows]
    with conn, conn.cursor() as cur:
        execute_values(cur, "INSERT INTO snapshots (%s) VALUES %%s ON CONFLICT (ticker, kind, captured_at) DO NOTHING"
                       % ", ".join(SNAPSHOT_COLUMNS), values)


def backfill_snapshot_strike(conn, ticker, strike):
    """The strike shows in Kalshi's cached data several seconds after the open. Fill it into the open-time snapshots
    taken before that (their strike_known stays FALSE, so what was known at the time is still told apart) so
    strike_distance can be analysed for the whole window. Decision snapshots keep what the bot knew when it decided."""
    with conn, conn.cursor() as cur:
        cur.execute("""UPDATE snapshots SET strike = %s, strike_distance = spot - %s
                       WHERE ticker = %s AND kind = 'open' AND strike IS NULL""", (strike, strike, ticker))
        return cur.rowcount


def register_model_version(conn, version, label, params):
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO model_versions (version, label, params) VALUES (%s,%s,%s)
                       ON CONFLICT (version) DO NOTHING""", (version, label, Json(params)))


def grade(conn):
    """Mark UP/DOWN predictions right or wrong from Kalshi's official result. STAY is never graded."""
    with conn, conn.cursor() as cur:
        cur.execute("""UPDATE predictions p SET correct = (p.decision = CASE m.result WHEN 'yes' THEN 'UP' ELSE 'DOWN' END)
                       FROM markets m WHERE m.ticker = p.ticker AND p.correct IS NULL
                         AND p.decision IN ('UP','DOWN') AND m.result IN ('yes','no')""")
        return cur.rowcount


def recent_results(conn, limit=100):
    """Official results, newest first: ['yes','no',...]."""
    with conn.cursor() as cur:
        cur.execute("SELECT result FROM markets WHERE result IN ('yes','no') ORDER BY close_time DESC LIMIT %s", (limit,))
        return [r[0] for r in cur.fetchall()]


def record(conn):
    with conn.cursor() as cur:
        cur.execute("""SELECT COUNT(*) FILTER (WHERE correct), COUNT(*) FILTER (WHERE correct IS NOT NULL),
                              COUNT(*) FILTER (WHERE decision = 'STAY') FROM predictions""")
        return cur.fetchone()
