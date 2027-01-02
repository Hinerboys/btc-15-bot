"""The bridge from bot.py to trader.py: decides what, if anything, is traded and keeps trading code out of the way.

TRADE_SIGNAL chooses the direction handed to the trader:
    off             the default: no new order is ever requested, the bot stays a paper predictor
    scorer          the bot's own UP, DOWN or STAY decision, unchanged
    spot_vs_strike  BTC against the market's strike: UP when spot is above it, DOWN when below, STAY when the strike
                    is unknown or spot is within SPOT_STRIKE_MIN_DISTANCE dollars (default 15) of it; each trade
                    requests the trader's CONTRACTS_PER_MARKET
Any other value is treated as off and logged as an error that names the variable. STAY never reaches the trader.
MAX_SECONDS_SINCE_OPEN (default 180): a decision made later than this after the market opened is skipped, so a
restart or an outage cannot trade a market that opened long ago.

Whether an order is real is decided only by trader.py and risk.py (LIVE exactly 1, credentials, no kill switch, no
halt, every entry guard); nothing here loosens them. trader is imported lazily and every entry point catches
Exception, so a missing package or a bug in trading code cannot stop predictions, grading or capture.
"""
import logging
import os
from settings_env import ALIASES, Environment
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import entry_filter
import late_entry

LOG = logging.getLogger("btc15.live_hook")
SIGNALS = ("off", "scorer", "spot_vs_strike")
DEFAULT_MIN_DISTANCE = Decimal(15)
DEFAULT_MAX_SECONDS = Decimal(180)
IMPORT_LOG_EVERY_S = 900.0     # a trader that cannot be imported is reported at once, then this often
_monotonic = time.monotonic
_import_logged = None
_trade_lock = threading.Lock()


def entry_mode(environ=None):
    env = Environment(environ)
    mode = (env.get("ENTRY_MODE") or "").strip().lower() or "single"
    if mode not in ("single", "scan"):
        LOG.error("trade hook | invalid ENTRY_MODE=%s: trading stays off", _clean(mode))
        return "invalid"
    return mode


def scan_config(environ=None):
    env = Environment(environ)
    try:
        start = int((env.get("LOCKOUT_START_S") or "5").strip())
        end = int((env.get("LOCKOUT_END_S") or "60").strip())
        interval = int((env.get("LOCKOUT_INTERVAL_S") or "5").strip())
        marks = tuple(int(part.strip()) for part in (env.get("BUY_MARKS_S") or "60").split(","))
        maximum = _positive("MAX_SECONDS_SINCE_OPEN", env, DEFAULT_MAX_SECONDS)
        if not 0 <= start < end <= 840 or interval < 1:
            raise ValueError("require 0 <= start < end <= 840 and interval >= 1")
        if (not marks or tuple(sorted(set(marks))) != marks
                or any(mark < 0 or mark > 840 or mark > maximum for mark in marks)):
            raise ValueError("buy marks must be increasing and at most MAX_SECONDS_SINCE_OPEN and 840")
        return start, end, interval, marks
    except ValueError as exc:
        LOG.error("trade hook | invalid LOCKOUT_START_S, LOCKOUT_END_S, LOCKOUT_INTERVAL_S or BUY_MARKS_S: %s; "
                  "trading stays off", _clean(exc))
        return None


def _clean(value, limit=120):
    return str(value).replace("\n", " ").replace("|", "/")[:limit]


def _lockout_max_cents(env, entry_cap):
    text = Environment(env).get("LOCKOUT_MAX_CENTS")
    if text is None:
        return entry_cap
    try:
        cents = int(text)
    except ValueError:
        pass
    else:
        if 1 <= cents <= 99:
            return cents
    raise ValueError("LOCKOUT_MAX_CENTS must be a whole number from 1 to 99, got %r" % text)


RISE_LOOKBACK_S = 30    # BTC_ENTRY_SKIP_RISE_CENTS compares the buy mark with the check this long before it


def _skip_rise_cents(env):
    """BTC_ENTRY_SKIP_RISE_CENTS: 0 (off) to 50. Raises ValueError for anything else."""
    text = (Environment(env).get("BTC_ENTRY_SKIP_RISE_CENTS") or "").strip()
    if not text:
        return 0
    try:
        cents = int(text)
    except ValueError:
        cents = -1
    if not 0 <= cents <= 50:
        raise ValueError("BTC_ENTRY_SKIP_RISE_CENTS must be a whole number from 0 to 50, got %r" % text)
    return cents


