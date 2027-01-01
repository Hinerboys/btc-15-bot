"""Trading risk rules: settings from the environment, entry guards and the API-error policy.

Everything here is pure (no network, no database), so every guard is unit-testable.

Units: prices are whole cents (ints). limit_price_cents is the price of the contract being BOUGHT: the YES
price for UP, the NO price for DOWN. best_bid and best_ask are the YES book's best bid and ask in cents.
"""
import math
import re
from dataclasses import dataclass
from datetime import timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Optional
from zoneinfo import ZoneInfo

import kalshi_client as kc
from settings_env import ALIASES, Environment

ET = ZoneInfo("America/New_York")
_TRUE = {"1"}          # only the literal 1 turns real-money trading on
_FALSE = {"", "0", "false", "no", "off"}
_OFF = {"", "0", "off", "none", "no", "false"}
_ENV_FIELDS = {
    "live": "LIVE",
    "kill_switch": "KILL_SWITCH",
    "env": "KALSHI_ENV",
    "exchange_index": "KALSHI_EXCHANGE_INDEX",
    "contracts": "CONTRACTS_PER_MARKET",
    "min_entry_cents": "MIN_ENTRY_CENTS",
    "max_entry_cents": "MAX_ENTRY_CENTS",
    "entry_buffer_cents": "ENTRY_BUFFER_CENTS",
    "max_spread_cents": "MAX_SPREAD_CENTS",
    "max_spot_age_s": "MAX_SPOT_AGE_S",
    "max_quote_age_s": "MAX_QUOTE_AGE_S",
    "order_ttl_s": "ORDER_TTL_S",
    "cancel_before_close_s": "CANCEL_BEFORE_CLOSE_S",
    "daily_loss_limit": "DAILY_LOSS_LIMIT",
    "deploy_loss_limit": "BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD",
    "max_consecutive_losses": "MAX_CONSECUTIVE_LOSSES",
    "balance_tolerance_cents": "BALANCE_TOLERANCE_CENTS",
    "max_api_errors": "MAX_API_ERRORS",
    "max_clock_skew_s": "MAX_CLOCK_SKEW_S",
    "subaccount": "KALSHI_SUBACCOUNT",
}


@dataclass(frozen=True)
class BalancePercent:
    text: str
    percent: Decimal

    @classmethod
    def parse(cls, text, name):
        if not text or not text.endswith("%"):
            return None
        if re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)%", text):
            percent = Decimal(text[:-1])
            if 0 < percent <= 100:
                return cls(text, percent)
        raise ValueError(f"{name} must be a percentage greater than 0% and at most 100%, got {text!r}")

    def __str__(self):
        return self.text

    def contracts_at(self, balance: Decimal, limit_cents: int) -> int:
        # The percent and cents factors of 100 cancel; keep flooring exact.
        return Fraction(balance) * Fraction(self.percent) // limit_cents


