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


if __name__ == "__main__":
    unittest.main()
