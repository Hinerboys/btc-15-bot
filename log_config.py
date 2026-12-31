"""Pacific display timestamps for the bot's logs."""
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo


PACIFIC = ZoneInfo("America/Los_Angeles")
PROCESS_STARTED_AT = time.time()


class PacificFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        local = datetime.fromtimestamp(record.created, PACIFIC)
        if datefmt:
            return local.strftime(datefmt)
        return f"{local:%Y-%m-%d %H:%M:%S},{local.microsecond // 1000:03d} {local:%Z}"


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(PacificFormatter("%(asctime)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
