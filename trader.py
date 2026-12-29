"""Order lifecycle for KXBTC15M: entry guards, one resting limit order, cancel, reconcile. Paper by default.

With LIVE unset nothing in here calls Kalshi. Live needs LIVE=1, credentials and no kill switch. Every live
order is sent from Trader._enter_live, after its database row is written, so a crash or timeout can never lose
track of an order. Anything unclear (timeout, 5xx) is resolved by reading the order back by client_order_id,
never by resending.

Bot usage. bot.hand_to_trader(decision) passes the prediction dict straight through (Decimal dollar prices, any of
which may be None; see README "Calling it from bot.py" for every key and unit):

    import trader
    result = trader.enter_decision(decision)   # never raises; result.status is placed|paper|skipped|halted|...
    trader.manage()   # every cycle: cancels, order refresh, reconcile. Does nothing without live orders.

Or with numbers the caller worked out itself (whole cents; best_bid and best_ask are the YES book; limit_price_cents
is the price of the contract being BOUGHT: the YES price for UP, the NO price for DOWN):

    result = trader.enter(ticker, "UP", 48, spot_age_s, quote_age_s, best_bid, best_ask, close_time)

CLI: python trader.py status | manage | kill | unkill | halt REASON | resume
"""
import argparse
import json
import logging
import math
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Optional

import kalshi_client as kc
import manual_exit
import risk

LOG = logging.getLogger("btc15.trader")

SERIES_PREFIX = kc.SERIES + "-"
ACTIVE = ("submitting", "resting", "partial", "unknown", "cancel_requested")
UNKNOWN_GRACE_S = 120.0      # an order Kalshi still cannot find after this (and past its expiry) is not_found
READ_LAG_S = 30.0            # Kalshi's order reads are eventually consistent: a new order may 404 briefly
RECONCILE_GRACE_S = 120.0    # fills and balance may trail an order; a mismatch past this halts trading
SETTLE_GRACE_S = 600.0       # a filled order unsettled this long after the close halts trading
CANCEL_RECHECK_S = 15.0      # wait this long for a cancel to show before sending another
FILLS_SLACK_S = 5.0          # reconcile reads fills from (clock-skew limit + this) before the order was created
MAX_CANCEL_ATTEMPTS = 3
VERIFY_TRIES = 3
STATEMENT_TIMEOUT_MS = 20000  # a stalled database must not freeze the bot's cycle inside a trade call
_TS = "%Y-%m-%dT%H:%M:%S.%fZ"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS trader_orders (
        client_order_id TEXT PRIMARY KEY,
        ticker TEXT NOT NULL UNIQUE,
        direction TEXT NOT NULL,
        outcome TEXT NOT NULL,
        book_side TEXT NOT NULL,
        price_cents INTEGER NOT NULL,
        yes_price_cents INTEGER NOT NULL,
        contracts INTEGER NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL,
        exchange_order_id TEXT,
        filled NUMERIC NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        expires_at TEXT,
        close_time TEXT,
        balance_before NUMERIC,
        result TEXT,
        cost NUMERIC,
        fees NUMERIC,
        payout NUMERIC,
        pnl NUMERIC,
        reconciled_at TEXT,
        error TEXT,
        cancel_attempts INTEGER NOT NULL DEFAULT 0,
        cancel_requested_at TEXT,
        mismatch_since TEXT,
        mismatch_kind TEXT
    )""",
    # at most one live order may be open: the database refuses a second one, whatever the code does
    """CREATE UNIQUE INDEX IF NOT EXISTS trader_one_open_live ON trader_orders (mode)
        WHERE mode = 'live' AND reconciled_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS trader_fills (
        fill_id TEXT PRIMARY KEY,
        client_order_id TEXT NOT NULL,
        exchange_order_id TEXT,
        ticker TEXT NOT NULL,
        outcome TEXT NOT NULL,
        contracts NUMERIC NOT NULL,
        price NUMERIC NOT NULL,
        fee NUMERIC NOT NULL,
        is_taker BOOLEAN,
        filled_at TEXT,
        recorded_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trader_state (
        name TEXT PRIMARY KEY,
        value TEXT,
        updated_at TEXT NOT NULL
    )""",
)

# Columns added after their table first shipped. CREATE TABLE IF NOT EXISTS leaves an existing table as it was, so
# each (table, column, type) is added when missing; running this again changes nothing.
COLUMNS_ADDED_LATER = (
    ("trader_orders", "mismatch_kind", "TEXT"),
)


# ---- small helpers --------------------------------------------------------------------------------------

def iso(dt):
    return dt.astimezone(timezone.utc).strftime(_TS)


def parse_time(value):
    """Aware UTC datetime from a datetime, ISO-8601 text (Z accepted) or Unix seconds; None if unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value, timezone.utc)
        elif isinstance(value, str) and value.strip():
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def num(value):
    """Decimal from a database value (Decimal, int, float or text); None stays None."""
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def dollars_to_cents(value, rounding):
    """Whole cents from a dollar price (Decimal, int, float or text) strictly between 0 and 1; None stays None.
    A sub-cent price is rounded with `rounding`. Anything else raises ValueError, so cents passed by mistake
    (48 instead of 0.48) are refused rather than traded."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("not a price: %r" % (value,))
    try:
        dollars = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("not a price: %r" % (value,)) from None
    if not dollars.is_finite() or not 0 < dollars < 1:
        raise ValueError("not a dollar price between 0 and 1: %r" % (value,))
    return int((dollars * 100).to_integral_value(rounding))


def _seconds(value):
    """An age in seconds as a float (Decimal accepted); None when it is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    return float(value)


def _older(age, elapsed):
    """An age in seconds made older by `elapsed`; anything that is not a plain number is left as it is."""
    if isinstance(age, bool) or not isinstance(age, (int, float)):
        return age
    return age + elapsed


def _has_exposure(order):
    """True unless Kalshi shows the order as cancelled with nothing filled."""
    if str(order.get("status") or "").lower() != "canceled":
        return True
    try:
        return Decimal(str(order.get("fill_count_fp") or "0")) > 0
    except (InvalidOperation, ValueError):
        return True


def _clean(value):
    return str(value).replace("\n", " ").replace("|", "/")[:200]


def _log(level, event, **fields):
    """One structured line: 'trade <event> | key=value | key=value'. Never receives credentials."""
    parts = ["%s=%s" % (k, _clean(v)) for k, v in fields.items() if v is not None]
    LOG.log(level, "trade %s%s", event, "".join(" | " + p for p in parts))


def _default_connect():
    import store
    conn = store.connect()
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
    conn.commit()
    return conn


def _default_client(settings):
    return kc.KalshiClient.from_env(env=settings.env, exchange_index=settings.exchange_index,
                                    subaccount=settings.subaccount, max_skew_s=settings.max_clock_skew_s)


