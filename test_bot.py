from datetime import datetime, timedelta, timezone

import bot
import feeds

T0 = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def test_due_window():
    m = {"open_time": T0, "close_time": T0 + timedelta(minutes=15)}
    assert not bot.due(m, T0 + timedelta(seconds=30))
    assert bot.due(m, T0 + timedelta(minutes=1))
    assert not bot.due(m, T0 + timedelta(minutes=15))


def test_price_changes_and_missing_data():
    closes = {T0 - timedelta(minutes=n): 100.0 + n for n in range(0, 70)}
    now = T0 + timedelta(seconds=10)
    changes, rng = feeds.price_changes(closes, now)
    assert changes == [-5.0, -10.0, -15.0, -30.0, -60.0]
    assert rng is not None and rng > 0
    assert feeds.price_changes({}, now) == ([None] * 5, None)


def test_normalize():
    m = feeds.normalize({"ticker": "T", "open_time": "2026-12-24T12:00:00Z", "close_time": "2026-12-24T12:15:00Z",
                         "floor_strike": 87000, "result": "", "status": "active"})
    assert m["result"] is None and m["close_time"] == T0 + timedelta(minutes=15)
