"""Non-blocking inputs and entry decisions for the optional skip filter."""
import logging
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache

import capture_config as cfg
import feeds
import store
from settings_env import Environment

LOG = logging.getLogger("btc15.live_hook")
MINUTE = timedelta(minutes=1)
MARKET = timedelta(minutes=cfg.MARKET_MINUTES)
SINGLE_MARK_S = 60
PREFETCH_LEAD_S = 6
ENV = {
    "SKIP_FILTER": "off",
    "SKIP_FILTER_MISSING": "trade",
    "SKIP_STREAK_MIN": "3",
    "SKIP_RANGE_HOURS": "3",
    "SKIP_RANGE_PCT": "20",
    "SKIP_TREND_USD": "150",
}


@dataclass(frozen=True)
class Settings:
    mode: str
    missing: str
    streak_min: int
    range_minutes: int
    range_pct: Decimal
    trend_usd: Decimal

    @property
    def candle_minutes(self):
        return max(self.range_minutes if self.range_pct else 0, 61 if self.trend_usd else 0,
                   1 if self.streak_min else 0)

    def describe(self):
        return dict(zip(ENV, (self.mode, self.missing, self.streak_min,
                              Decimal(self.range_minutes) / 60, self.range_pct, self.trend_usd)))


def settings(environ=None):
    env = Environment(environ)
    return _settings(tuple((env.get(k) or "").strip().lower() or default for k, default in ENV.items()))


@lru_cache(maxsize=32)
def _settings(values):
    mode, missing = values[:2]
    try:
        if mode not in ("off", "shadow", "on"):
            raise ValueError("SKIP_FILTER must be off, shadow or on")
        if missing not in ("trade", "skip"):
            raise ValueError("SKIP_FILTER_MISSING must be trade or skip")
        numbers = []
        for name, text, maximum in zip(tuple(ENV)[2:], values[2:], (2_147_483_647, Decimal(299) / 60, 100, None)):
            try:
                number = Decimal(text)
            except InvalidOperation:
                number = Decimal("NaN")
            if not number.is_finite() or number < 0 or (maximum is not None and number > maximum):
                raise ValueError("%s is outside its supported nonnegative range" % name)
            numbers.append(number)
        streak, hours, pct, trend = numbers
        minutes = hours * 60
        if streak != int(streak):
            raise ValueError("SKIP_STREAK_MIN must be a whole number")
        if hours and minutes < 1:
            raise ValueError("SKIP_RANGE_HOURS must be zero or at least one minute")
        return Settings(mode, missing, int(streak), round(minutes), pct, trend)
    except ValueError as exc:
        LOG.error("trade hook | %s%s", exc, "; trading stays off" if mode != "off" else "")
        return Settings("off" if mode == "off" else "invalid", "trade", 0, 0, Decimal(0), Decimal(0))


class Inputs:
    def __init__(self):
        self.candles = None
        self.markets = {}
        self.close_spot = None

    def observe_close(self, spot, opened):
        if (spot is not None and 0 <= spot.age_at(opened) <= cfg.SPOT_MAX_AGE_S
                and (self.close_spot is None or spot.time > self.close_spot.time)):
            self.close_spot = spot


_inputs = {}
_lock = threading.Lock()


def _background(name, target):
    threading.Thread(target=target, name=name, daemon=True).start()


def prepare(opened, mark, rules, clock=feeds.CLOCK, *, force=False):
    """Start at most one history preload per market, even when both loops see it. force preloads even when the
    Early filter itself is off (the Late 80 flagged-side gate uses the same inputs)."""
    if (rules.mode not in ("shadow", "on") and not (force and rules.mode == "off")) or not rules.candle_minutes:
        return None
    deadline = opened.timestamp() + mark
    with _lock:
        for old in tuple(_inputs):
            if old < opened - 2 * MARKET:
                del _inputs[old]
        if opened in _inputs:
            return _inputs[opened]
        if clock.epoch() >= deadline:
            return None
        inputs = _inputs[opened] = Inputs()

    def ready():
        while (wait := deadline - PREFETCH_LEAD_S - clock.epoch()) > 0:
            time.sleep(wait)
        return clock.epoch() < deadline

    def candles():
        if ready():
            at = clock.now()
            try:
                data = feeds.minute_candles(now=at, minutes=rules.candle_minutes, timeout=PREFETCH_LEAD_S)
                inputs.candles = (at, data)
            except feeds.FeedError as exc:
                LOG.warning("skip_filter_prefetch | %s | %s", opened, exc)

    def markets():
        if ready():
            try:
                conn = store.connect(connect_timeout=3, statement_timeout_ms=3000)
                try:
                    inputs.markets = store.entry_filter_markets(conn, opened, rules.streak_min)
                finally:
                    conn.close()
            except Exception:
                LOG.exception("skip_filter_prefetch | %s | market history unavailable", opened)

    _background("skip-filter-candles", candles)
    if rules.streak_min:
        _background("skip-filter-markets", markets)
    return inputs


