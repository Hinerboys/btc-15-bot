"""PostgreSQL storage. DATABASE_URL comes from the environment."""
import os

import psycopg2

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


def connect():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is missing")
    return psycopg2.connect(url, connect_timeout=10)


def init(conn):
    with conn, conn.cursor() as cur:
        cur.execute(SCHEMA)


def upsert_market(conn, m):
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO markets (ticker, open_time, close_time, target_price, result, status)
                       VALUES (%(ticker)s, %(open_time)s, %(close_time)s, %(target_price)s, %(result)s, %(status)s)
                       ON CONFLICT (ticker) DO UPDATE SET result = EXCLUDED.result, status = EXCLUDED.status,
                           target_price = COALESCE(EXCLUDED.target_price, markets.target_price)""", m)


def save_prediction(conn, ticker, decision, reason, decided_at):
    """One prediction per market; the first one is kept."""
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO predictions (ticker, decision, reason, decided_at) VALUES (%s,%s,%s,%s)
                       ON CONFLICT (ticker) DO NOTHING""", (ticker, decision, reason, decided_at))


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