def _decimal(value):
    """A finite Decimal from an int, float or Decimal (not a bool, text or None), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    return number if number.is_finite() else None


def _positive(name, env, default):
    """The variable as a finite number above 0 (a Decimal); `default` when it is unset or empty."""
    text = (env.get(name) or "").strip()
    if not text:
        return default
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("%s must be a number above 0, got %r" % (name, text)) from None
    if not value.is_finite() or value <= 0:
        raise ValueError("%s must be a number above 0, got %r" % (name, text))
    return value


def settings(environ=None):
    """(signal, min_distance, max_seconds). A value that cannot be used turns trading off and is logged as an error
    naming the variable; it never falls back to a default. Never raises."""
    env = Environment(environ)
    signal = (env.get("TRADE_SIGNAL") or "").strip().lower() or "off"
    if signal not in SIGNALS:
        LOG.error("trade hook | TRADE_SIGNAL=%s is not one of %s: trading stays off", _clean(signal),
                  ", ".join(SIGNALS))
        return "off", DEFAULT_MIN_DISTANCE, DEFAULT_MAX_SECONDS
    if signal == "off":
        return signal, DEFAULT_MIN_DISTANCE, DEFAULT_MAX_SECONDS
    try:
        max_seconds = _positive("MAX_SECONDS_SINCE_OPEN", env, DEFAULT_MAX_SECONDS)
        min_distance = (_positive("SPOT_STRIKE_MIN_DISTANCE", env, DEFAULT_MIN_DISTANCE)
                        if signal == "spot_vs_strike" else DEFAULT_MIN_DISTANCE)
    except ValueError as exc:
        LOG.error("trade hook | %s: trading stays off", exc)
        return "off", DEFAULT_MIN_DISTANCE, DEFAULT_MAX_SECONDS
    return signal, min_distance, max_seconds


def choose(signal, decision, min_distance):
    """(direction, reason) for a signal other than off. direction is what the trader gets: with scorer the hook's own
    value unchanged, with spot_vs_strike UP or DOWN, and 'STAY' (with the reason) when nothing should be traded.
    strike_distance is spot minus strike (see bot.save), so a positive value means BTC is above the strike."""
    if signal == "scorer":
        own = decision.get("decision")
        if isinstance(own, str) and own.strip().upper() == "STAY":
            return "STAY", "stay"
        return own, None
    distance = _decimal(decision.get("strike_distance"))
    if distance is None:
        return "STAY", "no_strike"
    if abs(distance) < min_distance:
        return "STAY", "near_strike"
    return ("UP" if distance > 0 else "DOWN"), None


def _import_trader():
    import trader
    return trader


def _load_trader():
    """The trader module, or None when it cannot be imported (reported at once, then every IMPORT_LOG_EVERY_S)."""
    global _import_logged
    try:
        return _import_trader()
    except Exception as exc:  # a missing package, or a bug that breaks the import: predictions carry on without it
        now = _monotonic()
        if _import_logged is None or now - _import_logged >= IMPORT_LOG_EVERY_S:
            _import_logged = now
            LOG.error("trade hook | the trading code cannot be imported, so no order is placed or managed; "
                      "predictions continue | %s: %s", type(exc).__name__, _clean(exc))
        return None


def _skip(reason, ticker, signal, **fields):
    extra = "".join(" | %s=%s" % (k, _clean(v)) for k, v in fields.items())
    LOG.info("trade skip | reason=%s | ticker=%s | signal=%s%s", reason, _clean(ticker), signal, extra)


def on_decision(decision, environ=None):
    """Called by bot.hand_to_trader for every newly saved prediction. Returns the trader's EntryResult when the trader
    was called, else None. Never raises."""
    ticker = decision.get("ticker") if isinstance(decision, dict) else None
    try:
        env = os.environ if environ is None else environ
        if entry_mode(env) != "single":
            return None
        return _on_decision(decision, ticker, env)
    except Exception:
        LOG.exception("trade hook | failed | ticker=%s", _clean(ticker))
        return None


def _on_decision(decision, ticker, environ, *, shadow_observed=False):
    signal, min_distance, max_seconds = settings(environ)
    if signal == "off":
        return None
    if not isinstance(decision, dict):
        _skip("bad_decision", ticker, signal)
        return None
    context = dict(spot=decision.get("spot"), strike=decision.get("strike"))
    seconds = _decimal(decision.get("seconds_since_open"))
    if seconds is None or seconds < 0 or seconds > max_seconds:
        _skip("late_decision", ticker, signal, seconds_since_open=decision.get("seconds_since_open"), max=max_seconds,
              direction=choose(signal, decision, min_distance)[0],
              strike_distance=decision.get("strike_distance"), **context)
        return None
    direction, reason = choose(signal, decision, min_distance)
    if direction == "STAY":
        detail = {"strike_distance": decision.get("strike_distance"), "min": min_distance} \
            if signal == "spot_vs_strike" else {}
        if "strike_distance" not in detail:
            detail["strike_distance"] = decision.get("strike_distance")
        _skip(reason, ticker, signal, **detail, direction=direction, **context)
        return None
    if not shadow_observed and not entry_filter.allow(decision, direction, entry_filter.settings(environ)):
        return None
    trader = _load_trader()
    if trader is None:
        _skip("trader_unavailable", ticker, signal, direction=direction,
              strike_distance=decision.get("strike_distance"), **context)
        return None
    order = dict(decision, decision=direction)  # a copy: the caller's dict is never changed
    if signal == "spot_vs_strike":
        order.pop("contracts", None)
    order.pop("tier", None)
    result = trader.enter_decision(order)
    LOG.info("trade signal | ticker=%s | signal=%s | direction=%s | contracts_requested=%s | "
             "entry=%s | cap=%s | spot=%s | strike=%s | "
             "strike_distance=%s | result=%s%s",
             _clean(ticker), signal, _clean(direction), order.get("contracts", "default"),
             getattr(result, "entry", "unknown"), getattr(result, "cap", "unknown"),
             _clean(decision.get("spot")), _clean(decision.get("strike")),
             _clean(decision.get("strike_distance")), getattr(result, "status", None),
             "" if not getattr(result, "reason", "") else " (%s)" % _clean(result.reason))
    return result


class Scan:
    """Consume the capture loop's observations; never trade after a missing or late check."""

    def __init__(self, ticker, opened, clock, min_distance, max_seconds, rules, config=(5, 60, 5, (60,)),
                 submit=None, *, lockout_max_cents=None, filter_rules=None, skip_rise_cents=0):
        self.ticker, self.opened, self.clock = ticker, opened, clock
        self.min_distance, self.max_seconds, self.rules = min_distance, max_seconds, rules
        self.lockout_max_cents = rules.max_entry_cents if lockout_max_cents is None else lockout_max_cents
        start, end, interval, self.marks = config
        self.lock_checks = set(range(start, end + 1, interval))
        self.events = sorted(self.lock_checks | set(self.marks))
        self.index, self.done = 0, False
        self.submit = submit or self._submit
        self.filter_rules = entry_filter.settings() if filter_rules is None else filter_rules
        self.skip_rise_cents = skip_rise_cents
        self.quotes = {}                 # check second -> (yes_bid, yes_ask) for every check that was observed

    def _rise(self, mark, direction, price):
        """(rise, earlier check) for the side being bought: its price now minus its price at the latest observed
        check at or before mark - RISE_LOOKBACK_S. (None, None) when no such check was observed."""
        earlier = [second for second in self.quotes if second <= mark - RISE_LOOKBACK_S]
        if not earlier:
            return None, None
        second = max(earlier)
        bid, ask = self.quotes[second]
        return price - (ask if direction == "UP" else 1 - bid), second

    def _stop(self, reason, **fields):
        self.done = True
        _skip(reason, self.ticker, "spot_vs_strike", **fields)

    def observe(self, row, began):
        if self.done:
            return
        mark = self.events[self.index]
        if began < self.opened + mark:
            return
        seconds = began - self.opened
        allowance = min(2, self.events[self.index + 1] - mark) if self.index + 1 < len(self.events) else 2
        if seconds >= mark + allowance:
            self._stop("scan_missing_check", seconds=mark)
            return
        now = self.clock.now()
        if now.timestamp() - self.opened >= mark + allowance:
            self._stop("scan_missing_check", seconds=mark)
            return
        spot, strike = _decimal(row.get("spot")), _decimal(row.get("strike"))
        bid, ask = _decimal(row.get("yes_bid")), _decimal(row.get("yes_ask"))
        captured, spot_at = row.get("captured_at"), row.get("spot_time")
        if (spot is None or strike is None or spot <= 0 or strike <= 0
                or bid is None or ask is None or not 0 < bid < ask < 1
                or not isinstance(captured, datetime) or not isinstance(spot_at, datetime)):
            self._stop("scan_data_unavailable", seconds=mark)
            return
        spot_age = (now - spot_at).total_seconds()
        quote_age = (now - captured).total_seconds()
        if not (0 <= spot_age <= self.rules.max_spot_age_s and 0 <= quote_age <= self.rules.max_quote_age_s):
            self._stop("scan_stale_data", seconds=mark)
            return
        self.quotes[mark] = (bid, ask)
        distance = spot - strike
        direction = "UP" if distance > 0 else "DOWN"
        price = ask if direction == "UP" else 1 - bid
        lockout = mark in self.lock_checks and price * 100 > self.lockout_max_cents
        eligible = (not lockout and abs(distance) >= self.min_distance
                    and self.rules.min_entry_cents <= price * 100 <= self.rules.max_entry_cents)
        rose = False
        if eligible and self.skip_rise_cents and mark in self.marks:
            rise, earlier = self._rise(mark, direction, price)
            side = "yes" if direction == "UP" else "no"
            if rise is None:
                LOG.info("trade rise check | ticker=%s | reason=entry_skip_rise_missing | seconds=%s | side=%s | "
                         "no check at or before %ss | allowed", _clean(self.ticker), mark, side, mark - RISE_LOOKBACK_S)
            elif rise * 100 >= self.skip_rise_cents:
                rose, eligible = True, False
                _skip("entry_skip_rise", self.ticker, "spot_vs_strike", seconds=mark, side=side,
                      price_cents=price * 100, earlier_seconds=earlier, rise_cents=rise * 100,
                      limit_cents=self.skip_rise_cents)
        if mark in self.marks and (eligible or self.filter_rules.mode == "shadow"):
            opened = datetime.fromtimestamp(self.opened, timezone.utc)
            decision = dict(ticker=self.ticker, decision=direction, spot=spot, strike=strike,
                            strike_distance=distance, yes_bid=bid, yes_ask=ask, book_at=captured,
                            spot_time=spot_at, seconds_since_open=seconds, decided_at=now,
                            open_time=opened, close_time=opened + timedelta(minutes=15))
            if eligible:
                self.done = True
                decision["scan_deadline"] = self.opened + mark + allowance
                self.submit(dict(decision) if self.filter_rules.mode == "shadow" else decision, mark)
            if self.filter_rules.mode == "shadow":
                entry_filter.allow(decision, direction, self.filter_rules, mark=mark, eligible=eligible)
            if eligible:
                return
        if rose and self.index + 1 == len(self.events):
            self.done = True              # entry_skip_rise was already logged as this market's reason
            return
        if lockout:
            self._stop("scan_lockout", seconds=mark, side="yes" if direction == "UP" else "no",
                       price_cents=price * 100, lockout_max_cents=self.lockout_max_cents)
            return
        self.index += 1
        if self.index == len(self.events):
            self._stop("scan_no_qualifying_entry", seconds=mark)

    def _submit(self, decision, mark):
        def place():
            try:
                with _trade_lock:
                    now = self.clock.now()
                    seconds = now.timestamp() - self.opened
                    if now.timestamp() >= decision["scan_deadline"] or seconds > self.max_seconds:
                        _skip("scan_entry_late", self.ticker, "spot_vs_strike", seconds=seconds)
                        return
                    decision["decided_at"] = now
                    decision["seconds_since_open"] = seconds
                    decision["spot_age_s"] = (now - decision["spot_time"]).total_seconds()
                    _on_decision(decision, self.ticker, os.environ, shadow_observed=self.filter_rules.mode == "shadow")
            except Exception:
                LOG.exception("trade hook | scan entry failed | ticker=%s", _clean(self.ticker))
        threading.Thread(target=place, name="scan-entry", daemon=True).start()

    def finish(self):
        if not self.done:
            self._stop("scan_missing_check", seconds=self.events[self.index])