def _streak(inputs, opened, direction, minimum):
    count, source = 0, "official"
    for i in range(minimum):
        closed = opened - i * MARKET
        result, strike = inputs.markets.get(closed, (None, None))
        if i == 0 and result not in ("yes", "no") and strike is not None:
            spot = inputs.close_spot.price if inputs.close_spot is not None else None
            if spot is None and inputs.candles is not None:
                fetched_at, candles = inputs.candles
                candle = candles.get(opened - MINUTE) if fetched_at >= opened else None
                spot = candle.close if candle is not None else None
            if spot is not None:
                result, source = ("yes" if spot >= strike else "no"), "provisional"
        if result not in ("yes", "no"):
            return None, source if source == "provisional" else "unknown"
        if result != ("yes" if direction == "UP" else "no"):
            break
        count += 1
    return count, source


def _metrics(rules, inputs, at, spot):
    range_pct = trend = None
    if inputs.candles is None or spot is None or spot <= 0 or at is None:
        return range_pct, trend
    _, candles = inputs.candles
    minute = at.replace(second=0, microsecond=0)
    if rules.range_minutes and rules.range_pct:
        window = [candles.get(minute - i * MINUTE) for i in range(1, rules.range_minutes + 1)]
        if all(candle is not None for candle in window):
            if minute in candles:
                window.append(candles[minute])
            low = min(spot, *(c.low for c in window))
            high = max(spot, *(c.high for c in window))
            range_pct = (spot - low) * 100 / (high - low) if high > low else Decimal(50)
    if rules.trend_usd:
        past = candles.get(minute - 61 * MINUTE)  # close at or before the hour-ago timestamp
        if past is not None:
            trend = spot - past.close
    return range_pct, trend


def _db_write(name, operation, *args):
    def write():
        try:
            conn = store.connect(connect_timeout=3, statement_timeout_ms=3000)
            try:
                operation(conn, *args)
            finally:
                conn.close()
        except Exception:
            LOG.exception("%s write failed | %s", name, args[0])

    _background(name, write)


def evaluate(direction, rules, inputs, opened, at, spot):
    """The filter's parts for `direction` (UP or DOWN) at `at` and `spot`:
    (fired, missing, streak, source, range_pct, trend). Pure: it only reads already fetched inputs."""
    inputs = inputs or _inputs.get(opened) or Inputs()
    streak, source = (_streak(inputs, opened, direction, rules.streak_min) if rules.streak_min and opened
                      else (None, "unknown" if rules.streak_min else "disabled"))
    range_pct, trend = _metrics(rules, inputs, at, spot)
    checks = [
        ("streak", rules.streak_min, streak, streak is not None and streak >= rules.streak_min),
        ("range", rules.range_minutes and rules.range_pct, range_pct, range_pct is not None and (
            range_pct >= 100 - rules.range_pct if direction == "UP" else range_pct <= rules.range_pct)),
        ("trend", rules.trend_usd, trend, trend is not None and (
            trend > rules.trend_usd if direction == "UP" else trend < -rules.trend_usd)),
    ]
    fired = [name for name, enabled, _, hit in checks if enabled and hit]
    missing = [name for name, enabled, value, _ in checks if enabled and value is None]
    return fired, missing, streak, source, range_pct, trend


def allow(decision, direction, rules, inputs=None, *, mark=None, eligible=True):
    if rules.mode == "off" or direction not in ("UP", "DOWN"):
        return True
    if rules.mode == "invalid":
        return False
    ticker, at, opened = (decision.get(key) for key in ("ticker", "decided_at", "open_time"))
    fired, missing, streak, source, range_pct, trend = evaluate(
        direction, rules, inputs, opened, at, feeds.to_decimal(decision.get("spot")))
    reasons = fired + ["missing_" + name for name in missing if rules.missing == "skip"]
    action = "skip" if rules.mode == "on" and reasons else "trade"
    shadow = rules.mode == "shadow"
    detail = ("direction=%s | streak=%s(%s) | range_pct=%s | trend_1h=$%s | fired=%s%s%s | mode=%s | action=%s"
              % (direction, streak, source, range_pct, trend, fired,
                 " | skip_filter_missing=%s" % ",".join(missing) if missing else "",
                 " | would_skip=%s | buy_mark_s=%s | entry_eligible=%s" % (
                     str(bool(reasons)).lower(), mark, str(eligible).lower()) if shadow else "",
                 rules.mode, action))
    LOG.info("trade filter | %s | %s", ticker, detail)
    if action == "skip":
        _db_write("skip-filter-log", store.log_skip, ticker, "skip_filter:" + ",".join(reasons),
                  detail, at or feeds.CLOCK.now())
    elif shadow:
        _db_write("skip-filter-shadow", store.save_shadow_verdict, ticker, at or feeds.CLOCK.now(),
                  mark, eligible, direction, bool(reasons), fired, missing, streak, source, range_pct, trend)
    return action == "trade"
