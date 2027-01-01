"""Order lifecycle for 15-minute markets: entry, cancel and reconciliation. Paper by default.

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
import atexit
import json
import logging
import math
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Optional

import kalshi_client as kc
import allocator
import risk
from log_config import PACIFIC, PROCESS_STARTED_AT, configure_logging
from settings_env import Environment

LOG = logging.getLogger("btc15.trader")

SERIES_PREFIX = kc.SERIES + "-"
ACTIVE = ("submitting", "resting", "partial", "unknown", "cancel_requested")
UNKNOWN_GRACE_S = 120.0      # an order Kalshi still cannot find after this (and past its expiry) is not_found
LEASE_RETRY_FIRST_S = 5.0    # allocator lease retries back off 5, 10, 20, 40 s, then every 60 s
LEASE_RETRY_MAX_S = 60.0
LEASE_CHECK_S = 60.0         # how often a held lease's connection is verified
LEASE_STOP_JOIN_S = 15.0     # shutdown waits this long for the keeper: store.connect's 10 s connect timeout,
                             # the one lease step that cannot be cancelled, plus margin
READ_LAG_S = 30.0            # Kalshi's order reads are eventually consistent: a new order may 404 briefly
RECONCILE_GRACE_S = 120.0    # fills and balance may trail an order; a mismatch past this halts trading
SETTLE_GRACE_S = 600.0       # a filled order unsettled this long after the close halts trading
CANCEL_RECHECK_S = 15.0      # wait this long for a cancel to show before sending another
FILLS_SLACK_S = 5.0          # reconcile reads fills from (clock-skew limit + this) before the order was created
MAX_CANCEL_ATTEMPTS = 3
VERIFY_TRIES = 3
STATEMENT_TIMEOUT_MS = 20000  # a stalled database must not freeze the bot's cycle inside a trade call
ORDERS_LOCK = 1550001502
COIN_RELATION = re.compile(r"\btrader_(?=(?:orders|fills|state|order_slot|open_live|one_open_live)\b|orders_)")
_TS = "%Y-%m-%dT%H:%M:%S.%fZ"
ENTRY_KINDS = ("opening", "late", "late70")
ENTRY_KIND_CHECK = f"CONSTRAINT trader_entry_kind_slots CHECK (entry_kind IN {ENTRY_KINDS})"
ENTRY_KIND_COLUMN = f"TEXT NOT NULL DEFAULT 'opening' {ENTRY_KIND_CHECK}"
TOTAL_LABELS = ("Early", "Late 80", "Late 70", "Sniper", "Late 80/sniper (pre-split)")

SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS trader_orders (
        client_order_id TEXT PRIMARY KEY,
        ticker TEXT NOT NULL,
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
        mismatch_kind TEXT,
        entry_kind {ENTRY_KIND_COLUMN},
        late_rule TEXT
    )""",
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
    ("trader_orders", "entry_kind", ENTRY_KIND_COLUMN),
    ("trader_orders", "late_rule", "TEXT"),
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


