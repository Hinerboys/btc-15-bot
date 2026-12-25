"""The bridge from bot.py to trader.py: decides what, if anything, is traded and keeps trading code out of the way.

TRADE_SIGNAL chooses the direction handed to the trader:
    off             the default: no new order is ever requested, the bot stays a paper predictor
    scorer          the bot's own UP, DOWN or STAY decision, unchanged
    spot_vs_strike  BTC against the market's strike: UP when spot is above it, DOWN when below, STAY when the strike
                    is unknown or spot is within SPOT_STRIKE_MIN_DISTANCE dollars (default 15) of it. The size grows
                    with the gap (see SIZE_TIERS): 1 contract from the minimum distance, 2 from $25, 3 from $35, 4
                    from $50 and 5 from $65, never more than the trader's CONTRACTS_PER_MARKET cap
Any other value is treated as off and logged as an error that names the variable. STAY never reaches the trader.
MAX_SECONDS_SINCE_OPEN (default 180): a decision made later than this after the market opened is skipped, so a
restart or an outage cannot trade a market that opened long ago.

Whether an order is real is decided only by trader.py and risk.py (LIVE exactly 1, credentials, no kill switch, no
halt, every entry guard); nothing here loosens them. trader is imported lazily and every entry point catches
Exception, so a missing package or a bug in trading code cannot stop predictions, grading or capture.
"""
import logging
import os
import time
from decimal import Decimal, InvalidOperation

LOG = logging.getLogger("btc15.live_hook")
SIGNALS = ("off", "scorer", "spot_vs_strike")
DEFAULT_MIN_DISTANCE = Decimal(15)
DEFAULT_MAX_SECONDS = Decimal(180)
# (smallest |spot - strike| in dollars, contracts) for spot_vs_strike, largest first. Below every tier: 1 contract.
SIZE_TIERS = ((Decimal(65), 5), (Decimal(50), 4), (Decimal(35), 3), (Decimal(25), 2))
IMPORT_LOG_EVERY_S = 900.0     # a trader that cannot be imported is reported at once, then this often
_monotonic = time.monotonic
_import_logged = None


def _clean(value, limit=120):
    return str(value).replace("\n", " ").replace("|", "/")[:limit]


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
    env = os.environ if environ is None else environ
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


def contracts_for(distance):
    """Contracts to request for a spot_vs_strike trade with this spot - strike gap (the trader caps it)."""
    gap = abs(distance)
    return next((n for threshold, n in SIZE_TIERS if gap >= threshold), 1)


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
        return _on_decision(decision, ticker, os.environ if environ is None else environ)
    except Exception:
        LOG.exception("trade hook | failed | ticker=%s", _clean(ticker))
        return None


def _on_decision(decision, ticker, environ):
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
    trader = _load_trader()
    if trader is None:
        _skip("trader_unavailable", ticker, signal, direction=direction,
              strike_distance=decision.get("strike_distance"), **context)
        return None
    order = dict(decision, decision=direction)  # a copy: the caller's dict is never changed
    if signal == "spot_vs_strike":
        order["tier"] = order["contracts"] = contracts_for(_decimal(decision.get("strike_distance")))
    else:
        order.pop("tier", None)
    result = trader.enter_decision(order)
    LOG.info("trade signal | ticker=%s | signal=%s | direction=%s | contracts_requested=%s | tier=%s | "
             "entry=%s | cap=%s | spot=%s | strike=%s | "
             "strike_distance=%s | result=%s%s",
             _clean(ticker), signal, _clean(direction), order.get("contracts", "default"),
             order.get("tier", "scorer"), getattr(result, "entry", "unknown"), getattr(result, "cap", "unknown"),
             _clean(decision.get("spot")), _clean(decision.get("strike")),
             _clean(decision.get("strike_distance")), getattr(result, "status", None),
             "" if not getattr(result, "reason", "") else " (%s)" % _clean(result.reason))
    return result


def manage():
    """trader.manage(), once per bot cycle and whatever TRADE_SIGNAL is, so orders already on Kalshi are still
    cancelled and reconciled after the signal is switched off. Never raises. Returns the trader's summary, or None."""
    try:
        trader = _load_trader()
        return None if trader is None else trader.manage()
    except Exception:
        LOG.exception("trade hook | manage failed")
        return None


def startup():
    """Log once at boot what trading is set up to do, so the Railway log shows it. Never raises."""
    try:
        signal, min_distance, max_seconds = settings()
        fields = ["TRADE_SIGNAL=%s" % signal]
        if signal != "off":
            fields.append("MAX_SECONDS_SINCE_OPEN=%s" % max_seconds)
        if signal == "spot_vs_strike":
            fields.append("SPOT_STRIKE_MIN_DISTANCE=%s" % min_distance)
            fields.append("size_tiers=%s" % ",".join("$%s:%d" % tier for tier in reversed(SIZE_TIERS)))
        rules = None
        trader = _load_trader()
        if trader is None:
            fields.append("mode=trader_unavailable")
        else:
            try:
                instance = trader.get_trader()
                rules = instance.settings
                fields.append("mode=%s" % ("live" if rules.live else "paper"))
                fields.append("MAX_ENTRY_CENTS_STRONG=%s" % rules.max_entry_cents_strong)
                fields.append("STRONG_TAKER=%d" % rules.strong_taker)
            except ValueError as exc:
                fields.append("mode=invalid_settings")
                LOG.error("trade hook | %s: no order is placed until it is fixed", _clean(exc))
        fields.append("kalshi_key=%s" % ("set" if os.environ.get("KALSHI_API_KEY_ID")
                                         and os.environ.get("KALSHI_PRIVATE_KEY") else "missing"))
        LOG.info("trade hook | %s", " | ".join(fields))
        if rules is not None:
            LOG.info("trade rules | %s", " | ".join("%s=%s" % kv for kv in rules.describe().items()))
            instance.log_totals()
    except Exception:
        LOG.exception("trade hook | startup report failed")