@dataclass(frozen=True)
class Settings:
    live: bool = False
    kill_switch: bool = False
    env: str = "prod"
    exchange_index: int = 2
    contracts: int | BalancePercent = 1
    min_entry_cents: int = 40
    max_entry_cents: int = 60
    entry_buffer_cents: int = 0
    max_spread_cents: int = 2
    max_spot_age_s: float = 15.0
    max_quote_age_s: float = 5.0
    order_ttl_s: float = 45.0
    cancel_before_close_s: float = 30.0
    daily_loss_limit: Optional[Decimal] = None
    deploy_loss_limit: Optional[Decimal] = None
    max_consecutive_losses: Optional[int] = None
    balance_tolerance_cents: int = 5
    max_api_errors: int = 3
    max_clock_skew_s: float = 10.0
    subaccount: Optional[int] = None    # KALSHI_SUBACCOUNT; None sends no subaccount field at all

    @property
    def min_seconds_to_close(self):
        """Entries need the cancel buffer plus 30 s of resting time."""
        return self.cancel_before_close_s + 30

    @classmethod
    def from_env(cls, environ=None):
        """Read settings; raises ValueError naming the variable when a value is unusable."""
        env = Environment(environ)
        env.validate()
        d = cls()

        def raw(name):
            value = env.get(name)
            return None if value is None else value.strip()

        def number(name, default, kind, lo, hi):
            text = raw(name)
            if not text:
                return default
            try:
                value = kind(text)
                in_range = (not isinstance(value, float) or math.isfinite(value)) and lo <= value <= hi
            except (ValueError, InvalidOperation):
                raise ValueError("%s must be a number, got %r" % (name, text)) from None
            if not in_range:
                raise ValueError("%s must be between %s and %s, got %s" % (name, lo, hi, text))
            return value

        live_text = (raw("LIVE") or "").lower()
        if live_text not in _TRUE | _FALSE:
            raise ValueError("LIVE must be exactly 1 (real orders) or 0/empty (paper), got %r" % live_text)
        kill_text = (raw("KILL_SWITCH") or "").lower()
        kalshi_env = (raw("KALSHI_ENV") or d.env).lower()
        if kalshi_env not in kc.HOSTS:
            raise ValueError("KALSHI_ENV must be prod or demo, got %r" % kalshi_env)

        def loss_limit(name):
            if (raw(name) or "").lower() in _OFF:
                return None
            return number(name, None, Decimal, Decimal("0.01"), Decimal("1000000"))

        streak_text = (raw("MAX_CONSECUTIVE_LOSSES") or "").lower()
        streak = None
        if streak_text not in _OFF:
            streak = number("MAX_CONSECUTIVE_LOSSES", None, int, 1, 1000)
        sub_text = raw("KALSHI_SUBACCOUNT") or ""
        subaccount = None
        if sub_text:      # strict: plain digits only, so "+3", "1_0" or "3.0" fail instead of quietly meaning 3 or 10
            if not re.fullmatch(r"[0-9]{1,2}", sub_text) or int(sub_text) > 63:
                raise ValueError("KALSHI_SUBACCOUNT must be a whole number from 0 to 63 (or unset), got %r" % sub_text)
            subaccount = int(sub_text)

        settings = cls(
            live=live_text in _TRUE,
            kill_switch=kill_text not in _FALSE,
            env=kalshi_env,
            exchange_index=number("KALSHI_EXCHANGE_INDEX", d.exchange_index, int, 0, 100),
            contracts=(BalancePercent.parse(raw("CONTRACTS_PER_MARKET"), "BTC_ENTRY_CONTRACTS")
                       or number("CONTRACTS_PER_MARKET", d.contracts, int, 1, 2147483647)),
            min_entry_cents=number("MIN_ENTRY_CENTS", d.min_entry_cents, int, 1, 99),
            max_entry_cents=number("MAX_ENTRY_CENTS", d.max_entry_cents, int, 1, 99),
            entry_buffer_cents=number("ENTRY_BUFFER_CENTS", d.entry_buffer_cents, int, 0, 99),
            max_spread_cents=number("MAX_SPREAD_CENTS", d.max_spread_cents, int, 0, 98),
            max_spot_age_s=number("MAX_SPOT_AGE_S", d.max_spot_age_s, float, 0.0, 3600.0),
            max_quote_age_s=number("MAX_QUOTE_AGE_S", d.max_quote_age_s, float, 0.0, 3600.0),
            order_ttl_s=number("ORDER_TTL_S", d.order_ttl_s, float, 5.0, 600.0),
            cancel_before_close_s=number("CANCEL_BEFORE_CLOSE_S", d.cancel_before_close_s, float, 5.0, 600.0),
            daily_loss_limit=loss_limit("DAILY_LOSS_LIMIT"),
            deploy_loss_limit=loss_limit("BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD"),
            max_consecutive_losses=streak,
            balance_tolerance_cents=number("BALANCE_TOLERANCE_CENTS", d.balance_tolerance_cents, int, 0, 10000),
            max_api_errors=number("MAX_API_ERRORS", d.max_api_errors, int, 1, 100),
            max_clock_skew_s=number("MAX_CLOCK_SKEW_S", d.max_clock_skew_s, float, 1.0, 25.0),
            subaccount=subaccount,
        )
        if settings.min_entry_cents > settings.max_entry_cents:
            raise ValueError("MIN_ENTRY_CENTS (%d) is above MAX_ENTRY_CENTS (%d)"
                             % (settings.min_entry_cents, settings.max_entry_cents))
        return settings

    def describe(self, *, canonical=False):
        """Plain dict for status output (contains no secrets)."""
        out = {k: getattr(self, k) for k in self.__dataclass_fields__}
        for key in ("daily_loss_limit", "deploy_loss_limit"):
            if out[key] is not None:
                out[key] = str(out[key])
        if isinstance(self.contracts, BalancePercent):
            out["contracts"] = str(self.contracts)
        if canonical:
            return {ALIASES.get(_ENV_FIELDS[k], _ENV_FIELDS[k]): ("1" if v else "0") if k == "live" else
                    ("on" if v else "off") if k == "kill_switch" else v for k, v in out.items()}
        return out


