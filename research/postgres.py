"""Durable research-only storage using the repository's existing psycopg2 dependency."""
import json
from pathlib import Path


DDL = """
CREATE SCHEMA IF NOT EXISTS research;
CREATE TABLE IF NOT EXISTS research.http_cache (
  key text PRIMARY KEY, url text NOT NULL, fetched_at timestamptz NOT NULL DEFAULT now(),
  payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS research.market_history (ticker text PRIMARY KEY, payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS research.candle_history (ts bigint PRIMARY KEY, payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS research.opening_quotes (
  ticker text NOT NULL, end_ts bigint NOT NULL, payload jsonb NOT NULL, PRIMARY KEY(ticker,end_ts));
CREATE TABLE IF NOT EXISTS research.features (
  run_id text NOT NULL, ticker text NOT NULL, payload jsonb NOT NULL, PRIMARY KEY(run_id,ticker));
CREATE TABLE IF NOT EXISTS research.runs (
  run_id text PRIMARY KEY, updated_at timestamptz NOT NULL DEFAULT now(), payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS research.strategy_results (
  run_id text NOT NULL, strategy text NOT NULL, payload jsonb NOT NULL, PRIMARY KEY(run_id,strategy));
CREATE TABLE IF NOT EXISTS research.regime_results (
  run_id text NOT NULL, regime text NOT NULL, strategy text NOT NULL, payload jsonb NOT NULL,
  PRIMARY KEY(run_id,regime,strategy));
CREATE TABLE IF NOT EXISTS research.artifacts (
  run_id text NOT NULL, name text NOT NULL, mime_type text NOT NULL, content bytea NOT NULL,
  PRIMARY KEY(run_id,name));
"""


def repaired_quote(payload):
    """Re-derive dollar prices from the stored raw Kalshi candle (no HTTP).

    Older collectors divided decimal-dollar closes such as "0.4000" by 100 again."""
    from research.backfill import quote_prices
    bid, ask = quote_prices(payload.get("raw"))
    if bid is None or ask is None:
        return payload
    return {**payload, "yes_bid": bid, "yes_ask": ask}