def new_scan(ticker, opened, clock, config):
    if config is None:
        return None
    signal, minimum, maximum = settings()
    if signal != "spot_vs_strike":
        if signal != "off":
            LOG.error("trade hook | ENTRY_MODE=scan requires TRADE_SIGNAL=spot_vs_strike: trading stays off")
        return None
    try:
        import risk
        rules = risk.Settings.from_env()
        lockout_max_cents = _lockout_max_cents(os.environ, rules.max_entry_cents)
        skip_rise_cents = _skip_rise_cents(os.environ)
    except ValueError as exc:
        LOG.error("trade hook | invalid scan settings: %s; trading stays off", _clean(exc))
        return None
    return Scan(ticker, opened, clock, minimum, maximum, rules, config=config,
                lockout_max_cents=lockout_max_cents, skip_rise_cents=skip_rise_cents)


def enter_late(ticker, close, verdict, settings):
    with _trade_lock:
        import feeds
        import trader
        return trader.get_trader().enter_late(ticker, close, verdict, settings, capture_now=feeds.CLOCK.epoch())


def manage():
    """trader.manage(), once per bot cycle and whatever TRADE_SIGNAL is, so orders already on Kalshi are still
    cancelled and reconciled after the signal is switched off. Never raises. Returns the trader's summary, or None."""
    try:
        with _trade_lock:
            trader = _load_trader()
            return None if trader is None else trader.manage()
    except Exception:
        LOG.exception("trade hook | manage failed")
        return None