# ---- entry guards ---------------------------------------------------------------------------------------

def as_cents(value):
    """A whole number of cents in 1..99 as an int, or None. Integral floats (48.0) are accepted;
    anything else, including dollar-looking values like 0.48, is rejected so a unit mix-up fails closed."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        value = int(value)
    if not isinstance(value, int) or not 1 <= value <= 99:
        return None
    return value


def _age_problem(age, limit, unknown, stale):
    if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age) or age < 0:
        return unknown
    return stale if age > limit else None


def check_entry(s, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask,
                seconds_to_close=None):
    """None when the entry passes every pure guard, otherwise a short reason code (first failure wins).

    The configured entry path checks the selected outcome's observed ask before applying its limit buffer.
    """
    side = direction.upper() if isinstance(direction, str) else None
    if side not in ("UP", "DOWN"):
        return "bad_direction"
    limit, bid, ask = as_cents(limit_price_cents), as_cents(best_bid), as_cents(best_ask)
    if limit is None:
        return "bad_price"
    if best_bid is None or best_ask is None:
        return "no_quote"
    if bid is None or ask is None:
        return "bad_price"
    if bid >= ask:
        return "crossed_book"
    if ask - bid > s.max_spread_cents:
        return "spread_too_wide"
    if not s.min_entry_cents <= limit <= s.max_entry_cents:
        return "price_out_of_band"
    problem = (_age_problem(spot_age_s, s.max_spot_age_s, "spot_age_unknown", "spot_stale")
               or _age_problem(quote_age_s, s.max_quote_age_s, "quote_age_unknown", "quote_stale"))
    if problem:
        return problem
    if seconds_to_close is not None and seconds_to_close < s.min_seconds_to_close:
        return "too_close_to_close"
    return None


def passive_limit(direction, best_bid, best_ask):
    """Resting price, in cents of the contract being bought, that joins the best bid on that side:
    UP buys YES at the best YES bid; DOWN buys NO at the best NO bid (100 - best YES ask)."""
    return best_bid if direction.upper() == "UP" else 100 - best_ask


def outcome_for(direction):
    """UP means BTC closes at or above the strike, so it buys YES; DOWN buys NO."""
    side = direction.upper() if isinstance(direction, str) else None
    if side == "UP":
        return "yes"
    if side == "DOWN":
        return "no"
    raise ValueError("direction must be UP or DOWN, got %r" % (direction,))


def client_order_id(ticker, outcome, *, entry_kind="opening", namespace="b15"):
    """Keep existing IDs stable and give the 70–80 rule an independent ID."""
    if entry_kind == "opening":
        cid = f"{namespace}:{ticker}:{outcome}"
    else:
        prefix = namespace + {"late": "L", "late70": "L70"}[entry_kind]
        cid = f"{prefix}:{ticker}"
    if not ticker or not isinstance(ticker, str) or outcome not in ("yes", "no") \
            or not kc.CLIENT_ORDER_ID_RE.fullmatch(cid):
        raise ValueError("cannot build a client_order_id from ticker %r and outcome %r" % (ticker, outcome))
    return cid


def order_expiry(now_ts, close_ts, s):
    """Unix second a new order expires on its own: the TTL from now, but always the cancel buffer before
    the close. This is Kalshi's own clock-driven backstop if this process dies while an order rests."""
    return int(min(now_ts + s.order_ttl_s, close_ts - s.cancel_before_close_s))


