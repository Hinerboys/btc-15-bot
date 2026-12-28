import os

import psycopg2
from psycopg2.extras import Json, execute_batch, execute_values

from collector.source import FINAL

DDL = """
CREATE SCHEMA IF NOT EXISTS collector;
CREATE TABLE IF NOT EXISTS collector.markets (
    series TEXT NOT NULL,
    ticker TEXT NOT NULL,
    open_time TIMESTAMPTZ NOT NULL,
    close_time TIMESTAMPTZ NOT NULL,
    strike NUMERIC,
    status TEXT,
    result TEXT,
    expiration_value NUMERIC,
    rules_primary TEXT,
    rules_secondary TEXT,
    settlement_source TEXT NOT NULL DEFAULT 'kalshi:official_market',
    first_seen_at TIMESTAMPTZ NOT NULL,
    strike_seen_at TIMESTAMPTZ,
    settled_seen_at TIMESTAMPTZ,
    settlement_checked_at TIMESTAMPTZ,
    PRIMARY KEY (series, ticker)
);
CREATE TABLE IF NOT EXISTS collector.snapshots (
    series TEXT NOT NULL,
    ticker TEXT NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('open', 'late')),
    seconds_from_open DOUBLE PRECISION NOT NULL,
    strike NUMERIC,
    yes_bid NUMERIC,
    yes_ask NUMERIC,
    yes_bid_size NUMERIC,
    yes_ask_size NUMERIC,
    depth JSONB,
    book_ms DOUBLE PRECISION,
    spot NUMERIC,
    spot_time TIMESTAMPTZ,
    spot_age_s DOUBLE PRECISION,
    spot_source TEXT NOT NULL,
    error TEXT,
    PRIMARY KEY (series, ticker, captured_at),
    FOREIGN KEY (series, ticker) REFERENCES collector.markets (series, ticker)
);
CREATE INDEX IF NOT EXISTS collector_market_settlement_due
ON collector.markets (series, close_time, settlement_checked_at)
WHERE settled_seen_at IS NULL OR (result IN ('yes', 'no') AND expiration_value IS NULL);
"""

MARKET_UPSERT = """
INSERT INTO collector.markets AS existing (
    series, ticker, open_time, close_time, strike, status, result, expiration_value,
    rules_primary, rules_secondary, first_seen_at, strike_seen_at, settled_seen_at
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (series, ticker) DO UPDATE SET
    open_time = EXCLUDED.open_time,
    close_time = EXCLUDED.close_time,
    strike = COALESCE(EXCLUDED.strike, existing.strike),
    status = CASE WHEN existing.settled_seen_at IS NOT NULL AND EXCLUDED.settled_seen_at IS NULL
                  THEN existing.status ELSE COALESCE(EXCLUDED.status, existing.status) END,
    result = COALESCE(EXCLUDED.result, existing.result),
    expiration_value = COALESCE(EXCLUDED.expiration_value, existing.expiration_value),
    rules_primary = COALESCE(EXCLUDED.rules_primary, existing.rules_primary),
    rules_secondary = COALESCE(EXCLUDED.rules_secondary, existing.rules_secondary),
    first_seen_at = LEAST(existing.first_seen_at, EXCLUDED.first_seen_at),
    strike_seen_at = LEAST(existing.strike_seen_at, EXCLUDED.strike_seen_at),
    settled_seen_at = LEAST(existing.settled_seen_at, EXCLUDED.settled_seen_at)
"""

SNAPSHOT_INSERT = """
INSERT INTO collector.snapshots (
    series, ticker, captured_at, kind, seconds_from_open, strike, yes_bid, yes_ask,
    yes_bid_size, yes_ask_size, depth, book_ms, spot, spot_time, spot_age_s, spot_source, error
) VALUES %s ON CONFLICT (series, ticker, captured_at) DO NOTHING
"""


def connect(url=None):
    url = url or os.environ["DATABASE_URL"]
    return psycopg2.connect(url, connect_timeout=3,
                            options="-c statement_timeout=2500 -c lock_timeout=1500")


def bootstrap(conn):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (1550001502,))
        cur.execute(DDL)


def save(conn, markets, snapshots, checks):
    with conn, conn.cursor() as cur:
        execute_batch(cur, MARKET_UPSERT, [
            (m.series, m.ticker, m.opened, m.closed, m.strike, m.status, m.result if m.graded else None,
             m.expiration if m.status in FINAL else None, m.rules_primary, m.rules_secondary,
             m.seen, m.seen if m.strike is not None else None, m.seen if m.graded else None)
            for m in markets
        ])
        execute_values(cur, SNAPSHOT_INSERT, snapshots)
        execute_batch(cur, """
            UPDATE collector.markets
            SET settlement_checked_at = GREATEST(settlement_checked_at, %s)
            WHERE series = %s AND ticker = %s
            """, checks)


def next_settlement(conn, series, now, cooldown):
    with conn, conn.cursor() as cur:
        cur.execute("""
            SELECT series, ticker FROM collector.markets
            WHERE series = ANY(%s) AND close_time <= %s
              AND (settled_seen_at IS NULL OR (result IN ('yes', 'no') AND expiration_value IS NULL))
              AND (settlement_checked_at IS NULL OR settlement_checked_at <= %s)
            ORDER BY settlement_checked_at NULLS FIRST, close_time, series, ticker LIMIT 1
            """, (list(series), now, cooldown))
        return cur.fetchone()


def snapshot(market, kind, captured, book, spot, error, source):
    price, traded = spot if spot else (None, None)
    return (market.series, market.ticker, captured, kind, (captured - market.opened).total_seconds(),
            market.strike, book.yes_bid if book else None, book.yes_ask if book else None,
            book.yes_bid_size if book else None, book.yes_ask_size if book else None,
            Json(book.depth(5)) if book else None, book.latency_ms if book else None, price, traded,
            (captured - traded).total_seconds() if traded else None, source, error)