def startup():
    """Log once at boot what trading is set up to do, so the Railway log shows it. Never raises."""
    try:
        signal, min_distance, max_seconds = settings()
        fields = {"TRADE_SIGNAL": signal}
        mode = entry_mode()
        fields["ENTRY_MODE"] = mode
        if mode == "scan":
            config = scan_config()
            if config is not None:
                start, end, interval, marks = config
                fields.update(LOCKOUT_START_S=start, LOCKOUT_END_S=end, LOCKOUT_INTERVAL_S=interval,
                              BUY_MARKS_S=",".join(str(mark) for mark in marks))
        if signal != "off":
            fields["MAX_SECONDS_SINCE_OPEN"] = max_seconds
        if signal == "spot_vs_strike":
            fields["SPOT_STRIKE_MIN_DISTANCE"] = min_distance
        rules = None
        trader = _load_trader()
        if trader is None:
            fields["mode"] = "trader_unavailable"
        else:
            try:
                with _trade_lock:
                    instance = trader.get_trader()

                rules = instance.settings
                fields["mode"] = "live" if rules.live else "paper"
            except ValueError as exc:
                fields["mode"] = "invalid_settings"
                LOG.error("trade hook | %s: no order is placed until it is fixed", _clean(exc))
        if mode == "scan":
            try:
                threshold = _lockout_max_cents(os.environ, rules.max_entry_cents if rules else None)
            except ValueError as exc:
                threshold = "invalid"
                LOG.error("trade hook | %s; trading stays off", _clean(exc))
            fields["LOCKOUT_MAX_CENTS"] = "unavailable" if threshold is None else threshold
            try:
                rise = _skip_rise_cents(os.environ)
            except ValueError as exc:
                rise = "invalid"
                LOG.error("trade hook | %s; trading stays off", _clean(exc))
            fields["BTC_ENTRY_SKIP_RISE_CENTS"] = rise or "off"
        fields["kalshi_key"] = ("set" if os.environ.get("KALSHI_API_KEY_ID")
                                and os.environ.get("KALSHI_PRIVATE_KEY") else "missing")
        fields.update(entry_filter.settings().describe())
        LOG.info("trade setup | %s | Early=%s/%s | skip filter=%s | rise skip=%s | Kalshi key=%s",
                 fields["mode"], signal, mode, fields["SKIP_FILTER"], fields.get("BTC_ENTRY_SKIP_RISE_CENTS", "off"),
                 fields["kalshi_key"])
        LOG.debug("trade hook | %s", " | ".join(f"{ALIASES.get(key, key)}={value}" for key, value in fields.items()))
        late_fields = {}
        try:
            late = late_entry.Settings.from_env()
            late_fields = late.describe()
        except ValueError as exc:
            LOG.error("trade late rules | invalid settings: %s; late entry disabled", _clean(exc))
        else:
            LOG.info("trade late setup | BTC_LATE_MODE=%s | Late 80=%s | Late 70=%s | Sniper=%s | "
                     "BTC_LATE_PRICE_BUFFER_CENTS=%d | Late 80 antispike=%s | Late 80 flagged side=%s", late.mode,
                     late.contracts_80 if late.leader.enabled else "off",
                     late.contracts_70 if late.leader70.enabled else "off",
                     late.contracts_sniper if late.sniper.enabled else "off", late.price_buffer_cents,
                     "%s (%s)" % (late.antispike_cents, late.antispike_scope) if late.antispike_cents else "off",
                     "on" if late.skip_flagged_side else "off")
            LOG.debug("trade late rules | %s", " | ".join("%s=%s" % kv for kv in late.describe().items()))
        if rules is not None:
            LOG.info("trade safety | Early size=%s | kill switch=%s | daily loss limit=%s | deploy loss limit=%s",
                     rules.contracts, "on" if rules.kill_switch else "off",
                     rules.daily_loss_limit or "off", rules.deploy_loss_limit or "off")
            LOG.debug("trade rules | %s", " | ".join("%s=%s" % kv for kv in rules.describe(canonical=True).items()))
            with _trade_lock:
                instance.initialize()
                instance.record_settings({"Entry and skip filter": fields, "Late entry": late_fields,
                                          "Safety": rules.describe(canonical=True)})
                instance.log_totals()
            instance.start_allocator_keeper()
    except Exception:
        LOG.exception("trade hook | startup report failed")
