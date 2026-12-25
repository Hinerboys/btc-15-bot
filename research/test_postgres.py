import json
import tempfile
import unittest
from pathlib import Path

from research.postgres import ResearchStore


class Cursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.connection.queries.append((sql, params))

    def executemany(self, sql, params):
        self.connection.queries.append((sql, params))

    def fetchone(self):
        return self.connection.one

    def fetchall(self):
        return self.connection.all

    def fetchmany(self, size):
        rows = self.connection.all[:size]
        self.connection.all = self.connection.all[size:]
        return rows


class Connection:
    def __init__(self):
        self.queries = []
        self.one = None
        self.all = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return Cursor(self)

    def close(self):
        pass


class PostgresTests(unittest.TestCase):
    def test_schema_and_queries_never_touch_public_tables(self):
        from research.backfill import connect
        with tempfile.TemporaryDirectory() as tmp:
            connection = Connection()
            store = ResearchStore(connection)
            store.put_response("key", "https://example.org", {"markets": []})
            self.assertIsNone(store.get_response("key"))
            db = connect(Path(tmp)/"history.sqlite")
            store.save_history(db)
            store.save_results("run", [], {"strategies": {}, "regimes": {}}, [])
            statements = "\n".join(query for query, _ in connection.queries)
            self.assertNotIn("public.", statements)
            self.assertNotIn("SET search_path", statements)
            self.assertIn("CREATE SCHEMA IF NOT EXISTS research", statements)
            self.assertIn("INSERT INTO research.runs", statements)
            self.assertIn("ON CONFLICT", statements)
            params = connection.queries[1][1]
            self.assertEqual(json.loads(params[2]), {"markets": []})
            db.close()

    def test_export_and_path_safety(self):
        connection = Connection()
        store = ResearchStore(connection)
        connection.one = ("run",)
        with tempfile.TemporaryDirectory() as tmp:
            connection.all = [("REPORT.md", b"Offline research report"),
                              ("charts/test.svg", b"<svg/>")]
            self.assertEqual(store.export(tmp), "run")
            self.assertEqual((Path(tmp)/"REPORT.md").read_text(), "Offline research report")
            connection.all = [("../escape", b"unsafe")]
            with self.assertRaises(ValueError):
                store.export(tmp)

    def test_snapshot_is_read_only_repeatable_and_does_not_read_production(self):
        from research.backfill import connect
        with tempfile.TemporaryDirectory() as tmp:
            connection = Connection()
            store = ResearchStore(connection)
            db = connect(Path(tmp)/"history.sqlite")
            result = store.snapshot(db)
            self.assertEqual(result, {"markets": 0, "candles": 0, "quotes": 0})
            query = "\n".join(q for q, _ in connection.queries[1:])
            self.assertIn("REPEATABLE READ READ ONLY", query)
            self.assertNotIn("public.", query)
            db.execute("INSERT INTO candles VALUES (1,1,1,1,1,1)")
            with self.assertRaises(ValueError):
                store.snapshot(db)
            db.close()

    def test_production_capture_query_is_read_only(self):
        connection = Connection()
        store = ResearchStore(connection)
        connection.one = ("markets", "snapshots")
        store.captured_markets()
        query = "\n".join(q for q, _ in connection.queries[1:])
        self.assertIn("REPEATABLE READ READ ONLY", query)
        self.assertIn("FROM public.markets", query)
        self.assertIn("FROM public.snapshots", query)
        self.assertNotIn("UPDATE", query)
        self.assertNotIn("INSERT", query)


if __name__ == "__main__":
    unittest.main()