class _Db:
    """One connection. SQL uses %s placeholders (psycopg2 in production); sqlite3 is converted for tests."""

    def __init__(self, conn):
        self.conn = conn
        self.lite = type(conn).__module__.split(".")[0] == "sqlite3"

    def run(self, sql, params=()):
        params = list(params)
        if self.lite:
            sql = sql.replace("%s", "?")
            params = [str(p) if isinstance(p, Decimal) else p for p in params]
        cur = self.conn.cursor()
        cur.execute(sql, params)
        return cur

    def add_missing_columns(self, columns):
        """Add each (table, column, type) the table lacks. Safe to repeat and to run in two processes at once."""
        for table, column, kind in columns:
            if self.lite:
                have = {r[1] for r in self.run("PRAGMA table_info(%s)" % table).fetchall()}
            else:
                have = {r[0] for r in self.run(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = %s", (table,)).fetchall()}
            if column not in have:      # checked first: ALTER TABLE takes a lock even when it changes nothing
                self.run("ALTER TABLE %s ADD COLUMN %s%s %s" % (table, "" if self.lite else "IF NOT EXISTS ",
                                                                column, kind))


@dataclass(frozen=True)
class EntryResult:
    """What enter() did. status is one of:
    placed   a live order was accepted and the read-back shows it resting, part filled or filled
    paper    the intent was recorded; nothing was sent
    skipped  a guard said no and nothing was sent; the bot may call again next cycle
    halted   the kill switch or a halt is on, or this entry just caused one
    rejected Kalshi refused the order, or cancelled it the moment it was placed (reason canceled_on_placement,
             nothing filled); this market is done
    unknown  the order may exist; manage() will resolve it, do not enter again
    error    nothing was sent (database or credentials problem)
    """
    status: str
    reason: str = ""
    ticker: str = ""
    client_order_id: str = ""
    order_id: str = ""
    mode: str = ""
    entry: str = "taker"
    cap: Optional[int] = None

    @property
    def accepted(self):
        return self.status in ("placed", "paper")

    def as_dict(self):
        return asdict(self)


# ---- trader ---------------------------------------------------------------------------------------------

class Trader:
    def __init__(self, settings=None, *, connect=None, client_factory=None, clock=time.time, sleep=time.sleep):
        self.settings = settings or risk.Settings.from_env()
        try:
            self.manual_settings = manual_exit.Settings.from_env()
            self.manual = manual_exit.Ledger(self) if self.manual_settings else None
        except ValueError as exc:
            LOG.error("manual exit disabled | %s", exc)
            self.manual_settings = self.manual = None
        self._connect = connect or _default_connect
        self._client_factory = client_factory or _default_client
        self._clock, self._sleep = clock, sleep
        self._client = None
        self._ready = False
        self._errors = {}
        self._unsaved_halt = None
        self._last_skip = {}

    # ---- plumbing

    def _now(self):
        return datetime.fromtimestamp(self._clock(), timezone.utc)

    def _mode(self):
        return "live" if self.settings.live else "paper"

    def _get_client(self):
        if self._client is None:
            self._client = self._client_factory(self.settings)
        return self._client

    @contextmanager
    def _db(self):
        conn = self._connect()
        try:
            db = _Db(conn)
            if not self._ready:
                for ddl in SCHEMA + (manual_exit.SCHEMA if self.manual else ()):
                    db.run(ddl)
                db.add_missing_columns(COLUMNS_ADDED_LATER)
                conn.commit()
                self._ready = True
            yield db
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _q(self, sql, params=()):
        with self._db() as db:
            cur = db.run(sql, params)
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def _x(self, sql, params=()):
        with self._db() as db:
            return db.run(sql, params).rowcount

    def _state(self, name):
        rows = self._q("SELECT value FROM trader_state WHERE name = %s", (name,))
        return rows[0]["value"] if rows else None

    def _set_state(self, name, value):
        self._x("INSERT INTO trader_state (name, value, updated_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
                (name, value, iso(self._now())))

    def _insert(self, row):
        cols = list(row)
        sql = "INSERT INTO trader_orders (%s) VALUES (%s) ON CONFLICT DO NOTHING" % (
            ", ".join(cols), ", ".join(["%s"] * len(cols)))
        if not self.manual or row["mode"] != "live" or row["status"] != "submitting":
            return self._x(sql, [row[c] for c in cols]) == 1
        with self._db() as db:
            if not self.manual.entry_allowed(db, row["ticker"]):
                return False
            return db.run(sql, [row[c] for c in cols]).rowcount == 1

    def _set_row(self, row, **fields):
        """Update the order row and return the row dict with the same changes applied."""
        fields["updated_at"] = iso(self._now())
        sets = ", ".join("%s = %%s" % k for k in fields)
        self._x("UPDATE trader_orders SET %s WHERE client_order_id = %%s" % sets,
                list(fields.values()) + [row["client_order_id"]])
        return dict(row, **fields)

    # ---- kill switch and halts

    def blocked(self):
        """'kill_switch', 'halted' or None. The database flags are read on every call."""
        if self.settings.kill_switch or self._state("kill_switch") == "1":
            return "kill_switch"
        if self._state("halt") or self._unsaved_halt:
            return "halted"
        return None

    def halt(self, reason, detail=""):
        """Stop all entries until resume(). Resting orders are still cancelled. The first reason is kept.
        Returns True when this call set the halt."""
        text = "%s: %s" % (reason, detail) if detail else reason
        try:
            existing = self._state("halt")
        except Exception:
            existing = None
        if existing or self._unsaved_halt:
            LOG.debug("trade halt | already halted, ignoring %s", reason)
            return False
        _log(logging.ERROR, "halt", reason=reason, detail=detail)
        try:
            self._set_state("halt", text[:500])
        except Exception as exc:
            self._unsaved_halt = text
            LOG.error("trade halt | could not save the halt flag (%s: %s); holding it in memory",
                      type(exc).__name__, exc)
        return True

    def resume(self):
        """Clear the halt (not the KILL_SWITCH env var) and restart the consecutive-loss count."""
        self._set_state("halt", "")
        self._set_state("loss_reset_at", iso(self._now()))
        self._unsaved_halt, self._errors = None, {}
        _log(logging.WARNING, "resume")

    def kill(self):
        self._set_state("kill_switch", "1")
        _log(logging.ERROR, "halt", reason="kill_switch", detail="database flag set")

    def unkill(self):
        self._set_state("kill_switch", "0")
        _log(logging.WARNING, "resume", detail="database kill flag cleared")

    # ---- API calls with the error policy

    def _api(self, fn, *args, auth=True, expect=(), **kwargs):
        """Call the client. Failures are counted per operation or halt trading per risk.classify_error, then
        re-raised. A success clears only that operation's count, so one that keeps failing still halts while
        others succeed. `expect` lists HTTP statuses the caller handles itself (no policy applied)."""
        op = getattr(fn, "__name__", "api")
        try:
            out = fn(*args, **kwargs)
        except kc.KalshiError as exc:
            if not (isinstance(exc, kc.KalshiAPIError) and exc.status in expect):
                self._apply_policy(exc, op)
            raise
        if auth:
            self._errors.pop(op, None)
        return out

    def _apply_policy(self, exc, op="api"):
        action, reason = risk.classify_error(exc)
        if action == "halt":
            self.halt(reason, str(exc))
        elif action in ("count", "unknown"):
            n = self._errors[op] = self._errors.get(op, 0) + 1
            if n >= self.settings.max_api_errors:
                self.halt("repeated_api_errors", "%s failed %d times in a row, last: %s: %s" % (op, n, reason, exc))
        return action, reason

    # ---- entry

    def enter(self, ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask,
              close_time=None, contracts=None):
        """Record (paper) or place (live) at most one order for this market. Never raises.

        direction: "UP" (buys YES) or "DOWN" (buys NO). limit_price_cents: reference price of the contract being
        bought, before the optional entry buffer.
        best_bid / best_ask: the YES book, in cents. spot_age_s / quote_age_s: age of the BTC price and of the
        Kalshi quote, in seconds (None is refused). close_time: the market close (datetime, ISO text or Unix
        seconds); live trading uses Kalshi's own value. contracts: how many to buy, at most CONTRACTS_PER_MARKET
        (a larger request is reduced to it); None buys CONTRACTS_PER_MARKET. Returns an EntryResult.
        """
        try:
            return self._enter(ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask,
                               close_time, contracts)
        except Exception as exc:
            LOG.exception("trade error | ticker=%s | %s: %s", ticker, type(exc).__name__, exc)
            return EntryResult("error", type(exc).__name__, str(ticker), mode=self._mode())

    def enter_decision(self, decision):
        """enter() for one prediction, taking the dict that bot.hand_to_trader receives. Never raises.

        Reads ticker; decision ("UP", "DOWN" or "STAY"); yes_bid and yes_ask (dollars between 0 and 1, or None when
        the book was unreadable or a side was empty); book_at and decided_at (the quote's age is their difference);
        spot_age_s (seconds), close_time and the optional contracts (a whole number from 1, capped at
        CONTRACTS_PER_MARKET; absent means CONTRACTS_PER_MARKET). STAY and any missing or unusable field skip the
        market with a reason and send nothing. Taker limits use the selected ask plus the optional capped buffer.
        Returns an EntryResult.
        """
        ticker = None
        try:
            if isinstance(decision, dict):
                ticker = decision.get("ticker")
            result = self._enter_decision(ticker, decision)
            return replace(result, entry="taker", cap=self.settings.max_entry_cents)
        except Exception as exc:
            LOG.exception("trade error | ticker=%s | %s: %s", ticker, type(exc).__name__, exc)
            return EntryResult("error", type(exc).__name__, str(ticker), mode=self._mode())

    def _enter_decision(self, ticker, d):
        mode = self._mode()
        if not isinstance(d, dict):
            return self._skip(ticker, "bad_decision", mode)
        direction = d.get("decision")
        direction = direction.strip().upper() if isinstance(direction, str) else None
        if direction == "STAY":
            return self._skip(ticker, "stay", mode)
        if direction not in ("UP", "DOWN"):
            return self._skip(ticker, "bad_direction", mode)
        try:
            bid = dollars_to_cents(d.get("yes_bid"), ROUND_FLOOR)
            ask = dollars_to_cents(d.get("yes_ask"), ROUND_CEILING)
        except ValueError:
            return self._skip(ticker, "bad_price", mode)
        if bid is None or ask is None:
            return self._skip(ticker, "no_quote", mode)
        contracts = d.get("contracts")
        if contracts is not None and (isinstance(contracts, bool) or not isinstance(contracts, int) or contracts < 1):
            return self._skip(ticker, "bad_contracts", mode)
        book_at, decided_at = parse_time(d.get("book_at")), parse_time(d.get("decided_at"))
        quote_age = None if book_at is None or decided_at is None else (decided_at - book_at).total_seconds()
        limit = ask if direction == "UP" else 100 - bid
        return self.enter(ticker, direction, limit, _seconds(d.get("spot_age_s")),
                          quote_age, bid, ask, d.get("close_time"), contracts)

    def _skip(self, ticker, reason, mode, **details):
        if reason == "price_out_of_band" or self._last_skip.get(ticker) != reason:
            self._last_skip = {ticker: reason}
            _log(logging.INFO, "skip", ticker=ticker, reason=reason, mode=mode, **details)
        return EntryResult("skipped", reason, str(ticker), mode=mode)

    def _entry_skip(self, ticker, reason, mode, direction, limit, bid, ask):
        if reason != "price_out_of_band":
            return self._skip(ticker, reason, mode)
        price = risk.as_cents(limit)
        return self._skip(ticker, reason, mode, outcome=risk.outcome_for(direction),
                          entry="taker", price_cents=price,
                          yes_bid_cents=risk.as_cents(bid), yes_ask_cents=risk.as_cents(ask),
                          min_cents=self.settings.min_entry_cents, cap_cents=self.settings.max_entry_cents,
                          band_reason="below_min" if price < self.settings.min_entry_cents else "above_cap")

    def _enter(self, ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask, close_time,
               contracts=None):
        s, now, mode = self.settings, self._now(), self._mode()
        if contracts is None:
            contracts = s.contracts
        elif isinstance(contracts, bool) or not isinstance(contracts, int) or contracts < 1:
            return self._skip(ticker, "bad_contracts", mode)
        contracts = min(contracts, s.contracts)
        close_dt = parse_time(close_time)
        to_close = None if close_dt is None else (close_dt - now).total_seconds()
        problem = risk.check_entry(s, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask,
                                   to_close)
        if not problem and not (isinstance(ticker, str) and ticker.startswith(SERIES_PREFIX)):
            problem = "wrong_series"
        if problem:
            return self._entry_skip(ticker, problem, mode, direction, limit_price_cents, best_bid, best_ask)
        outcome, observed = risk.outcome_for(direction), risk.as_cents(limit_price_cents)
        limit = min(observed + s.entry_buffer_cents, s.max_entry_cents)
        try:
            cid = risk.client_order_id(ticker, outcome)
        except ValueError:
            return self._skip(ticker, "bad_ticker", mode)

        blocked = self.blocked()
        if blocked:
            self._skip(ticker, blocked, mode)
            return EntryResult("halted", blocked, ticker, cid, mode=mode)
        if self._q("SELECT 1 AS one FROM trader_orders WHERE ticker = %s", (ticker,)):
            return self._skip(ticker, "already_attempted", mode)
        if s.live:
            gate = self._live_gate(now)
            if gate:
                status, reason = gate
                if status == "halted":
                    return EntryResult("halted", reason, ticker, cid, mode=mode)
                return self._skip(ticker, reason, mode)
            return self._enter_live(ticker, direction.upper(), outcome, cid, observed, limit, now,
                                    (spot_age_s, quote_age_s, best_bid, best_ask), contracts)
        return self._enter_paper(ticker, direction.upper(), outcome, cid, observed, limit, now, close_dt, contracts)

    def _new_row(self, ticker, direction, outcome, cid, limit, mode, status, now, expires, close_dt, balance_before,
                 contracts=None):
        """A complete trader_orders row (every column), so code that reads a fresh row sees the same keys as a
        row loaded from the database."""
        side, yes_cents = kc.order_leg(outcome, limit)
        return {
            "client_order_id": cid, "ticker": ticker, "direction": direction, "outcome": outcome,
            "book_side": side, "price_cents": limit, "yes_price_cents": yes_cents,
            "contracts": self.settings.contracts if contracts is None else contracts, "mode": mode,
            "status": status, "exchange_order_id": None,
            "filled": Decimal(0), "created_at": iso(now), "updated_at": iso(now),
            "expires_at": iso(expires) if expires else None, "close_time": iso(close_dt) if close_dt else None,
            "balance_before": balance_before, "result": None, "cost": None, "fees": None, "payout": None,
            "pnl": None, "reconciled_at": None, "error": None, "cancel_attempts": 0,
            "cancel_requested_at": None, "mismatch_since": None, "mismatch_kind": None,
        }

    def _live_gate(self, now):
        """(status, reason) when a live entry must wait, else None: one market at a time, then loss limits."""
        open_rows = self._q("SELECT status FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL")
        if open_rows:
            busy = any(r["status"] in ACTIVE for r in open_rows)
            return "skipped", "other_market_open" if busy else "previous_unreconciled"
        s = self.settings
        if s.daily_loss_limit is not None:
            rows = self._q("SELECT pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL "
                           "AND reconciled_at >= %s", (iso(risk.et_day_start(now)),))
            today = sum((num(r["pnl"]) for r in rows), Decimal(0))
            if risk.daily_loss_hit(s.daily_loss_limit, today):
                return "skipped", "daily_loss_limit"
        if s.max_consecutive_losses is not None:
            rows = self._q("SELECT pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL AND filled > 0 "
                           "AND reconciled_at > %s ORDER BY reconciled_at DESC LIMIT %s",
                           (self._state("loss_reset_at") or "", s.max_consecutive_losses))
            run = risk.consecutive_losses([num(r["pnl"]) for r in rows])
            if run >= s.max_consecutive_losses:
                self.halt("max_consecutive_losses", "%d losing trades in a row; resume to continue" % run)
                return "halted", "max_consecutive_losses"
        return None

    def _enter_paper(self, ticker, direction, outcome, cid, observed, limit, now, close_dt, contracts):
        s = self.settings
        expires = now + timedelta(seconds=s.order_ttl_s)
        row = self._new_row(ticker, direction, outcome, cid, limit, "paper", "paper", now, expires, close_dt, None,
                            contracts)
        row["reconciled_at"] = iso(now)
        if not self._insert(row):
            return self._skip(ticker, "already_attempted", "paper")
        _log(logging.INFO, "paper", ticker=ticker, direction=direction, outcome=outcome, side=row["book_side"],
             observed_ask_cents=observed, price_cents=limit, contracts=contracts, entry="taker", cap=s.max_entry_cents,
             client_order_id=cid)
        return EntryResult("paper", "", ticker, cid, "", "paper")

    def _failure(self, ticker, cid, exc):
        """EntryResult for an error raised before any order was written."""
        action, reason = risk.classify_error(exc)
        status = {"halt": "halted", "skip": "skipped", "unknown": "unknown"}.get(action, "error")
        _log(logging.WARNING, "error", ticker=ticker, reason=reason, action=action, error=exc)
        return EntryResult(status, reason, ticker, cid, "", "live")

    def _enter_live(self, ticker, direction, outcome, cid, observed, limit, now, ages, contracts):
        s = self.settings
        try:
            client = self._get_client()
        except kc.KalshiError as exc:
            LOG.error("trade error | ticker=%s | cannot start the Kalshi client: %s", ticker, exc)
            return EntryResult("error", "no_credentials", ticker, cid, "", "live")
        try:
            market = self._api(client.get_market, ticker, auth=False)
            close_dt = parse_time(market.get("close_time"))
            problem = self._market_problem(market, close_dt, now)
            if problem:
                if problem == "wrong_exchange_index":
                    LOG.warning("trade error | ticker=%s | market is on exchange_index %s but KALSHI_EXCHANGE_INDEX is %s",
                                ticker, market.get("exchange_index"), s.exchange_index)
                return self._skip(ticker, problem, "live")
            known = self._api(client.list_orders, ticker=ticker)
            balance = self._api(client.get_balance, s.exchange_index, force=True)["dollars"]
        except kc.KalshiError as exc:
            return self._failure(ticker, cid, exc)

        # Kalshi is the source of truth: an order here that this database did not write (a wiped database, another
        # process) means the market is not ours alone, so stop rather than stack a second order on it.
        unowned = [o for o in known if _has_exposure(o)]
        if unowned:
            if self.manual:
                try:
                    with self._db() as db:
                        approved = all(self.manual._owner(db, o) in ("manual", "exit") for o in unowned)
                except manual_exit.EvidenceError:
                    approved = False
                if approved:
                    return self._skip(ticker, "manual_position", "live")
            self.halt("unowned_orders", "Kalshi already shows %d order(s) on %s that this database does not know "
                      "about, e.g. %s" % (len(unowned), ticker, unowned[0].get("order_id")))
            return EntryResult("halted", "unowned_orders", ticker, cid, "", "live")

        # Reduce the requested size to what the balance covers, including the taker fee.
        price = Decimal(limit) / 100
        def required(n):
            fee = (Decimal("0.07") * n * price * (1 - price)).quantize(Decimal("0.01"),
                                                                        rounding=ROUND_CEILING)
            return price * n + fee
        if required(contracts) > balance:
            low, high = 1, contracts
            while low < high:
                middle = (low + high + 1) // 2
                if required(middle) <= balance:
                    low = middle
                else:
                    high = middle - 1
            contracts = low
        cost = required(contracts)
        if balance < cost:
            self.halt("insufficient_funds", "balance $%s is below the $%s cost of one entry" % (balance, cost))
            return EntryResult("halted", "insufficient_funds", ticker, cid, "", "live")
        # the preflight calls took time: judge the caller's ages and the time to the close again, as of now
        later = self._now()
        elapsed = max(0.0, (later - now).total_seconds())
        problem = risk.check_entry(s, direction, observed, _older(ages[0], elapsed), _older(ages[1], elapsed),
                                   ages[2], ages[3], (close_dt - later).total_seconds())
        if problem:
            return self._entry_skip(ticker, problem, "live", direction, observed, ages[2], ages[3])
        now = later
        expiration_ts = risk.order_expiry(now.timestamp(), close_dt.timestamp(), s)
        try:
            kc.order_body(ticker, outcome, limit, contracts, cid, exchange_index=s.exchange_index,
                          expiration_ts=expiration_ts, post_only=False)
        except ValueError as exc:
            LOG.error("trade error | ticker=%s | order parameters rejected before sending: %s", ticker, exc)
            return self._skip(ticker, "invalid_order_params", "live")

        row = self._new_row(ticker, direction, outcome, cid, limit, "live", "submitting", now,
                            datetime.fromtimestamp(expiration_ts, timezone.utc), close_dt, balance, contracts)
        if not self._insert(row):
            # the unique index also refuses a second open live order for another market
            same = self._q("SELECT 1 AS one FROM trader_orders WHERE ticker = %s", (ticker,))
            if self.manual and not same and self._q("SELECT 1 AS one FROM manual_positions "
                                                    "WHERE scope = %s AND ticker = %s AND status <> 'entry'",
                                                    (self.manual.scope, ticker)):
                return self._skip(ticker, "manual_position", "live")
            return self._skip(ticker, "already_attempted" if same else "other_market_open", "live")
        _log(logging.INFO, "order", ticker=ticker, direction=direction, outcome=outcome, side=row["book_side"],
             observed_ask_cents=observed, price_cents=limit, yes_price_cents=row["yes_price_cents"],
             contracts=contracts, status="submitting",
             entry="taker", cap=s.max_entry_cents,
             client_order_id=cid, balance=balance)
        blocked = self.blocked()          # the kill switch may have been thrown while the preflight ran
        if blocked:
            self._set_row(row, status="rejected", reconciled_at=iso(self._now()),
                          error=("blocked before sending: %s" % blocked)[:300])
            return EntryResult("halted", blocked, ticker, cid, "", "live")
        try:
            resp = self._api(client.create_order, ticker, outcome, limit, contracts, cid,
                             expiration_ts=expiration_ts, post_only=False)
        except kc.KalshiError as exc:
            return self._send_failed(row, exc)
        except Exception as exc:
            # Cannot tell whether the request left this machine: treat as unknown and stop.
            LOG.exception("trade error | ticker=%s | unexpected %s while sending", ticker, type(exc).__name__)
            self._set_row(row, status="unknown", error=("%s: %s" % (type(exc).__name__, exc))[:300])
            self.halt("unexpected_%s" % type(exc).__name__, str(exc))
            return EntryResult("unknown", "unexpected_%s" % type(exc).__name__, ticker, cid, "", "live")
        try:
            return self._after_create(client, row, resp)
        except Exception as exc:
            # Kalshi accepted the order and handling the reply failed: the order may be resting, so this is not an
            # error "nothing sent". The row stays as it was written and manage() resolves it.
            LOG.exception("trade error | ticker=%s | unexpected %s after the order was accepted", ticker,
                          type(exc).__name__)
            self.halt("unexpected_%s" % type(exc).__name__, str(exc))
            return EntryResult("unknown", "unexpected_%s" % type(exc).__name__, ticker, cid, "", "live")

    def _market_problem(self, market, close_dt, now):
        s = self.settings
        if market.get("status") != "active":
            return "market_not_active"
        if market.get("exchange_index") != s.exchange_index:
            return "wrong_exchange_index"
        if close_dt is None:
            return "no_close_time"
        if (close_dt - now).total_seconds() < s.min_seconds_to_close:
            return "too_close_to_close"
        return None

    def _send_failed(self, row, exc):
        """The create call raised. Definitive refusals are rejected; a timeout or 5xx leaves the order unknown."""
        action, reason = risk.classify_error(exc)
        unknown = action == "unknown"
        fields = {"status": "unknown" if unknown else "rejected", "error": ("%s: %s" % (reason, exc))[:300]}
        if not unknown:
            fields["reconciled_at"] = iso(self._now())
        self._set_row(row, **fields)
        _log(logging.WARNING, "order", ticker=row["ticker"], status=fields["status"], reason=reason, error=exc,
             client_order_id=row["client_order_id"])
        status = {"unknown": "unknown", "halt": "halted", "skip": "skipped"}.get(action, "rejected")
        return EntryResult(status, reason, row["ticker"], row["client_order_id"], "", "live")

    def _after_create(self, client, row, resp):
        cid, ticker, contracts = row["client_order_id"], row["ticker"], row["contracts"]
        order_id = resp.get("order_id")
        echoed = resp.get("client_order_id")
        problem = None
        if echoed not in (None, "", cid):
            problem = "Kalshi echoed client_order_id %r, expected %r" % (echoed, cid)
            self.halt("order_mismatch", problem)
        if not order_id:
            self._set_row(row, status="unknown", error="accepted without an order_id")
            _log(logging.WARNING, "order", ticker=ticker, status="unknown", reason="no_order_id", client_order_id=cid)
            return EntryResult("unknown", "no_order_id", ticker, cid, "", "live")
        fill_raw, remaining_raw = resp.get("fill_count"), resp.get("remaining_count")
        fill, remaining = kc.dec(fill_raw), kc.dec(remaining_raw)
        if fill_raw in (None, "") or remaining_raw in (None, ""):
            status = "unknown"
        elif remaining > 0:
            status = "partial" if fill > 0 else "resting"
        elif fill >= contracts:
            status = "filled"
        else:
            status = "unknown"  # accepted but neither resting nor filled: the read-back says what happened
        row = self._set_row(row, status=status, exchange_order_id=order_id, filled=fill)
        _log(logging.INFO, "order", ticker=ticker, status=status, order_id=order_id, fill=fill, remaining=remaining,
             client_order_id=cid)
        if fill > 0:
            _log(logging.INFO, "fill", ticker=ticker, order_id=order_id, filled=fill,
                 note="filled at placement")
        problem = self._verify_placed(client, row) or problem
        row = self._reload(row)
        if problem:
            return EntryResult("halted", "order_mismatch", ticker, cid, order_id, "live")
        return self._verified_result(row)

    def _verified_result(self, row):
        """The EntryResult for an accepted order, from the status its read-back left in the row (not from the
        create reply: Kalshi can cancel an order the moment it is placed)."""
        ticker, cid, order_id = row["ticker"], row["client_order_id"], row["exchange_order_id"]
        status = row["status"]
        if status in ("resting", "partial", "filled"):
            return EntryResult("placed", "", ticker, cid, order_id, "live")
        if status == "canceled":
            if (num(row["filled"]) or Decimal(0)) > 0:
                return EntryResult("placed", "canceled_after_partial_fill", ticker, cid, order_id, "live")
            _log(logging.WARNING, "order", ticker=ticker, status="canceled", reason="canceled_on_placement",
                 order_id=order_id, client_order_id=cid)
            return EntryResult("rejected", "canceled_on_placement", ticker, cid, order_id, "live")
        return EntryResult("unknown", "unconfirmed", ticker, cid, order_id, "live")  # manage() resolves it

    def _verify_placed(self, client, row):
        """Read the order back now and check side, price and size. Returns the problem text, or None."""
        for attempt in range(VERIFY_TRIES):
            if attempt:
                self._sleep(0.4)
            try:
                order = self._api(client.get_order, row["exchange_order_id"], expect=(404,))
            except kc.KalshiAPIError as exc:
                if exc.status == 404:
                    continue
                return None
            except kc.KalshiError:
                return None
            _, problem = self._apply_order(client, row, order, self._now())
            return problem
        return None

    # ---- manage: cancel, refresh, reconcile

    def manage(self, now=None):
        """Cancel due orders, refresh and reconcile live ones. Cheap and silent when there is nothing to do.
        Call it every cycle. Never raises. Returns a small summary dict."""
        try:
            return self._manage(now or self._now())
        except Exception as exc:
            LOG.exception("trade error | manage failed: %s: %s", type(exc).__name__, exc)
            return {"error": type(exc).__name__}

    def _manage(self, now):
        rows = self._q("SELECT * FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL "
                       "ORDER BY created_at")
        summary = {"orders": len(rows), "cancels": 0, "reconciled": 0}
        if not rows:
            return summary
        try:
            client = self._get_client()
        except kc.KalshiError as exc:
            LOG.error("trade error | cannot manage live orders, the Kalshi client failed to start: %s", exc)
            summary["error"] = "no_credentials"
            return summary
        try:
            blocked = self.blocked() or (None if self.settings.live else "live_off")
        except Exception:
            blocked = "state_unreadable"  # cancelling is the safe direction when the flags cannot be read
        for row in rows:
            try:
                self._advance(client, row, now, blocked, summary)
            except kc.KalshiError as exc:
                _log(logging.WARNING, "error", ticker=row["ticker"], stage="manage", error=exc)
            except Exception as exc:
                LOG.exception("trade error | ticker=%s | unexpected %s while managing", row["ticker"],
                              type(exc).__name__)
                self.halt("unexpected_%s" % type(exc).__name__, "%s: %s" % (row["ticker"], exc))
        return summary

    def _advance(self, client, row, now, blocked, summary):
        status = row["status"]
        cancelled = False
        if status in ("submitting", "unknown"):
            order = self._resolve_unknown(client, row, now)
            if order is None:
                row = self._reload(row)
                if row["status"] != "not_found":
                    return
            else:
                row, _ = self._apply_order(client, row, order, now)
        elif status in ("resting", "partial", "cancel_requested"):
            if status != "cancel_requested" and row["exchange_order_id"]:
                reason = self._cancel_reason(row, now, blocked)
                if reason:
                    # A cancel needs only the order id we hold, so it goes out before the read: a read that
                    # fails or hangs must not delay it.
                    self._cancel(client, row, reason, now)
                    summary["cancels"] += 1
                    row, cancelled = self._reload(row), True
            try:
                order = self._read_order(client, row, now)
            except kc.KalshiError as exc:
                _log(logging.WARNING, "error", ticker=row["ticker"], stage="read_order", error=exc)
                if status == "cancel_requested":
                    # The pending cancel cannot be confirmed; send it again once the recheck wait is over.
                    reason = self._cancel_reason(row, now, blocked)
                    if reason:
                        self._cancel(client, row, reason, now)
                        summary["cancels"] += 1
                return
            if order is None:
                return
            row, _ = self._apply_order(client, row, order, now, cancel_on_problem=not cancelled)
        if row["status"] in ("resting", "partial", "cancel_requested"):
            reason = None if cancelled else self._cancel_reason(row, now, blocked)
            if reason:
                self._cancel(client, row, reason, now)
                summary["cancels"] += 1
            return
        if row["status"] in ("filled", "canceled", "not_found"):
            self._reconcile(client, row, now, summary)

    def _reload(self, row):
        rows = self._q("SELECT * FROM trader_orders WHERE client_order_id = %s", (row["client_order_id"],))
        return rows[0] if rows else row

    def _resolve_unknown(self, client, row, now):
        """The order for a submitting/unknown row, or None while it cannot be found yet."""
        order = self._api(client.find_order, row["ticker"], row["client_order_id"])
        if order:
            return order
        created, expires = parse_time(row["created_at"]), parse_time(row["expires_at"])
        if (now - created).total_seconds() >= UNKNOWN_GRACE_S and (expires is None or now > expires):
            self._set_row(row, status="not_found", error="Kalshi has no order with this client_order_id")
            _log(logging.WARNING, "order", ticker=row["ticker"], status="not_found", client_order_id=row["client_order_id"])
        return None

    def _read_order(self, client, row, now):
        try:
            return self._api(client.get_order, row["exchange_order_id"], expect=(404,))
        except kc.KalshiAPIError as exc:
            if exc.status != 404:
                raise
        if (now - parse_time(row["created_at"])).total_seconds() >= READ_LAG_S:
            self._set_row(row, status="unknown", error="order read returned 404; resolving by client_order_id")
            _log(logging.WARNING, "order", ticker=row["ticker"], status="unknown", reason="read_404",
                 client_order_id=row["client_order_id"])
        return None

    def _apply_order(self, client, row, order, now, cancel_on_problem=True):
        """Fold an order read back from Kalshi into the row. Returns (row, problem); a side/price/size
        mismatch halts trading and, unless a cancel was just sent, cancels the order."""
        cid, ticker = row["client_order_id"], row["ticker"]
        problem = kc.order_problem(order, ticker, row["outcome"], row["price_cents"], row["contracts"])
        if problem:
            self.halt("order_mismatch", "%s %s: %s" % (ticker, cid, problem))
        state = order.get("status")
        fill = kc.dec(order.get("fill_count_fp"))
        if state == "resting":
            status = "partial" if fill > 0 else "resting"
            if row["status"] == "cancel_requested":
                status = "cancel_requested"
        elif state == "executed":
            status = "filled"
        elif state == "canceled":
            status = "canceled"
        else:
            self.halt("unexpected_order_status", "%s %s: status %r" % (ticker, cid, state))
            status = row["status"]
        fields = {}
        if status != row["status"]:
            fields["status"] = status
        if (num(row["filled"]) or Decimal(0)) != fill:
            fields["filled"] = fill
        if order.get("order_id") and row["exchange_order_id"] != order["order_id"]:
            fields["exchange_order_id"] = order["order_id"]
        if problem:
            fields["error"] = ("order_mismatch: " + problem)[:300]
        if fields:
            old_fill = num(row["filled"]) or Decimal(0)
            row = self._set_row(row, **fields)
            if fill > old_fill:
                _log(logging.INFO, "fill", ticker=ticker, order_id=row["exchange_order_id"], filled=fill,
                     contracts=row["contracts"], price_cents=row["price_cents"], outcome=row["outcome"])
            if status == "canceled" and "status" in fields:
                _log(logging.INFO, "cancel", ticker=ticker, order_id=row["exchange_order_id"], result="confirmed",
                     filled=fill)
        if cancel_on_problem and problem and row["status"] in ("resting", "partial", "cancel_requested"):
            self._cancel(client, row, "order_mismatch", now)
            row = self._reload(row)
        return row, problem

    def _cancel_reason(self, row, now, blocked):
        s = self.settings
        if row["status"] == "cancel_requested":
            asked = parse_time(row["cancel_requested_at"])
            if asked is not None and (now - asked).total_seconds() < CANCEL_RECHECK_S:
                return None
            return "cancel_pending"
        if blocked:
            return blocked
        expires, close = parse_time(row["expires_at"]), parse_time(row["close_time"])
        if expires is not None and now >= expires:
            return "ttl"
        if close is not None and now >= close - timedelta(seconds=s.cancel_before_close_s):
            return "close"
        return None

    def _cancel(self, client, row, reason, now):
        cid, ticker, oid = row["client_order_id"], row["ticker"], row["exchange_order_id"]
        attempts = int(row["cancel_attempts"] or 0) + 1
        try:
            resp = self._api(client.cancel_order, oid, ticker, expect=(404,))
            result = "reduced_by=%s" % kc.dec(resp.get("reduced_by"))
        except kc.KalshiAPIError as exc:
            if exc.status != 404:
                return self._cancel_failed(row, attempts, exc)
            result = "not_found (already filled, expired or canceled)"
        except kc.KalshiError as exc:
            return self._cancel_failed(row, attempts, exc)
        self._set_row(row, status="cancel_requested", cancel_requested_at=iso(now), cancel_attempts=attempts)
        _log(logging.INFO, "cancel", ticker=ticker, order_id=oid, reason=reason, result=result, attempt=attempts,
             client_order_id=cid)
        if attempts >= MAX_CANCEL_ATTEMPTS:
            self.halt("cancel_failed", "%s: the order is not confirmed cancelled after %d cancel requests"
                      % (ticker, attempts))

    def _cancel_failed(self, row, attempts, exc):
        self._set_row(row, cancel_attempts=attempts)
        _log(logging.WARNING, "cancel", ticker=row["ticker"], order_id=row["exchange_order_id"], result="failed",
             attempt=attempts, error=exc)
        if attempts >= MAX_CANCEL_ATTEMPTS:
            self.halt("cancel_failed", "%s: %d cancel attempts failed, last: %s" % (row["ticker"], attempts, exc))

    # ---- reconcile

    def _mismatch(self, row, now, kind, detail):
        """Record a mismatch; True once it has outlasted the grace period and halted trading. Each kind has its
        own clock: a different kind starts a new one instead of inheriting the time the last one began."""
        since = parse_time(row.get("mismatch_since"))
        if since is None or row.get("mismatch_kind") != kind:
            self._set_row(row, mismatch_since=iso(now), mismatch_kind=kind)
            row["mismatch_since"], row["mismatch_kind"] = iso(now), kind
            _log(logging.WARNING, "reconcile", ticker=row["ticker"], waiting=kind, detail=detail)
            return False
        if (now - since).total_seconds() < RECONCILE_GRACE_S:
            return False
        self.halt(kind, "%s %s: %s" % (row["ticker"], row["client_order_id"], detail))
        return True

    def _clear_mismatch(self, row, kind):
        """A check that passes again ends its own pending mismatch; another kind's clock keeps running."""
        if row.get("mismatch_kind") == kind:
            self._set_row(row, mismatch_since=None, mismatch_kind=None)
            row["mismatch_since"] = row["mismatch_kind"] = None
            _log(logging.INFO, "reconcile", ticker=row["ticker"], cleared=kind)

    @staticmethod
    def _fill_totals(fills, outcome):
        """(cost, fees) in dollars for our side of the fills."""
        key = "yes_price_dollars" if outcome == "yes" else "no_price_dollars"
        cost = fees = Decimal(0)
        for fill in fills:
            if fill.get(key) in (None, ""):
                raise ValueError("fill %s has no %s" % (fill.get("fill_id"), key))
            cost += kc.dec(fill.get("count_fp")) * kc.dec(fill[key])
            fees += kc.dec(fill.get("fee_cost"))
        return cost, fees

    def _fills_since_creation(self, client, row):
        """Every fill on the account since the order was created, whatever the market (Kalshi lists fills without
        a ticker filter). The start is moved back by the clock-skew limit plus a little, so a local clock that is
        off by that much cannot hide the order's own fills."""
        created = parse_time(row["created_at"])
        if created is None:
            raise ValueError("order %s has no readable created_at" % row["client_order_id"])
        since = int(created.timestamp()) - int(math.ceil(self.settings.max_clock_skew_s + FILLS_SLACK_S))
        return self._api(client.list_fills, min_ts=since)

    def _reconcile(self, client, row, now, summary):
        """Check fills, settlement and balance for a finished order. A mismatch halts trading and closes the row."""
        s, ticker = self.settings, row["ticker"]
        oid, filled = row["exchange_order_id"], num(row["filled"]) or Decimal(0)
        ours, foreign, pending_manual, verified_manual = [], [], None, 0
        for fill in self._fills_since_creation(client, row):
            (ours if oid and fill.get("order_id") == oid else foreign).append(fill)
        if foreign and self.manual:
            unexplained, orders = [], {}
            for fill in foreign:
                order_id = fill.get("order_id")
                try:
                    if not isinstance(order_id, str) or not order_id:
                        raise manual_exit.EvidenceError("missing exchange order ID")
                    if order_id not in orders:
                        orders[order_id] = self._api(client.get_order, order_id, expect=(404,))
                    owner = self.manual.classify_fill(fill, orders[order_id])
                    verified_manual += 1
                    _log(logging.INFO, "manual_fill", ticker=fill["ticker"], order_id=order_id, owner=owner)
                except kc.KalshiAPIError as exc:
                    if exc.status != 404:
                        raise
                    unexplained.append(fill)
                except manual_exit.PendingExit as exc:
                    pending_manual = str(exc)
                except manual_exit.EvidenceError as exc:
                    _log(logging.WARNING, "manual_fill", order_id=order_id, reason=exc)
                    unexplained.append(fill)
            foreign = unexplained
        if foreign:
            seen = sorted({"%s on %s" % (f.get("order_id") or "no order id", f.get("ticker")) for f in foreign})
            self.halt("unknown_fill", "%s: %d fill(s) since the order was created belong to other orders (%s); do "
                      "not trade this account by hand while the bot runs" % (ticker, len(foreign), "; ".join(seen[:3])))
            return self._finish(row, ours, summary, now, issue="unknown_fill")
        if self.manual and pending_manual:
            if self._mismatch(row, now, "manual_exit_unverified", pending_manual):
                return self._finish(row, ours, summary, now, issue="manual_exit_unverified")
            return
        if self.manual:
            self._clear_mismatch(row, "manual_exit_unverified")
        got = sum((kc.dec(f.get("count_fp")) for f in ours), Decimal(0))
        if got != filled:
            detail = "order shows %s filled but its fills sum to %s" % (filled, got)
            if not self._mismatch(row, now, "fills_mismatch", detail):
                return
            return self._finish(row, ours, summary, now, issue="fills_mismatch")
        self._clear_mismatch(row, "fills_mismatch")

        cost, fees = self._fill_totals(ours, row["outcome"])
        result, payout = None, Decimal(0)
        if filled > 0:
            market = self._api(client.get_market, ticker, auth=False)
            result = market.get("result") or ""
            if market.get("status") != "finalized" or result not in ("yes", "no"):
                close = parse_time(row["close_time"])
                if close is not None and (now - close).total_seconds() > SETTLE_GRACE_S:
                    self.halt("settlement_overdue", "%s is %s with result %r, %d s after the close"
                              % (ticker, market.get("status"), result, (now - close).total_seconds()))
                return
            payout = filled if result == row["outcome"] else Decimal(0)
        pnl = payout - cost - fees

        before, balance, issue = num(row["balance_before"]), None, None
        if before is not None:
            balance = self._api(client.get_balance, s.exchange_index, force=True)["dollars"]
            expected = before - cost - fees + payout
            if not risk.balance_matches(expected, balance, s, row["contracts"]):
                detail = "expected $%s after settlement, balance is $%s" % (expected, balance)
                if verified_manual:
                    detail += "; %d verified manual fill(s), cash impact not provable from balance reads" % verified_manual
                if not self._mismatch(row, now, "balance_mismatch", detail):
                    return
                issue = "balance_mismatch"
        self._finish(row, ours, summary, now, result=result, cost=cost, fees=fees, payout=payout, pnl=pnl,
                     balance=balance, issue=issue)

    def _finish(self, row, fills, summary, now, *, result=None, cost=None, fees=None, payout=None, pnl=None,
                balance=None, issue=None):
        for fill in fills:
            price = fill["yes_price_dollars"] if row["outcome"] == "yes" else fill["no_price_dollars"]
            self._x("INSERT INTO trader_fills (fill_id, client_order_id, exchange_order_id, ticker, outcome, "
                    "contracts, price, fee, is_taker, filled_at, recorded_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (fill.get("fill_id"), row["client_order_id"], row["exchange_order_id"], row["ticker"],
                     row["outcome"], kc.dec(fill.get("count_fp")), kc.dec(price), kc.dec(fill.get("fee_cost")),
                     bool(fill.get("is_taker")), fill.get("created_time"), iso(now)))
        self._set_row(row, result=result, cost=cost, fees=fees, payout=payout, pnl=pnl, reconciled_at=iso(now),
                      mismatch_since=None, mismatch_kind=None, error=issue or row.get("error"))
        summary["reconciled"] += 1
        _log(logging.ERROR if issue else logging.INFO, "reconcile", ticker=row["ticker"], status=row["status"],
             outcome=row["outcome"], filled=row["filled"], result=result, cost=cost, fees=fees, payout=payout,
             pnl=pnl, balance=balance, issue=issue, client_order_id=row["client_order_id"])
        try:
            if num(row["filled"]) and result in ("yes", "no") and all(
                    value is not None for value in (cost, fees, payout, pnl)):
                _log(logging.INFO, "result", ticker=row["ticker"], mode=row["mode"], side=row["direction"],
                     price="%sc" % format((cost / num(row["filled"]) * 100).normalize(), "f"),
                     filled=row["filled"], outcome="WIN" if result == row["outcome"] else "LOSS",
                     pnl="%s$%.2f" % ("+" if pnl >= 0 else "-", abs(pnl)), fees="$%.2f" % fees)
                self.log_totals()
        except Exception:
            LOG.exception("trade error | result logging failed | ticker=%s", _clean(row["ticker"]))

    def log_totals(self):
        """Log settled live fills without initializing or modifying the database."""
        conn = None
        try:
            conn = self._connect()
            cur = conn.cursor()
            try:
                cur.execute("""SELECT
                    COUNT(*), COALESCE(SUM(complete), 0),
                    COALESCE(SUM(CASE WHEN complete = 1 AND result = outcome THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN complete = 1 THEN pnl ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN complete = 1 THEN fees ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN complete = 1 THEN filled ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN filled = 1 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN filled = 2 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN filled = 3 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN filled = 4 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN filled = 5 THEN 1 ELSE 0 END), 0)
                    FROM (SELECT result, outcome, pnl, fees, filled,
                                 CASE WHEN result IN ('yes', 'no') AND outcome IN ('yes', 'no')
                                           AND pnl IS NOT NULL AND fees IS NOT NULL
                                      THEN 1 ELSE 0 END AS complete
                          FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NOT NULL AND filled > 0) settled""")
                total, count, wins, pnl, fees, filled, *sizes = cur.fetchone()
            finally:
                cur.close()
            pnl, fees = Decimal(str(pnl)), Decimal(str(fees))
            rate = "N/A" if not count else "%.1f%%" % (100 * wins / count)
            LOG.info("trade totals | live trades %d | filled contracts %s | wins %d | losses %d | win rate %s | "
                     "pnl %s$%.2f | fees $%.2f%s | sizes 1x:%d 2x:%d 3x:%d 4x:%d 5x:%d other:%d",
                     count, format(Decimal(str(filled)).normalize(), "f"), wins, count - wins, rate,
                     "+" if pnl >= 0 else "-", abs(pnl), fees,
                     " | incomplete %d" % (total - count) if total != count else "",
                     *sizes, total - sum(sizes))
        except Exception as exc:
            LOG.error("trade totals | unavailable | %s", type(exc).__name__)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    LOG.exception("trade totals | connection close failed")

    # ---- status

    def status(self):
        """Settings, halt and kill state, open orders, recent orders and today's live P&L (no secrets)."""
        s, now = self.settings, self._now()
        columns = ("ticker, direction, mode, status, outcome, price_cents, contracts, filled, result, pnl, "
                   "created_at, error")
        today = self._q("SELECT pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL "
                        "AND reconciled_at >= %s", (iso(risk.et_day_start(now)),))
        status = {
            "mode": self._mode(),
            "settings": s.describe(),
            "kill_switch_env": s.kill_switch,
            "kill_switch_db": self._state("kill_switch") == "1",
            "halt": self._state("halt") or self._unsaved_halt or None,
            "open_orders": self._q("SELECT %s FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL "
                                   "ORDER BY created_at" % columns),
            "recent": self._q("SELECT %s FROM trader_orders ORDER BY created_at DESC LIMIT 10" % columns),
            "pnl_today_live": str(sum((num(r["pnl"]) for r in today), Decimal(0))),
        }
        if self.manual:
            status["manual_exit_pending"] = self.manual.pending()
        return status


# ---- module-level API used by bot.py --------------------------------------------------------------------

passive_limit = risk.passive_limit
_default = None


def get_trader():
    global _default
    if _default is None:
        _default = Trader()
    return _default


def enter(ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask, close_time=None,
          contracts=None):
    """See Trader.enter. Never raises; invalid settings come back as status 'error'."""
    try:
        trader = get_trader()
    except ValueError as exc:
        LOG.error("trade error | invalid settings, nothing was placed: %s", exc)
        return EntryResult("error", "bad_settings", str(ticker))
    return trader.enter(ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask,
                        close_time, contracts)


def enter_decision(decision):
    """See Trader.enter_decision: the one call bot.hand_to_trader needs. Never raises."""
    try:
        trader = get_trader()
    except ValueError as exc:
        LOG.error("trade error | invalid settings, nothing was placed: %s", exc)
        ticker = decision.get("ticker") if isinstance(decision, dict) else None
        return EntryResult("error", "bad_settings", str(ticker))
    return trader.enter_decision(decision)


def manage(now=None):
    """See Trader.manage. Never raises."""
    try:
        trader = get_trader()
    except ValueError as exc:
        LOG.error("trade error | invalid settings, cannot manage orders: %s", exc)
        return {"error": "bad_settings"}
    return trader.manage(now)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect and control the trader (database flags only).")
    parser.add_argument("command", choices=["status", "manage", "kill", "unkill", "halt", "resume", "approve-manual"])
    parser.add_argument("reason", nargs="?", default="manual", help="reason text for the halt command")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        trader = Trader()
        if args.command == "status":
            print(json.dumps(trader.status(), indent=2, default=str))
        elif args.command == "manage":
            print(json.dumps(trader.manage(), default=str))
        elif args.command == "kill":
            trader.kill()
            print("kill switch ON (database flag). The next manage() cycle cancels resting orders.")
        elif args.command == "unkill":
            trader.unkill()
            print("database kill flag cleared. KILL_SWITCH env var, if set, still applies.")
        elif args.command == "halt":
            print("halted" if trader.halt("manual", args.reason) else "already halted")
        elif args.command == "approve-manual":
            if trader.manual is None or args.reason == "manual":
                raise ValueError("approve-manual requires manual auto-sell enabled and an exchange order ID")
            trader.manual.approve(trader._get_client().get_order(args.reason), args.reason, iso(trader._now()))
            print("Manual order approved. Existing halts were not changed.")
        else:
            trader.resume()
            print("halt cleared. Entries are allowed again if the kill switch is off.")
    except Exception as exc:
        print("failed: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
