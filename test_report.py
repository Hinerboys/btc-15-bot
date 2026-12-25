import sqlite3
from contextlib import closing

import psycopg2
import pytest

import report
from pgtest import conn, db_url  # noqa: F401


@pytest.fixture(params=["sqlite", "postgres"])
def database(request, tmp_path):
    if request.param == "sqlite":
        path = tmp_path / "results.db"
        writer = sqlite3.connect(path)
        url = "sqlite:///" + str(path)
        placeholder = "?"
    else:
        writer = request.getfixturevalue("conn")
        url = request.getfixturevalue("db_url")
        placeholder = "%s"
    cur = writer.cursor()
    cur.execute("CREATE TABLE predictions (decision TEXT, correct INTEGER, decided_at TEXT)")
    cur.execute("CREATE TABLE trader_orders (mode TEXT, status TEXT, direction TEXT, filled NUMERIC, "
                "cost NUMERIC, fees NUMERIC, pnl NUMERIC, created_at TEXT)")
    cur.execute("CREATE TABLE skip_log (reason TEXT, n INTEGER, first_at TEXT)")
    for table, data in (
        ("predictions", [("UP", 1, "2026-12-25T07:59:00Z"), ("DOWN", 0, "2026-12-25T08:00:00Z"),
                         ("STAY", None, "2026-12-25T08:01:00Z"), ("UP", None, "2026-12-25T08:02:00Z")]),
        ("trader_orders", [("live", "filled", "UP", 1, ".5", ".01", ".49", "2026-12-25T07:59:00Z"),
                           ("live", "filled", "DOWN", 1, ".5", ".01", "-.51", "2026-12-25T08:00:00Z"),
                           ("live", "partial", "UP", ".5", None, None, None, "2026-12-25T08:01:00Z"),
                           ("paper", "paper", "UP", 0, None, None, None, "2026-12-25T08:02:00Z")]),
        ("skip_log", [("spot_stale", 3, "2026-12-25T07:59:00Z")]),
    ):
        cur.executemany("INSERT INTO %s VALUES (%s)" % (table, ",".join([placeholder] * len(data[0]))), data)
    writer.commit()
    cur.close()
    yield url
    if request.param == "sqlite":
        writer.close()


def test_report_daily_overall_and_readonly(database):
    with closing(report.connect(database)) as reader:
        text = report.render(reader)
        previous = text.split("2026-12-24\n", 1)[1].split("\n2026-12-25", 1)[0]
        assert "predictions: UP=1, DOWN=0, STAY=0" in previous
        assert "100.00% (1/1)" in previous and "pnl=$0.4900" in previous
        overall = text.split("\nOverall\n", 1)[1]
        assert "predictions: UP=2, DOWN=1, STAY=1" in overall
        assert "graded UP/DOWN accuracy: 50.00% (1/2)" in overall
        assert "all: filled=3, cost=$1.0000 (unknown=2), fees=$0.0200 (unknown=2), pnl=$-0.0200 (unknown=2)" in overall
        assert "50.00% (1/2); pending pnl=1" in overall
        assert "paper/paper=1" in overall and "spot_stale=3" in overall
        assert "Trade skip reasons and TRADE_SIGNAL source are only in logs" in overall
        with pytest.raises((sqlite3.OperationalError, psycopg2.errors.ReadOnlySqlTransaction)):
            cur = reader.cursor()
            try:
                cur.execute("DELETE FROM predictions")
            finally:
                cur.close()
    with closing(report.connect(database)) as reader:
        assert len(report.rows(reader, "SELECT * FROM predictions")) == 4


def test_empty_database_and_missing_file(tmp_path, capsys):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    assert report.main(["--database-url", "sqlite:///" + str(path)]) == 0
    assert "Tables not present:" in capsys.readouterr().out
    missing = tmp_path / "missing.db"
    assert report.main(["--database-url", "sqlite:///" + str(missing)]) == 1
    assert not missing.exists()
    assert "No data was written" in capsys.readouterr().err


@pytest.mark.parametrize("value, expected", [
    ("2026-07-01T06:59:00Z", "2026-06-30"), ("2026-07-01T07:00:00Z", "2026-07-01"),
    ("2026-12-25T00:00:00-08:00", "2026-12-25"),
])
def test_la_day_handles_dst_and_offsets(value, expected):
    assert report.day(value) == expected
