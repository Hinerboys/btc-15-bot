import logging
from datetime import datetime

import pytest

import log_config


@pytest.mark.parametrize(("stamp", "expected"), [
    ("2026-12-30T03:25:09.620+00:00", "2026-12-29 19:25:09,620 PST"),
    ("2026-07-01T02:25:09.007+00:00", "2026-06-30 19:25:09,007 PDT"),
])
def test_shared_log_setup_formats_pacific_time_without_changing_the_timestamp(monkeypatch, stamp, expected):
    options = {}
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: options.update(kwargs))
    log_config.configure_logging()
    [handler] = options["handlers"]
    created = datetime.fromisoformat(stamp).timestamp()
    for name in ("btc15.bot", "btc15.capture", "btc15.trader", "btc15.late"):
        record = logging.LogRecord(name, logging.INFO, __file__, 1, "started", (), None)
        record.created = created
        assert handler.format(record) == expected + " started"
        assert record.created == created