class ResearchStore:
    def __init__(self, connection):
        self.connection = connection
        with connection:
            with connection.cursor() as cursor:
                cursor.execute(DDL)

    @classmethod
    def open(cls, url):
        # Lazy import: all offline fixture tests work without installing database drivers.
        import psycopg2
        return cls(psycopg2.connect(url, connect_timeout=20, application_name="btc15_research"))

    def get_response(self, key):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM research.http_cache WHERE key=%s", (key,))
                row = cursor.fetchone()
        return row[0] if row else None

    def put_response(self, key, url, payload):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                  INSERT INTO research.http_cache(key,url,payload) VALUES (%s,%s,%s::jsonb)
                  ON CONFLICT(key) DO UPDATE SET url=excluded.url,payload=excluded.payload,fetched_at=now()
                """, (key, url, json.dumps(payload, allow_nan=False)))

    def save_history_rows(self, table, rows):
        definitions = {
            "markets": ("market_history", ("ticker",)),
            "candles": ("candle_history", ("ts",)),
            "quotes": ("opening_quotes", ("ticker", "end_ts")),
        }
        if table not in definitions:
            raise ValueError(f"Unknown history table: {table}")
        if not rows:
            return
        target, keys = definitions[table]
        columns = ",".join(keys)
        placeholders = ",".join(["%s"] * len(keys))
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.executemany(
                    f"INSERT INTO research.{target}({columns},payload) "
                    f"VALUES ({placeholders},%s::jsonb) "
                    f"ON CONFLICT({columns}) DO UPDATE SET payload=excluded.payload",
                    [tuple(row[key] for key in keys) + (json.dumps(dict(row)),) for row in rows])

    def save_history(self, db):
        for table in ("markets", "candles", "quotes"):
            cursor = db.execute(f"SELECT * FROM {table}")
            while batch := cursor.fetchmany(1000):
                self.save_history_rows(table, batch)

    def snapshot(self, db):
        """Copy one consistent committed database snapshot into fresh local SQLite."""
        for table in ("markets", "candles", "quotes"):
            if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError("Snapshot destination must be empty")
        specs = (
            ("market_history", "markets",
             ("ticker", "open_ts", "close_ts", "strike", "expiration_value", "result",
              "settlement_ts", "source", "raw")),
            ("candle_history", "candles", ("ts", "low", "high", "open", "close", "volume")),
            ("opening_quotes", "quotes", ("ticker", "end_ts", "yes_bid", "yes_ask", "raw")),
        )
        counts = {}
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                with db:
                    for source, target, columns in specs:
                        cursor.execute(f"SELECT payload FROM research.{source}")
                        count = 0
                        while batch := cursor.fetchmany(1000):
                            payloads = [row[0] for row in batch]
                            if target == "quotes":
                                payloads = [repaired_quote(payload) for payload in payloads]
                            db.executemany(
                                f"INSERT INTO {target}({','.join(columns)}) "
                                f"VALUES ({','.join('?' for _ in columns)})",
                                [tuple(payload[column] for column in columns) for payload in payloads])
                            count += len(batch)
                        counts[target] = count
        return counts

    def captured_markets(self):
        """Read already-captured live observations only; never explicitly lock or modify live tables."""
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SELECT to_regclass('public.markets'), to_regclass('public.snapshots')")
                available = cursor.fetchone()
                if not all(available):
                    return None
                cursor.execute("""
                    SELECT m.ticker, m.open_time, m.close_time, m.result,
                           s.captured_at, s.spot, s.strike, s.yes_bid, s.yes_ask,
                           s.spot_time, s.spot_age_s
                    FROM public.markets m
                    LEFT JOIN LATERAL (
                        SELECT captured_at, spot, strike, yes_bid, yes_ask, spot_time, spot_age_s
                        FROM public.snapshots
                        WHERE ticker=m.ticker AND kind='open'
                          AND captured_at>=m.open_time AND captured_at<m.close_time
                          AND captured_at<=m.open_time + interval '180 seconds'
                          AND strike_known AND strike IS NOT NULL AND spot IS NOT NULL
                          AND spot_time IS NOT NULL AND spot_time<=captured_at
                          AND spot_age_s>=0 AND spot_age_s<=10
                        ORDER BY captured_at
                        LIMIT 1
                    ) s ON true
                    WHERE m.result IN ('yes','no') AND m.ticker LIKE 'KXBTC15M-%%'
                    ORDER BY m.open_time, m.ticker
                """)
                return cursor.fetchall()

    def save_results(self, run_id, rows, result, files):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                  INSERT INTO research.runs(run_id,payload) VALUES (%s,%s::jsonb)
                  ON CONFLICT(run_id) DO UPDATE SET payload=excluded.payload,updated_at=now()
                """, (run_id, json.dumps(result, allow_nan=False)))
                cursor.executemany("""
                  INSERT INTO research.features(run_id,ticker,payload) VALUES (%s,%s,%s::jsonb)
                  ON CONFLICT(run_id,ticker) DO UPDATE SET payload=excluded.payload
                """, [(run_id, row["ticker"], json.dumps(row, allow_nan=False)) for row in rows])
                cursor.executemany("""
                  INSERT INTO research.strategy_results(run_id,strategy,payload) VALUES (%s,%s,%s::jsonb)
                  ON CONFLICT(run_id,strategy) DO UPDATE SET payload=excluded.payload
                """, [(run_id, name, json.dumps(m)) for name, m in result["strategies"].items()])
                cursor.executemany("""
                  INSERT INTO research.regime_results(run_id,regime,strategy,payload)
                  VALUES (%s,%s,%s,%s::jsonb)
                  ON CONFLICT(run_id,regime,strategy) DO UPDATE SET payload=excluded.payload
                """, [(run_id, regime, name, json.dumps(m))
                      for regime, strategies in result["regimes"].items()
                      for name, m in strategies.items()])
                cursor.executemany("""
                  INSERT INTO research.artifacts(run_id,name,mime_type,content) VALUES (%s,%s,%s,%s)
                  ON CONFLICT(run_id,name) DO UPDATE SET mime_type=excluded.mime_type,content=excluded.content
                """, [(run_id, name, mime, Path(path).read_bytes()) for name, mime, path in files])

    def export(self, destination, run_id=None):
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        with self.connection:
            with self.connection.cursor() as cursor:
                if run_id is None:
                    cursor.execute("SELECT run_id FROM research.runs ORDER BY updated_at DESC,run_id LIMIT 1")
                    row = cursor.fetchone()
                    if not row:
                        raise ValueError("No completed research run to export")
                    run_id = row[0]
                cursor.execute("SELECT name,content FROM research.artifacts WHERE run_id=%s", (run_id,))
                artifacts = cursor.fetchall()
        if not artifacts:
            raise ValueError("No artifacts for selected run")
        for name, content in artifacts:
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Unsafe artifact path in research database")
            file = destination / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(bytes(content))
        return run_id

    def close(self):
        self.connection.close()