def _money(value):
    return f"{'-' if value < 0 else '+'}${abs(value):.2f}"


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

    def __init__(self, conn, coins=False):
        self.conn = conn
        self.coins = coins
        self.lite = type(conn).__module__.split(".")[0] == "sqlite3"

    def run(self, sql, params=()):
        if self.coins:
            sql = COIN_RELATION.sub("coin_trader_", sql)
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
                    "WHERE table_schema = current_schema() AND table_name = %s",
                    (f"coin_{table}" if self.coins else table,)).fetchall()}
            if column not in have:      # checked first: ALTER TABLE takes a lock even when it changes nothing
                self.run("ALTER TABLE %s ADD COLUMN %s%s %s" % (table, "" if self.lite else "IF NOT EXISTS ",
                                                                column, kind))

    def order_lock(self):
        if self.lite:
            self.run("BEGIN IMMEDIATE")
        else:
            self.run("SELECT pg_advisory_xact_lock(%s)", (ORDERS_LOCK,))

    def migrate_orders(self):
        self.add_missing_columns(COLUMNS_ADDED_LATER)
        if self.lite:
            unique_ticker = any(r[3] == "u" for r in self.run("PRAGMA index_list(trader_orders)").fetchall())
            ddl = self.run("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'trader_orders'").fetchone()[0]
            if unique_ticker or "CONSTRAINT trader_entry_kind_slots" not in ddl:
                # SQLite cannot drop inline constraints; copy the existing order history by column name.
                names = ", ".join(r[1] for r in self.run("PRAGMA table_info(trader_orders)").fetchall())
                self.run("ALTER TABLE trader_orders RENAME TO trader_orders_legacy")
                self.run(SCHEMA[0])
                self.run(f"INSERT INTO trader_orders ({names}) SELECT {names} FROM trader_orders_legacy")
                self.run("DROP TABLE trader_orders_legacy")
        else:
            legacy = self.run("SELECT 1 FROM pg_constraint WHERE conrelid = 'trader_orders'::regclass "
                              "AND conname = 'trader_orders_ticker_key'").fetchone()
            if legacy:
                self.run("ALTER TABLE trader_orders DROP CONSTRAINT trader_orders_ticker_key")
            constraints = {r[0] for r in self.run(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'trader_orders'::regclass").fetchall()}
            if "trader_orders_entry_kind_check" in constraints:
                self.run("ALTER TABLE trader_orders DROP CONSTRAINT trader_orders_entry_kind_check")
            if "trader_entry_kind_slots" not in constraints:
                self.run(f"ALTER TABLE trader_orders ADD {ENTRY_KIND_CHECK}")
        self.run("DROP INDEX IF EXISTS trader_one_open_live")
        self.run("CREATE UNIQUE INDEX IF NOT EXISTS trader_order_slot ON trader_orders (ticker, entry_kind)")
        self.run("CREATE INDEX IF NOT EXISTS trader_open_live ON trader_orders (ticker) "
                 "WHERE mode = 'live' AND reconciled_at IS NULL")


@dataclass(frozen=True)
class LateOrder:
    low: int
    cap: int
    contracts: int | risk.BalancePercent
    min_rest: int
    kind: str
    rule: str
    price_buffer_cents: int


class LateSendBlocked(Exception):
    """The late order guard expired before any POST was attempted."""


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
    def __init__(self, settings=None, *, connect=None, client_factory=None, clock=None, sleep=time.sleep,
                 coin_sizes=None, btc_allocation=False, lease_keeper=False):
        self.settings = settings or risk.Settings.from_env()
        self._coin_sizes = dict(coin_sizes or {})
        if self._coin_sizes and (self.settings.subaccount != 1 or self.settings.exchange_index != 2
                                 or kc.SERIES in self._coin_sizes):
            raise ValueError("coin trader requires non-BTC series on subaccount 1 / exchange 2")
        if btc_allocation and (self._coin_sizes or not self.settings.live or self.settings.subaccount != 0
                               or self.settings.exchange_index != 2 or self.settings.env != "prod"):
            raise ValueError("BTC_ALLOCATOR_COORDINATION requires live prod BTC on explicit subaccount 0 / exchange 2")
        self._btc_allocation = btc_allocation
        self._funding = bool(self._coin_sizes) or btc_allocation
        self._allocator_lease = None
        self._lease_attempts, self._lease_retry_at, self._lease_check_at = 0, 0.0, 0.0
        self._lease_waiting_since, self._lease_exit_hook = None, False
        self._lease_delay = LEASE_RETRY_FIRST_S
        self._lease_keeper = lease_keeper and btc_allocation
        self._keeper, self._keeper_stop, self._keeper_guard = None, threading.Event(), threading.Lock()
        self._lease_io = None        # the keeper's in-flight connection, cancelled by stop_allocator_keeper()
        self._connect = connect or _default_connect
        self._client_factory = client_factory or _default_client
        self._clock, self._sleep = time.time if clock is None else clock, sleep
        self._deploy_started_at = (datetime.fromtimestamp(PROCESS_STARTED_AT, timezone.utc)
                                   if clock is None else self._now())
        self._deploy_loss_blocked = False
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
            db = _Db(conn, coins=bool(self._coin_sizes))
            if not self._ready:
                db.order_lock()
                for ddl in SCHEMA:
                    db.run(ddl)
                db.migrate_orders()
                if self._funding:
                    db.run(allocator.DDL)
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

    def _wallet_scope_ready(self, db):
        if not self._coin_sizes or self.settings.env != "prod":
            return True
        return not db.lite and allocator.btc_ready(db)

    def _insert(self, row, *, known_slots=None, funding_epoch=None):
        cols = list(row)
        sql = "INSERT INTO trader_orders (%s) VALUES (%s) ON CONFLICT DO NOTHING" % (
            ", ".join(cols), ", ".join(["%s"] * len(cols)))
        with self._db() as db:
            if row["mode"] == "live":
                db.order_lock()
                if self._funding and allocator.fence(db) != (funding_epoch, False):
                    return False
                if not self._wallet_scope_ready(db):
                    return False
                open_rows = db.run(
                    "SELECT ticker, status FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL"
                ).fetchall()
                if self._open_problem(open_rows, row["ticker"]):
                    return False
                if known_slots is not None:
                    current = db.run(
                        "SELECT client_order_id, reconciled_at FROM trader_orders WHERE ticker = %s AND mode = 'live'",
                        (row["ticker"],)).fetchall()
                    # Do not use a cash read taken across another order's reconciliation.
                    if set(current) != known_slots:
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
        """Record (paper) or place (live) the opening order for this market. Never raises.

        direction: "UP" (buys YES) or "DOWN" (buys NO). limit_price_cents: reference price of the contract being
        bought, before the optional entry buffer.
        best_bid / best_ask: the YES book, in cents. spot_age_s / quote_age_s: age of the BTC price and of the
        Kalshi quote, in seconds (None is refused). close_time: the market close (datetime, ISO text or Unix
        seconds); live trading uses Kalshi's own value. contracts: an optional whole-count request; the configured
        size (fixed count or cash percentage) is used if absent and can reduce an explicit request. Returns an
        EntryResult.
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
        spot_age_s (seconds), close_time and the optional contracts (a whole number from 1, subject to the configured
        size; absent uses the configured size). STAY and any missing or unusable field skip the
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

    def enter_late(self, ticker, close, verdict, settings, *, capture_now=None):
        if settings.mode != "on" or verdict.reason != "trigger":
            return self._skip(ticker, "late_inactive", self._mode())
        rule = getattr(settings, verdict.rule)
        if not rule.enabled:
            return self._skip(ticker, "late_inactive", self._mode())
        row = verdict.row
        book_at = parse_time(row.get("captured_at"))
        now = self._now()
        elapsed = None if book_at is None else (
            (now - book_at).total_seconds() if capture_now is None else capture_now - book_at.timestamp())
        age = _seconds(row.get("spot_age_s"))
        decision = dict(row, decision=verdict.direction, decided_at=now,
                        book_at=None if elapsed is None else now - timedelta(seconds=elapsed),
                        spot_age_s=_older(age, elapsed) if elapsed is not None and elapsed >= 0 else None,
                        close_time=close)
        size = settings.size_for(verdict.rule)
        late = LateOrder(rule.low, rule.high, size, settings.min_rest,
                         "late70" if verdict.rule == "leader70" else "late", verdict.rule, settings.price_buffer_cents)
        try:
            return self._enter_decision(ticker, decision, late=late)
        except Exception as exc:
            LOG.exception("late order entry failed | %s", ticker)
            return EntryResult("error", type(exc).__name__, ticker, mode=self._mode())

    def _enter_decision(self, ticker, d, *, late=None):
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
        if late is not None:
            return self._enter(ticker, direction, limit, _seconds(d.get("spot_age_s")), quote_age, bid, ask,
                               d.get("close_time"), late=late)
        if self._coin_sizes:
            return self._enter(ticker, direction, limit, _seconds(d.get("spot_age_s")), quote_age, bid, ask,
                               d.get("close_time"), contracts, deadline=d.get("scan_deadline"))
        return self.enter(ticker, direction, limit, _seconds(d.get("spot_age_s")),
                          quote_age, bid, ask, d.get("close_time"), contracts)

    def _skip(self, ticker, reason, mode, **details):
        if reason == "price_out_of_band" or self._last_skip.get(ticker) != reason:
            self._last_skip = {ticker: reason}
            _log(logging.INFO, "skip", ticker=ticker, reason=reason, mode=mode, **details)
        return EntryResult("skipped", reason, str(ticker), mode=mode)

    def _entry_skip(self, ticker, reason, mode, direction, limit, bid, ask, late=None):
        if reason != "price_out_of_band":
            return self._skip(ticker, reason, mode)
        price = risk.as_cents(limit)
        low, cap = self._band(late)
        return self._skip(ticker, reason, mode, outcome=risk.outcome_for(direction),
                          entry="taker", price_cents=price,
                          yes_bid_cents=risk.as_cents(bid), yes_ask_cents=risk.as_cents(ask),
                          min_cents=low, cap_cents=cap, band_reason="below_min" if price < low else "above_cap")

    def _band(self, late):
        return (late.low, late.cap) if late else (self.settings.min_entry_cents, self.settings.max_entry_cents)

    def _check_price_and_time(self, direction, observed, ages, close, now, late):
        s = self.settings
        if late:
            if close is None:
                return "no_close_time"
            if risk.order_expiry(now.timestamp(), close.timestamp(), s) - now.timestamp() < late.min_rest:
                return "late_too_late"
            s = replace(s, min_entry_cents=late.low, max_entry_cents=late.cap)
        to_close = None if close is None or late else (close - now).total_seconds()
        return risk.check_entry(s, direction, observed, *ages, to_close)

    def _enter(self, ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask, close_time,
               contracts=None, *, late=None, deadline=None):
        s, now, mode = self.settings, self._now(), self._mode()
        if contracts is not None and (isinstance(contracts, bool) or not isinstance(contracts, int) or contracts < 1):
            return self._skip(ticker, "bad_contracts", mode)
        series = ticker.partition("-")[0] if isinstance(ticker, str) else ""
        size = late.contracts if late else self._coin_sizes.get(series, s.contracts)
        percent = size if isinstance(size, risk.BalancePercent) else None
        if isinstance(size, int):
            contracts = size if contracts is None else min(contracts, size)
        close_dt = parse_time(close_time)
        ages = (spot_age_s, quote_age_s, best_bid, best_ask)
        problem = self._check_price_and_time(direction, limit_price_cents, ages, close_dt, now, late)
        if deadline is not None and now.timestamp() >= deadline:
            problem = "scan_entry_late"
        permitted = (series in self._coin_sizes and "-" in ticker if self._coin_sizes else
                     isinstance(ticker, str) and ticker.startswith(SERIES_PREFIX))
        if not problem and not permitted:
            problem = "wrong_series"
        if problem:
            return self._entry_skip(ticker, problem, mode, direction, limit_price_cents, best_bid, best_ask, late)
        outcome, observed = risk.outcome_for(direction), risk.as_cents(limit_price_cents)
        buffer = late.price_buffer_cents if late else s.entry_buffer_cents
        limit = min(observed + buffer, self._band(late)[1])
        try:
            cid = risk.client_order_id(ticker, outcome, entry_kind=late.kind if late else "opening",
                                       namespace="c15" if self._coin_sizes else "b15")
        except ValueError:
            return self._skip(ticker, "bad_ticker", mode)

        blocked = self.blocked()
        if blocked:
            self._skip(ticker, blocked, mode)
            return EntryResult("halted", blocked, ticker, cid, mode=mode)
        if self._attempted(ticker, late):
            return self._skip(ticker, "already_attempted", mode)
        if s.live:
            gate = self._live_gate(now, ticker)
            if gate:
                status, reason = gate
                if status == "halted":
                    return EntryResult("halted", reason, ticker, cid, mode=mode)
                return self._skip(ticker, reason, mode)
            return self._enter_live(ticker, direction.upper(), outcome, cid, observed, limit, now,
                                    ages, contracts, late, percent=percent, deadline=deadline)
        if percent is not None:
            return self._skip(ticker, "size_requires_live_balance", mode, size_pct=percent)
        return self._enter_paper(ticker, direction.upper(), outcome, cid, observed, limit, now, close_dt, contracts,
                                 late)

    def _attempted(self, ticker, late):
        return self._q("SELECT 1 AS one FROM trader_orders WHERE ticker = %s AND entry_kind = %s",
                       (ticker, late.kind if late else "opening"))

    def _new_row(self, ticker, direction, outcome, cid, limit, mode, status, now, expires, close_dt, balance_before,
                 contracts, late=None):
        """A complete trader_orders row (every column), so code that reads a fresh row sees the same keys as a
        row loaded from the database."""
        side, yes_cents = kc.order_leg(outcome, limit)
        return {
            "client_order_id": cid, "ticker": ticker, "direction": direction, "outcome": outcome,
            "book_side": side, "price_cents": limit, "yes_price_cents": yes_cents,
            "contracts": contracts, "mode": mode,
            "status": status, "exchange_order_id": None,
            "filled": Decimal(0), "created_at": iso(now), "updated_at": iso(now),
            "expires_at": iso(expires) if expires else None, "close_time": iso(close_dt) if close_dt else None,
            "balance_before": balance_before, "result": None, "cost": None, "fees": None, "payout": None,
            "pnl": None, "reconciled_at": None, "error": None, "cancel_attempts": 0,
            "cancel_requested_at": None, "mismatch_since": None, "mismatch_kind": None,
            "entry_kind": late.kind if late else "opening",
            "late_rule": late.rule if late else None,
        }

    def _open_problem(self, rows, ticker):
        prior_unreconciled = False
        for market, state in rows:
            if self._coin_sizes:
                if market.partition("-")[0] == ticker.partition("-")[0]:
                    return "coin_slot_unreconciled"
                continue
            if market == ticker and state in ("unknown", "submitting"):
                return "unresolved_sibling"
            if market != ticker:
                if state in ACTIVE:
                    return "other_market_open"
                prior_unreconciled = True
        return "previous_unreconciled" if prior_unreconciled else None

    def _live_open_problem(self, ticker):
        open_rows = self._q("SELECT ticker, status FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL")
        return self._open_problem(((r["ticker"], r["status"]) for r in open_rows), ticker)

    def _deploy_pnl(self):
        rows = self._q("SELECT pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL "
                       "AND reconciled_at >= %s", (iso(self._deploy_started_at),))
        return sum((num(row["pnl"]) for row in rows), Decimal(0))

    def _daily_pnl(self, now):
        """Net P&L of live orders settled since midnight New York time (9 PM Pacific), read from trader_orders, so a
        restart or redeploy does not reset it."""
        rows = self._q("SELECT pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL "
                       "AND reconciled_at >= %s", (iso(risk.et_day_start(now)),))
        return sum((num(r["pnl"]) for r in rows), Decimal(0))

    def _check_deploy_loss(self, pnl):
        limit = self.settings.deploy_loss_limit
        if not self._deploy_loss_blocked and risk.daily_loss_hit(limit, pnl):
            self._deploy_loss_blocked = True
            LOG.warning("trade deploy loss limit | net=-$%.2f | limit=$%.2f | live entries blocked until restart",
                        -pnl, limit)
        return self._deploy_loss_blocked

    def _live_gate(self, now, ticker):
        """(status, reason) when a live entry must wait, else None: one market at a time, then loss limits."""
        s = self.settings
        if self._deploy_loss_blocked or (s.deploy_loss_limit is not None and self._check_deploy_loss(self._deploy_pnl())):
            return "skipped", "deploy_loss_limit"
        problem = self._live_open_problem(ticker)
        if problem:
            return "skipped", problem
        if s.daily_loss_limit is not None:
            if risk.daily_loss_hit(s.daily_loss_limit, self._daily_pnl(now)):
                return "skipped", "daily_loss_limit"
        if s.max_consecutive_losses is not None:
            rows = self._q("SELECT pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL AND filled > 0 "
                           "AND reconciled_at > %s ORDER BY reconciled_at DESC, created_at DESC, entry_kind LIMIT %s",
                           (self._state("loss_reset_at") or "", s.max_consecutive_losses))
            run = risk.consecutive_losses([num(r["pnl"]) for r in rows])
            if run >= s.max_consecutive_losses:
                self.halt("max_consecutive_losses", "%d losing trades in a row; resume to continue" % run)
                return "halted", "max_consecutive_losses"
        return None

    def _enter_paper(self, ticker, direction, outcome, cid, observed, limit, now, close_dt, contracts, late=None):
        s = self.settings
        expires = (datetime.fromtimestamp(risk.order_expiry(now.timestamp(), close_dt.timestamp(), s), timezone.utc)
                   if late else now + timedelta(seconds=s.order_ttl_s))
        row = self._new_row(ticker, direction, outcome, cid, limit, "paper", "paper", now, expires, close_dt, None,
                            contracts, late)
        row["reconciled_at"] = iso(now)
        if not self._insert(row):
            return self._skip(ticker, "already_attempted", "paper")
        _log(logging.INFO, "paper", ticker=ticker, direction=direction, outcome=outcome, side=row["book_side"],
             observed_ask_cents=observed, buffer=late.price_buffer_cents if late else None,
             price_cents=limit, contracts=contracts, entry="taker", cap=self._band(late)[1],
             client_order_id=cid)
        return EntryResult("paper", "", ticker, cid, "", "paper")

    def _failure(self, ticker, cid, exc):
        """EntryResult for an error raised before any order was written."""
        action, reason = risk.classify_error(exc)
        status = {"halt": "halted", "skip": "skipped", "unknown": "unknown"}.get(action, "error")
        _log(logging.WARNING, "error", ticker=ticker, reason=reason, action=action, error=exc)
        return EntryResult(status, reason, ticker, cid, "", "live")

    def _enter_live(self, ticker, direction, outcome, cid, observed, limit, now, ages, contracts, late=None,
                    *, percent=None, deadline=None):
        s = self.settings
        funding_epoch = None
        if self._funding:
            with self._db() as db:
                funding_epoch, pending = allocator.fence(db)
                ready = self._wallet_scope_ready(db)
            if pending:
                return self._skip(ticker, "allocation_pending", "live")
            if not ready:
                return self._skip(ticker, "btc_wallet_isolation_unverified", "live")
        try:
            client = self._get_client()
        except kc.KalshiError as exc:
            LOG.error("trade error | ticker=%s | cannot start the Kalshi client: %s", ticker, exc)
            return EntryResult("error", "no_credentials", ticker, cid, "", "live")
        known_slots = {(r["client_order_id"], r["reconciled_at"]) for r in self._q(
            "SELECT client_order_id, reconciled_at FROM trader_orders WHERE ticker = %s AND mode = 'live'", (ticker,))}
        try:
            market = self._api(client.get_market, ticker, auth=False)
            close_dt = parse_time(market.get("close_time"))
            problem = self._market_problem(market, close_dt, now, late)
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
        own_rows = self._q("SELECT exchange_order_id, client_order_id, status FROM trader_orders "
                           "WHERE ticker = %s AND mode = 'live'", (ticker,))
        if any(r["status"] in ("submitting", "unknown") for r in own_rows):
            return self._skip(ticker, "unresolved_sibling", "live")
        owned = {r["exchange_order_id"]: r["client_order_id"] for r in own_rows if r["exchange_order_id"]}
        unowned = [o for o in known if _has_exposure(o) and (o.get("order_id") not in owned or
                   o.get("client_order_id") != owned[o["order_id"]])]
        if unowned:
            self.halt("unowned_orders", "Kalshi already shows %d order(s) on %s that this database does not know "
                      "about, e.g. %s" % (len(unowned), ticker, unowned[0].get("order_id")))
            return EntryResult("halted", "unowned_orders", ticker, cid, "", "live")

        if percent is not None:
            sized = percent.contracts_at(balance, limit)
            if sized < 1:
                return self._skip(ticker, "size_below_one", "live", size_pct=percent, balance=balance,
                                  price_cents=limit, contracts=0)
            contracts = sized if contracts is None else min(contracts, sized)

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
            if self._funding:
                with self._db() as db:
                    if allocator.fence(db) != (funding_epoch, False):
                        return self._skip(ticker, "allocation_changed_balance", "live")
            self.halt("insufficient_funds", "balance $%s is below the $%s cost of one entry" % (balance, cost))
            return EntryResult("halted", "insufficient_funds", ticker, cid, "", "live")
        # the preflight calls took time: judge the caller's ages and the time to the close again, as of now
        later = self._now()
        elapsed = max(0.0, (later - now).total_seconds())
        problem = self._check_price_and_time(direction, observed,
                                             (_older(ages[0], elapsed), _older(ages[1], elapsed), *ages[2:]),
                                             close_dt, later, late)
        if deadline is not None and later.timestamp() >= deadline:
            problem = "scan_entry_late"
        if problem:
            return self._entry_skip(ticker, problem, "live", direction, observed, ages[2], ages[3], late)
        expiration_ts = risk.order_expiry(later.timestamp(), close_dt.timestamp(), s)
        try:
            kc.order_body(ticker, outcome, limit, contracts, cid, exchange_index=s.exchange_index,
                          expiration_ts=expiration_ts, post_only=False)
        except ValueError as exc:
            LOG.error("trade error | ticker=%s | order parameters rejected before sending: %s", ticker, exc)
            return self._skip(ticker, "invalid_order_params", "live")

        row = self._new_row(ticker, direction, outcome, cid, limit, "live", "submitting", later,
                            datetime.fromtimestamp(expiration_ts, timezone.utc), close_dt, balance, contracts, late)
        if not self._insert(row, known_slots=known_slots, funding_epoch=funding_epoch):
            reason = ("already_attempted" if self._attempted(ticker, late) else
                      self._live_open_problem(ticker) or "entry_reservation_changed")
            return self._skip(ticker, reason, "live")
        _log(logging.INFO, "order", ticker=ticker, direction=direction, outcome=outcome, side=row["book_side"],
             observed_ask_cents=observed, buffer=late.price_buffer_cents if late else None,
             price_cents=limit, yes_price_cents=row["yes_price_cents"],
             contracts=contracts, status="submitting",
             entry="taker", cap=self._band(late)[1],
             client_order_id=cid, size_pct=percent, balance=balance)
        blocked = self.blocked()          # the kill switch may have been thrown while the preflight ran
        if blocked:
            self._set_row(row, status="rejected", reconciled_at=iso(self._now()),
                          error=("blocked before sending: %s" % blocked)[:300])
            return EntryResult("halted", blocked, ticker, cid, "", "live")
        def check_late_send():
            sending_at = self._now()
            elapsed = max(0, (sending_at - now).total_seconds())
            exchange_now = sending_at.timestamp() + max(0, -(client.skew_s or 0))
            problem = ("scan_entry_late" if deadline is not None and sending_at.timestamp() >= deadline else
                       "late_too_late" if late and expiration_ts - exchange_now < late.min_rest else
                       self._check_price_and_time(direction, observed,
                                                 (_older(ages[0], elapsed), _older(ages[1], elapsed), *ages[2:]),
                                                 close_dt, sending_at, late))
            if problem:
                raise LateSendBlocked(problem)

        try:
            send_guard = {"before_send": check_late_send} if late or deadline is not None else {}
            resp = self._api(client.create_order, ticker, outcome, limit, contracts, cid,
                             expiration_ts=expiration_ts, post_only=False, **send_guard)
        except LateSendBlocked as exc:
            reason = str(exc)
            self._set_row(row, status="rejected", reconciled_at=iso(self._now()), error=reason)
            return self._skip(ticker, reason, "live")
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

    def _market_problem(self, market, close_dt, now, late=None):
        s = self.settings
        if market.get("status") != "active":
            return "market_not_active"
        if market.get("exchange_index") != s.exchange_index:
            return "wrong_exchange_index"
        if close_dt is None:
            return "no_close_time"
        if late:
            return ("late_too_late" if risk.order_expiry(now.timestamp(), close_dt.timestamp(), s) -
                    now.timestamp() < late.min_rest else None)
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
        finally:
            if self._ready:
                self.start_allocator_keeper()   # no I/O: the lease work runs on its own thread

    def _manage(self, now):
        rows = self._q("SELECT * FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL "
                       "ORDER BY created_at, entry_kind DESC")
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
        last_by_ticker = {row["ticker"]: row["client_order_id"] for row in rows}
        for row in rows:
            try:
                self._advance(client, row, now, blocked, summary,
                              reconcile=(row is rows[-1] if self._coin_sizes else
                                         row["client_order_id"] == last_by_ticker[row["ticker"]]))
            except kc.KalshiError as exc:
                _log(logging.WARNING, "error", ticker=row["ticker"], stage="manage", error=exc)
            except Exception as exc:
                LOG.exception("trade error | ticker=%s | unexpected %s while managing", row["ticker"],
                              type(exc).__name__)
                self.halt("unexpected_%s" % type(exc).__name__, "%s: %s" % (row["ticker"], exc))
        return summary

    def _advance(self, client, row, now, blocked, summary, *, reconcile=True):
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
        if reconcile and row["status"] in ("filled", "canceled", "not_found"):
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
        """Check each order's fills, then reconcile the market against its earliest open cash baseline."""
        s, ticker = self.settings, row["ticker"]
        group_filter, group_params = self._reconcile_scope(ticker)
        order_by = " ORDER BY created_at, entry_kind DESC"
        all_rows = self._q("SELECT * FROM trader_orders WHERE mode = 'live'" + group_filter + order_by, group_params)
        rows = [r for r in all_rows if r["reconciled_at"] is None]
        if not rows or any(r["status"] not in ("filled", "canceled", "not_found") for r in rows):
            return
        first = rows[0]
        orders = {r["exchange_order_id"]: r for r in rows if r["exchange_order_id"]}
        fills = {r["client_order_id"]: [] for r in rows}
        recorded = {f["fill_id"]: (f["exchange_order_id"], f["ticker"]) for f in self._q(
            "SELECT fill_id, exchange_order_id, ticker FROM trader_fills WHERE 1=1" + group_filter, group_params)}
        foreign = []
        for fill in self._fills_since_creation(client, first):
            oid = fill.get("order_id")
            if oid in orders and fill.get("ticker") == orders[oid]["ticker"]:
                fills[orders[oid]["client_order_id"]].append(fill)
            elif not oid or recorded.get(fill.get("fill_id")) != (oid, fill.get("ticker")):
                foreign.append(fill)
        if foreign:
            # A sibling may have been reserved by another process during the fill request.
            if self._q("SELECT client_order_id FROM trader_orders WHERE mode = 'live' "
                       "AND reconciled_at IS NULL" + group_filter + order_by, group_params) != [
                           {"client_order_id": r["client_order_id"]} for r in rows]:
                return
            seen = sorted({"%s on %s" % (f.get("order_id") or "no order id", f.get("ticker")) for f in foreign})
            self.halt("unknown_fill", "%s: %d fill(s) since entry belong to unknown orders (%s); do "
                      "not trade this account by hand while the bot runs" % (ticker, len(foreign), "; ".join(seen[:3])))
            return self._finish_group(rows, fills, summary, now, issue="unknown_fill")
        for order in rows:
            filled = num(order["filled"]) or Decimal(0)
            got = sum((kc.dec(f.get("count_fp")) for f in fills[order["client_order_id"]]), Decimal(0))
            if got != filled:
                detail = "order shows %s filled but its fills sum to %s" % (filled, got)
                if not self._mismatch(order, now, "fills_mismatch", detail):
                    return
                return self._finish_group(rows, fills, summary, now, issue="fills_mismatch")
            self._clear_mismatch(order, "fills_mismatch")

        results = {}
        for market_ticker in dict.fromkeys(order["ticker"] for order in rows if num(order["filled"])):
            market = self._api(client.get_market, market_ticker, auth=False)
            result = market.get("result") or ""
            if market.get("status") != "finalized" or result not in ("yes", "no"):
                close = parse_time(next(order["close_time"] for order in rows if order["ticker"] == market_ticker))
                if close is not None and (now - close).total_seconds() > SETTLE_GRACE_S:
                    self.halt("settlement_overdue", "%s is %s with result %r, %d s after the close"
                              % (market_ticker, market.get("status"), result, (now - close).total_seconds()))
                return
            results[market_ticker] = result

        totals = {}
        for order in rows:
            cid = order["client_order_id"]
            filled = num(order["filled"]) or Decimal(0)
            result = results.get(order["ticker"])
            cost, fees = self._fill_totals(fills[cid], order["outcome"])
            payout = filled if result == order["outcome"] else Decimal(0)
            totals[cid] = dict(result=result if filled else None, cost=cost, fees=fees, payout=payout,
                               pnl=payout - cost - fees)
        before, balance, issue = num(first["balance_before"]), None, None
        if before is not None:
            if self._funding:
                with self._db() as db:
                    _, pending = allocator.fence(db)
                if pending:
                    LOG.error("trade reconcile | allocation ledger pending while orders remain | %s", ticker)
                    return
            balance = self._api(client.get_balance, s.exchange_index, force=True)["dollars"]
            expected = before + sum(t["pnl"] for t in totals.values())
            if not risk.balance_matches(expected, balance, s, sum(r["contracts"] for r in rows)):
                detail = "expected $%s after settlement, balance is $%s" % (expected, balance)
                if not self._mismatch(first, now, "balance_mismatch", detail):
                    return
                issue = "balance_mismatch"
        self._finish_group(rows, fills, summary, now, totals=totals, balance=balance, issue=issue)

    def _reconcile_scope(self, ticker):
        # Coin markets share one wallet: settle the entire overlapping cohort against its first baseline.
        return ("", ()) if self._coin_sizes else (" AND ticker = %s", (ticker,))

    def _finish_group(self, rows, fills, summary, now, *, totals=None, balance=None, issue=None):
        totals = totals or {}
        group_filter, group_params = self._reconcile_scope(rows[0]["ticker"])
        with self._db() as db:
            db.order_lock()
            live = db.run("SELECT client_order_id FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL"
                          + group_filter + " ORDER BY created_at, entry_kind DESC", group_params).fetchall()
            if [r[0] for r in live] != [r["client_order_id"] for r in rows]:
                return
            for row in rows:
                cid = row["client_order_id"]
                self._write_finish(db, row, fills[cid], now, **totals.get(cid, {}), issue=issue)
        settled = False
        for row in rows:
            settled |= self._log_finish(row, summary, **totals.get(row["client_order_id"], {}),
                                        balance=balance, issue=issue)
        if settled:
            try:
                self.log_totals()
            except Exception:
                LOG.exception("trade error | result logging failed | ticker=%s", _clean(rows[0]["ticker"]))

    def _write_finish(self, db, row, fills, now, *, result=None, cost=None, fees=None, payout=None, pnl=None,
                      issue=None):
        for fill in fills:
            price = fill["yes_price_dollars"] if row["outcome"] == "yes" else fill["no_price_dollars"]
            db.run("INSERT INTO trader_fills (fill_id, client_order_id, exchange_order_id, ticker, outcome, "
                    "contracts, price, fee, is_taker, filled_at, recorded_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (fill.get("fill_id"), row["client_order_id"], row["exchange_order_id"], row["ticker"],
                     row["outcome"], kc.dec(fill.get("count_fp")), kc.dec(price), kc.dec(fill.get("fee_cost")),
                     bool(fill.get("is_taker")), fill.get("created_time"), iso(now)))
        db.run("UPDATE trader_orders SET result = %s, cost = %s, fees = %s, payout = %s, pnl = %s, "
               "reconciled_at = %s, updated_at = %s, mismatch_since = NULL, mismatch_kind = NULL, error = %s "
               "WHERE client_order_id = %s",
               (result, cost, fees, payout, pnl, iso(now), iso(self._now()), issue or row.get("error"),
                row["client_order_id"]))

    def _log_finish(self, row, summary, *, result=None, cost=None, fees=None, payout=None, pnl=None,
                    balance=None, issue=None):
        summary["reconciled"] += 1
        _log(logging.ERROR if issue else logging.DEBUG, "reconcile", ticker=row["ticker"], status=row["status"],
             outcome=row["outcome"], filled=row["filled"], result=result, cost=cost, fees=fees, payout=payout,
             pnl=pnl, balance=balance, issue=issue, client_order_id=row["client_order_id"])
        if num(row["filled"]) and result in ("yes", "no") and all(
                value is not None for value in (cost, fees, payout, pnl)):
            _log(logging.INFO, "result", ticker=row["ticker"], mode=row["mode"], side=row["direction"],
                 price="%sc" % format((cost / num(row["filled"]) * 100).normalize(), "f"),
                 filled=row["filled"], outcome="WIN" if result == row["outcome"] else "LOSS",
                 pnl="%s$%.2f" % ("+" if pnl >= 0 else "-", abs(pnl)), fees="$%.2f" % fees,
                 kind=row["late_rule"] or row["entry_kind"])
            return True
        return False

    def log_totals(self):
        """Log settled live fills without initializing or modifying the database."""
        conn = None
        try:
            conn = self._connect()
            db = _Db(conn, coins=bool(self._coin_sizes))
            blocks = {}
            for series in self._coin_sizes or (None,):
                scope = " AND ticker LIKE %s" if series else ""
                cur = db.run("""SELECT
                    CASE WHEN entry_kind = 'opening' THEN 0 WHEN entry_kind = 'late70' THEN 2
                         WHEN late_rule = 'leader' THEN 1 WHEN late_rule = 'sniper' THEN 3 ELSE 4 END,
                    SUM(complete), SUM(CASE WHEN complete = 1 AND result = outcome THEN 1 ELSE 0 END),
                    SUM(CASE WHEN complete = 1 THEN pnl ELSE 0 END), SUM(filled),
                    SUM(CASE WHEN complete = 0 AND reconciled_at IS NOT NULL THEN 1 ELSE 0 END)
                    FROM (SELECT entry_kind, late_rule, result, outcome, pnl, filled, reconciled_at,
                                 CASE WHEN reconciled_at IS NOT NULL AND result IN ('yes', 'no')
                                           AND outcome IN ('yes', 'no') AND pnl IS NOT NULL AND fees IS NOT NULL
                                      THEN 1 ELSE 0 END AS complete
                          FROM trader_orders WHERE mode = 'live' AND filled > 0""" + scope + """) orders
                    GROUP BY 1""", (series + "-%",) if series else ())
                try:
                    blocks[series] = {group: (count, wins, num(pnl), num(filled), incomplete)
                                      for group, count, wins, pnl, filled, incomplete in cur.fetchall()}
                finally:
                    cur.close()
            now = self._now()
            started = risk.et_day_start(now).astimezone(PACIFIC)
            today, daily_limit = self._daily_pnl(now), self.settings.daily_loss_limit
            daily = f"Today | net {_money(today)} | "
            if daily_limit is None:
                daily += "limit off"
            elif risk.daily_loss_hit(daily_limit, today):
                daily += f"room $0.00 | limit ${daily_limit:.2f} | blocked until 9 PM Pacific"
            else:
                daily += f"room ${daily_limit + today:.2f} | limit ${daily_limit:.2f}"
            daily += f" | since {started:%b} {started.day} {started.hour % 12 or 12}:{started:%M %p %Z}"
            deploy = None
            limit = self.settings.deploy_loss_limit
            if limit is not None:
                pnl = self._deploy_pnl()
                blocked = self._check_deploy_loss(pnl)
                room = 0 if blocked else max(0, limit + pnl)
                deploy = f"Deploy | net {_money(pnl)} | room ${room:.2f} | limit ${limit:.2f}"
                if blocked:
                    deploy += " | blocked until restart"
            empty = (0, 0, Decimal(0), Decimal(0), 0)
            for series, stats in blocks.items():
                total = tuple(map(sum, zip(empty, *stats.values())))
                prefix = f"{series} | " if series else ""
                self._log_total_row(prefix + "All-time", total)
                for group, label in enumerate(TOTAL_LABELS):
                    if group < 4 or group in stats:
                        self._log_total_row(prefix + label, stats.get(group, empty))
            LOG.info("trade totals | %s", daily)
            if deploy:
                LOG.info("trade totals | %s", deploy)
        except Exception as exc:
            LOG.error("trade totals | unavailable | %s", type(exc).__name__)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    LOG.exception("trade totals | connection close failed")

    @staticmethod
    def _log_total_row(label, stats):
        count, wins, pnl, filled, incomplete = stats
        rate = "%.1f%%" % (100 * wins / count) if count else "N/A"
        suffix = f" | {incomplete} incomplete" if incomplete else ""
        LOG.info("trade totals | %s | %d trades | W/L %d/%d (%s) | P&L %s | %s contracts filled%s",
                 label, count, wins, count - wins, rate, _money(pnl), format(filled.normalize(), "f"), suffix)

    def initialize(self):
        """Create the tables and record this process's start, the same moment the 'Deploy' totals count from."""
        with self._db() as db:
            db.run("INSERT INTO trader_state (name, value, updated_at) VALUES (%s, %s, %s) "
                   "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
                   ("deploy_started_at", iso(self._deploy_started_at), iso(self._now())))

    def record_settings(self, sections):
        """Store a read-only copy of the active settings (name -> {setting: value}) for the dashboard. Never raises."""
        try:
            self._set_state("settings_snapshot", json.dumps(sections, default=str, sort_keys=True))
        except Exception:
            LOG.warning("trade settings | could not store the settings snapshot for the dashboard", exc_info=True)

    def join_allocator(self, *, force=False):
        """Try once, without waiting, to hold the BTC allocator coordination lease; True while it is held.

        During a rolling deploy the previous replica may still hold it, so a miss is not an error: it is logged and
        retried with backoff by the lease keeper thread. The lock is only ever taken with pg_try_advisory_lock on a
        fresh connection; it is never broken or stolen. BTC trading does not depend on it. force skips the retry
        and health-check timers (the keeper paces itself). Never raises."""
        if not self._btc_allocation:
            return False
        now = self._clock()
        if self._allocator_lease is not None:
            if not force and now < self._lease_check_at:
                return True
            self._lease_check_at = now + LEASE_CHECK_S
            alive = self._lease_alive()
            if alive is not False:
                if alive is None:
                    LOG.warning("trade settings | BTC allocator coordination lease check failed | keeping the "
                                "lease | recheck_in=%ds", LEASE_CHECK_S)
                return True
            LOG.warning("trade settings | BTC allocator coordination lease lost | reacquiring")
            self.release_allocator()
        if not force and now < self._lease_retry_at:
            return False
        self._lease_attempts += 1
        conn, held, problem = None, False, ("held by another session (another coordinated BTC worker, e.g. a "
                                             "replica still stopping)")
        try:
            conn = self._lease_connect()
            try:
                with conn, conn.cursor() as cur:
                    cur.execute(allocator.LEASE_SQL, (allocator.BTC_LEASE,))
                    granted = bool(cur.fetchone()[0])
                held = granted    # only once the cursor and transaction have both closed cleanly
            finally:
                self._lease_io_done(conn)
        except Exception as exc:
            held = False
            problem = ("shutting down" if self._keeper_stop.is_set()
                       else "could not check: %s: %s" % (type(exc).__name__, _clean(exc)))
        if held:
            with self._keeper_guard:               # stop_allocator_keeper() releases under the same guard
                if self._keeper_stop.is_set():
                    held, problem = False, "shutting down"
                else:
                    self._allocator_lease, self._lease_check_at = conn, now + LEASE_CHECK_S
        if held:
            waited = 0 if self._lease_waiting_since is None else now - self._lease_waiting_since
            LOG.info("trade settings | BTC allocator coordination lease acquired | attempts=%d | waited=%ds",
                     self._lease_attempts, waited)
            self._lease_attempts, self._lease_retry_at, self._lease_waiting_since = 0, 0.0, None
            return True
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if self._lease_waiting_since is None:
            self._lease_waiting_since = now
        delay = min(LEASE_RETRY_MAX_S, LEASE_RETRY_FIRST_S * 2 ** min(self._lease_attempts - 1, 10))
        self._lease_retry_at, self._lease_delay = now + delay, delay
        level = logging.WARNING if self._lease_attempts in (1, 2) or self._lease_attempts % 15 == 0 else logging.DEBUG
        if self._keeper_stop.is_set():
            level = logging.DEBUG
        LOG.log(level, "trade settings | BTC allocator coordination lease unavailable | attempt=%d | %s | "
                "BTC trading continues | retry_in=%ds",
                self._lease_attempts, problem, delay)
        return False

    def _lease_alive(self):
        """True while the lease session still holds the lock, False once it does not, None if that is unknown.

        Checked from a fresh, timeout-bounded connection so a dead lease socket cannot stall the cycle."""
        lease = self._allocator_lease
        if lease.closed:
            return False
        try:
            pid = lease.get_backend_pid()
            conn = self._lease_connect()
            try:
                with conn, conn.cursor() as cur:
                    cur.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted "
                                "AND pid = %s AND classid = 0 AND objid = %s AND objsubid = 1)",
                                (pid, allocator.BTC_LEASE))
                    alive = bool(cur.fetchone()[0])
            finally:
                self._lease_io_done(conn)
                conn.close()
        except Exception:
            return None
        return alive

    def _lease_connect(self):
        """A fresh connection for lease work, registered so shutdown can cancel its query. Once shutdown has begun
        the connection is closed instead, so no lease query starts after stop_allocator_keeper()."""
        conn = self._connect()
        with self._keeper_guard:
            stopping = self._keeper_stop.is_set()
            if not stopping:
                self._lease_io = conn
        if stopping:
            conn.close()
            raise RuntimeError("allocator lease keeper is stopping")
        return conn

    def _lease_io_done(self, conn):
        with self._keeper_guard:
            if self._lease_io is conn:
                self._lease_io = None

    def lease_holders(self):
        """Database sessions holding the BTC allocator lease, observed without taking it (None if unknown)."""
        try:
            with self._db() as db:
                if db.lite:
                    return None
                return db.run("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                              "AND classid = 0 AND objid = %s AND objsubid = 1",
                              (allocator.BTC_LEASE,)).fetchone()[0]
        except Exception:
            return None

    def allocator_lease_state(self):
        if not self._btc_allocation:
            return "off"
        return "held" if self._allocator_lease is not None else "waiting"

    def start_allocator_keeper(self):
        """Start the one background thread that owns the lease (acquire, retry, check). Idempotent; no I/O.
        Only the production trader runs it, after its tables exist, so it never initializes the database itself."""
        if not self._lease_keeper:
            return False
        with self._keeper_guard:
            if self._keeper is not None and self._keeper.is_alive():
                return True
            self._keeper_stop.clear()
            self._keeper = threading.Thread(target=self._keep_lease, name="btc-allocator-lease", daemon=True)
            self._keeper.start()
            if not self._lease_exit_hook:
                atexit.register(self.stop_allocator_keeper)
                self._lease_exit_hook = True
        return True

    def _keep_lease(self):
        LOG.info("trade settings | BTC allocator lease keeper started")
        while not self._keeper_stop.is_set():
            try:
                self.join_allocator(force=True)
            except Exception:
                LOG.exception("trade error | allocator lease upkeep failed")
            self._keeper_stop.wait(LEASE_CHECK_S if self._allocator_lease is not None else self._lease_delay)
        self.release_allocator()

    def stop_allocator_keeper(self, timeout=None):
        """Stop the keeper and release the lease. Safe to call more than once.

        Any lease query in flight is cancelled on the server, and no new one starts, so the keeper only has to
        finish a connect that has already begun (bounded by the connect timeout). Even if it outlives the join, it
        cannot publish a lease: acquisition checks the stop flag under the guard used here."""
        with self._keeper_guard:
            self._keeper_stop.set()
            active = self._lease_io
        if active is not None:
            try:
                active.cancel()
            except Exception:
                pass
        keeper = self._keeper
        if keeper is not None and keeper is not threading.current_thread():
            keeper.join(LEASE_STOP_JOIN_S if timeout is None else timeout)
            if keeper.is_alive():
                LOG.warning("trade settings | BTC allocator lease keeper still finishing a database connect at "
                            "shutdown | it will not keep the lease")
        self.release_allocator()

    def release_allocator(self):
        """Close the lease connection, which releases the lock. Safe to call more than once."""
        with self._keeper_guard:
            conn, self._allocator_lease = self._allocator_lease, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # ---- status

    def status(self):
        """Settings, halt and kill state, open orders, recent orders and today's live P&L (no secrets)."""
        s, now = self.settings, self._now()
        columns = ("ticker, entry_kind, direction, mode, status, outcome, price_cents, contracts, filled, result, pnl, "
                   "created_at, error")
        today = self._q("SELECT entry_kind, pnl FROM trader_orders WHERE mode = 'live' AND pnl IS NOT NULL "
                        "AND reconciled_at >= %s", (iso(risk.et_day_start(now)),))
        pnl = {kind: sum((num(r["pnl"]) for r in today if r["entry_kind"] == kind), Decimal(0))
               for kind in ENTRY_KINDS}
        return {
            "mode": self._mode(),
            "settings": s.describe(),
            "allocator_lease_holders": self.lease_holders(),
            "kill_switch_env": s.kill_switch,
            "kill_switch_db": self._state("kill_switch") == "1",
            "halt": self._state("halt") or self._unsaved_halt or None,
            "open_orders": self._q("SELECT %s FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL "
                                   "ORDER BY created_at" % columns),
            "recent": self._q("SELECT %s FROM trader_orders ORDER BY created_at DESC LIMIT 10" % columns),
            "pnl_today_live": str(sum(pnl.values(), Decimal(0))),
            "pnl_today_live_by_entry": {kind: str(value) for kind, value in pnl.items()},
            "pnl_today_since": risk.et_day_start(now).astimezone(PACIFIC).strftime("%Y-%m-%d %H:%M %Z"),
            "daily_loss_limit": None if s.daily_loss_limit is None else str(s.daily_loss_limit),
        }


# ---- module-level API used by bot.py --------------------------------------------------------------------

passive_limit = risk.passive_limit
_default = None


def get_trader():
    global _default
    if _default is None:
        value = os.getenv("BTC_ALLOCATOR_COORDINATION", "0").strip()
        if value not in ("0", "1"):
            raise ValueError("BTC_ALLOCATOR_COORDINATION must be 0 or 1")
        _default = Trader(btc_allocation=value == "1", lease_keeper=value == "1")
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
    parser.add_argument("command", choices=["status", "manage", "kill", "unkill", "halt", "resume"])
    parser.add_argument("reason", nargs="?", default="manual", help="reason text for the halt command")
    args = parser.parse_args(argv)
    configure_logging()
    Environment().validate(LOG)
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
        else:
            trader.resume()
            print("halt cleared. Entries are allowed again if the kill switch is off.")
    except Exception as exc:
        print("failed: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