# ---- optional loss limits (OFF unless configured) -------------------------------------------------------

def et_day_start(now):
    """UTC datetime of the most recent midnight in US/Eastern."""
    local = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(timezone.utc)


def daily_loss_hit(limit, pnl_today):
    return limit is not None and pnl_today <= -limit


def consecutive_losses(pnls_newest_first):
    """Length of the run of losing trades at the front of a newest-first list of trade P&Ls."""
    run = 0
    for pnl in pnls_newest_first:
        if pnl >= 0:
            break
        run += 1
    return run


def balance_matches(expected, actual, s, contracts):
    """Reconciled balance within tolerance: BALANCE_TOLERANCE_CENTS plus 1 cent per contract of rounding."""
    return abs(actual - expected) <= Decimal(s.balance_tolerance_cents + contracts) / 100


# ---- API error policy -----------------------------------------------------------------------------------

BENIGN_CODES = {"market_inactive", "trading_is_paused", "exchange_is_paused"}
FUNDS_CODES = {"insufficient_balance", "insufficient_shard_balance"}
EXISTS_CODES = {"order_already_exists", "order_in_progress"}
SUBACCOUNT_RESTRICTED_CODE = "subaccount_is_restricted_by_API_key"   # 403: the key is locked to another subaccount


def _post_only_cross(exc):
    """Kalshi answers a post-only cross with 400 invalid_order and the reason in details ("post only cross")."""
    text = re.sub(r"[_-]+", " ", "%s %s" % (exc.message or "", exc.details or "")).lower()
    return "post" in text and "cross" in text


def classify_error(exc):
    """(action, reason) for an exception from KalshiClient.

    skip    - nothing was placed and nothing is wrong with us (market paused, rate limited, would cross)
    count   - transient; the trader halts after MAX_API_ERRORS in a row
    halt    - stop trading until an operator resumes (clock skew, auth failure, a key locked to another subaccount,
              insufficient funds, anything unexpected)
    unknown - a write may have been processed; read the order back by client_order_id, never resend
    """
    if isinstance(exc, kc.ClockSkewError):
        return "halt", "clock_skew"
    if isinstance(exc, kc.KalshiOutcomeUnknown):
        return "unknown", "outcome_unknown"
    if isinstance(exc, kc.KalshiNetworkError):
        return "count", "network_error"
    if isinstance(exc, kc.KalshiConfigError):
        return "halt", "config_error"
    if isinstance(exc, kc.KalshiAPIError):
        code = exc.code or ""
        if code.lower() == SUBACCOUNT_RESTRICTED_CODE.lower():
            return "halt", "subaccount_restricted"
        if exc.status in (401, 403):
            return "halt", "auth_failed"
        if code in FUNDS_CODES:
            return "halt", "insufficient_funds"
        if exc.status == 429:
            return "skip", "rate_limited"
        if code in BENIGN_CODES:
            return "skip", code
        if code in EXISTS_CODES:
            return "unknown", code
        if code == "invalid_order" and _post_only_cross(exc):
            return "skip", "post_only_would_cross"
        if code == "market_not_found" or exc.status >= 500:
            return "count", "server_error" if exc.status >= 500 else code
        return "halt", "unexpected_%s" % (code or exc.status)
    return "halt", "unexpected_%s" % type(exc).__name__
