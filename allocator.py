"""Opt-in same-shard transfers, fenced by the traders' order reservation lock."""
import logging
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from uuid import uuid4

import kalshi_client as kc


LOG = logging.getLogger("coin15.allocator")
BTC_LEASE = 1550001504
SHARD = 2
LEASE_SQL = "SELECT pg_try_advisory_lock(%s)"
DDL = """
CREATE TABLE IF NOT EXISTS allocation_transfers (
    client_transfer_id TEXT PRIMARY KEY,
    exchange_index INTEGER NOT NULL CHECK (exchange_index = 2),
    source_subaccount INTEGER NOT NULL CHECK (source_subaccount IN (0, 1)),
    destination_subaccount INTEGER NOT NULL CHECK (destination_subaccount IN (0, 1)),
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    pre_btc NUMERIC NOT NULL CHECK (pre_btc >= 0),
    pre_coins NUMERIC NOT NULL CHECK (pre_coins >= 0),
    status TEXT NOT NULL CHECK (status IN ('prepared', 'submitted', 'confirmed', 'verified_not_sent')),
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    CHECK (source_subaccount <> destination_subaccount)
)
"""


def fence(db):
    """An append-only generation invalidates any cash read that straddled a transfer reservation."""
    epoch, pending = db.run(
        "SELECT COUNT(*), COUNT(CASE WHEN status IN ('prepared', 'submitted') THEN 1 END) "
        "FROM allocation_transfers"
    ).fetchone()
    return epoch, bool(pending)


def btc_ready(db):
    return not db.run("SELECT pg_try_advisory_xact_lock(%s)", (BTC_LEASE,)).fetchone()[0]


@dataclass(frozen=True)
class Settings:
    enabled: bool
    coin_percent: int
    max_transfer_cents: int
    max_daily_cents: int

    @classmethod
    def from_env(cls, env):
        def whole(text, key, low, high):
            if text.isascii() and text.isdecimal():
                value = int(text)
                if low <= value <= high:
                    return value
            raise ValueError(f"{key} must be an integer from {low} to {high}")

        parts = [p.strip().split(":") for p in env.get("ALLOCATOR_TARGETS", "0:100,1:0").split(",")]
        if len(parts) != 2 or any(len(p) != 2 for p in parts) or {p[0] for p in parts} != {"0", "1"}:
            raise ValueError("ALLOCATOR_TARGETS must contain subaccounts 0 and 1 exactly once")
        targets = {int(k): whole(v, "ALLOCATOR_TARGETS", 0, 100) for k, v in parts}
        if sum(targets.values()) != 100:
            raise ValueError("ALLOCATOR_TARGETS must add to 100")
        toggle = whole(env.get("ALLOCATOR_ENABLED", "0"), "ALLOCATOR_ENABLED", 0, 1)
        maximums = [whole(env.get(key, default), key, 1, 100_000_000) for key, default in (
            ("ALLOCATOR_MAX_TRANSFER_CENTS", "1000"), ("ALLOCATOR_MAX_DAILY_CENTS", "2500"))]
        return cls(bool(toggle), targets[1], *maximums)


class Allocator:
    def __init__(self, trader, settings, client):
        self.trader, self.settings, self.client = trader, settings, client

    def step(self):
        if not self.settings.enabled:
            return
        try:
            self._step()
        except kc.KalshiError as exc:
            LOG.error("allocator | exchange check failed: %s", exc)

    def _balances(self):
        balances = self.client.subaccount_balances()
        try:
            return balances[(0, SHARD)], balances[(1, SHARD)]
        except KeyError:
            raise kc.KalshiError("allocator requires both subaccount balances on Exchange 2") from None

    def _step(self):
        from trader import iso
        from risk import et_day_start

        with self.trader._db() as db:
            db.order_lock()
            pending = db.run(
                "SELECT client_transfer_id, status, source_subaccount, amount_cents, pre_btc, pre_coins "
                "FROM allocation_transfers WHERE status IN ('prepared', 'submitted')"
            ).fetchall()
            if pending:
                self._confirm(db, pending)
                return
            if db.lite:
                raise RuntimeError("allocator requires PostgreSQL participant locks")
            if not btc_ready(db):
                LOG.warning("allocator | skipped | upgraded BTC coordination lease not held")
                return
            # Use the unscoped adapter here so both sets of order rows participate in the same lock.
            from trader import _Db
            shared = _Db(db.conn)
            if shared.run(
                "SELECT EXISTS (SELECT 1 FROM trader_orders WHERE mode = 'live' AND reconciled_at IS NULL "
                "UNION ALL SELECT 1 FROM coin_trader_orders WHERE mode = 'live' AND reconciled_at IS NULL)"
            ).fetchone()[0]:
                return
            start = iso(et_day_start(self.trader._now()))
            spent = db.run(
                "SELECT COALESCE(SUM(amount_cents), 0) FROM allocation_transfers WHERE created_at >= %s",
                (start,)
            ).fetchone()[0]
            room = int(self.settings.max_daily_cents - spent)
            if room <= 0:
                return
            btc, coins = self._balances()
            target_coin_cents = int(((btc + coins) * self.settings.coin_percent).to_integral_value(ROUND_FLOOR))
            delta_cents = Decimal(target_coin_cents) - coins * 100
            source = 0 if delta_cents > 0 else 1
            amount = min(int(abs(delta_cents)), int((btc, coins)[source] * 100),
                         self.settings.max_transfer_cents, room)
            if amount < 1:
                return
            cid = str(uuid4())
            db.run(
                "INSERT INTO allocation_transfers (client_transfer_id, exchange_index, source_subaccount, "
                "destination_subaccount, amount_cents, pre_btc, pre_coins, status, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'prepared', %s)",
                (cid, SHARD, source, 1 - source, amount, btc, coins, iso(self.trader._now()))
            )
        LOG.info("allocator | prepared | id=%s shard=%d from=%d to=%d amount_cents=%d", cid, SHARD,
                 source, 1 - source, amount)
        try:
            self.client.transfer_subaccounts(source, 1 - source, amount, cid, SHARD)
        except kc.KalshiError as exc:
            LOG.error("allocator | transfer %s unresolved; both entry gates stay closed; never resend: %s", cid, exc)
            return
        self.trader._x(
            "UPDATE allocation_transfers SET status = 'submitted' WHERE client_transfer_id = %s AND status = 'prepared'",
            (cid,)
        )
        LOG.info("allocator | submitted | id=%s | awaiting balance verification", cid)

    def _confirm(self, db, pending):
        from trader import iso

        if len(pending) != 1 or pending[0][1] != "submitted":
            LOG.error("allocator | unresolved transfer(s) | ids=%s | manual verification required; never resend",
                      ",".join(row[0] for row in pending))
            return
        cid, _, source, amount, btc_before, coins_before = pending[0]
        change = Decimal(amount) / 100 * (1 if source == 0 else -1)
        expected = btc_before - change, coins_before + change
        if self._balances() != expected or any(
            self.client.get_balance(SHARD, force=True, subaccount=sub)["dollars"] != expected[sub] for sub in (0, 1)
        ):
            LOG.warning("allocator | awaiting both verified balances | id=%s", cid)
            return
        db.run(
            "UPDATE allocation_transfers SET status = 'confirmed', confirmed_at = %s WHERE client_transfer_id = %s",
            (iso(self.trader._now()), cid)
        )
        LOG.info("allocator | confirmed | id=%s btc=$%s coins=$%s", cid, *expected)
