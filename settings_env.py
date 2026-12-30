"""Compatible environment lookup for the bot's renamed settings."""
import os


ALIASES = {
    "TRADE_SIGNAL": "BTC_ENTRY_SIGNAL",
    "ENTRY_MODE": "BTC_ENTRY_MODE",
    "BUY_MARKS_S": "BTC_ENTRY_BUY_MARKS_S",
    "MAX_SECONDS_SINCE_OPEN": "BTC_ENTRY_MAX_SECONDS_SINCE_OPEN",
    "SPOT_STRIKE_MIN_DISTANCE": "BTC_ENTRY_MIN_STRIKE_GAP_USD",
    "MIN_ENTRY_CENTS": "BTC_ENTRY_MIN_PRICE_CENTS",
    "MAX_ENTRY_CENTS": "BTC_ENTRY_MAX_PRICE_CENTS",
    "CONTRACTS_PER_MARKET": "BTC_ENTRY_CONTRACTS",
    "ENTRY_BUFFER_CENTS": "BTC_EXECUTION_PRICE_BUFFER_CENTS",
    "LOCKOUT_START_S": "BTC_LOCKOUT_START_S",
    "LOCKOUT_END_S": "BTC_LOCKOUT_END_S",
    "LOCKOUT_INTERVAL_S": "BTC_LOCKOUT_INTERVAL_S",
    "LOCKOUT_MAX_CENTS": "BTC_LOCKOUT_MAX_PRICE_CENTS",
    "SKIP_FILTER": "BTC_SKIP_MODE",
    "SKIP_FILTER_MISSING": "BTC_SKIP_MISSING_DATA",
    "SKIP_STREAK_MIN": "BTC_SKIP_STREAK_MIN",
    "SKIP_RANGE_HOURS": "BTC_SKIP_RANGE_HOURS",
    "SKIP_RANGE_PCT": "BTC_SKIP_RANGE_PCT",
    "SKIP_TREND_USD": "BTC_SKIP_TREND_USD",
    "CAPTURE_ENABLED": "BTC_CAPTURE_ENABLED",
    "CAPTURE_LATE_INTERVAL_S": "BTC_CAPTURE_LATE_INTERVAL_S",
    "KALSHI_READ_BASES": "BTC_CAPTURE_KALSHI_READ_BASES",
    "LIVE": "BTC_SAFETY_LIVE",
    "KILL_SWITCH": "BTC_SAFETY_KILL_SWITCH",
    "MAX_SPREAD_CENTS": "BTC_SAFETY_MAX_SPREAD_CENTS",
    "MAX_SPOT_AGE_S": "BTC_SAFETY_MAX_SPOT_AGE_S",
    "MAX_QUOTE_AGE_S": "BTC_SAFETY_MAX_QUOTE_AGE_S",
    "ORDER_TTL_S": "BTC_SAFETY_ORDER_TTL_S",
    "CANCEL_BEFORE_CLOSE_S": "BTC_SAFETY_CANCEL_BEFORE_CLOSE_S",
    "DAILY_LOSS_LIMIT": "BTC_SAFETY_DAILY_LOSS_LIMIT_USD",
    "MAX_CONSECUTIVE_LOSSES": "BTC_SAFETY_MAX_CONSECUTIVE_LOSSES",
    "BALANCE_TOLERANCE_CENTS": "BTC_SAFETY_BALANCE_TOLERANCE_CENTS",
    "MAX_API_ERRORS": "BTC_SAFETY_MAX_API_ERRORS",
    "MAX_CLOCK_SKEW_S": "BTC_SAFETY_MAX_CLOCK_SKEW_S",
    "KALSHI_ENV": "BTC_KALSHI_ENV",
    "KALSHI_EXCHANGE_INDEX": "BTC_KALSHI_EXCHANGE_INDEX",
    "KALSHI_SUBACCOUNT": "BTC_KALSHI_SUBACCOUNT",
}


class Environment:
    def __init__(self, source=None):
        self.source = os.environ if source is None else source

    def get(self, name, default=None):
        old = self.source.get(name)
        canonical = ALIASES.get(name)
        new = self.source.get(canonical) if canonical else None
        if old is not None and new is not None and old.strip() != new.strip():
            raise ValueError(f"Conflicting settings: {name} and {canonical}; remove one or set them identically")
        return new if new is not None else old if old is not None else default

    def validate(self, logger=None):
        for old in ALIASES:
            self.get(old)
        if logger is not None:
            for old, new in ALIASES.items():
                if self.source.get(old) is not None:
                    logger.info("settings | legacy %s is set | use %s", old, new)
