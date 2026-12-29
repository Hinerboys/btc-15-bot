"""Opt-in ownership ledger and exit rules for manual KXBTC15M positions."""

import logging
import os
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import kalshi_client as kc
import feeds

LOG = logging.getLogger("btc15.manual_exit")
EXIT_PREFIX = "b15m:"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS manual_orders (
        scope TEXT NOT NULL, order_id TEXT NOT NULL, ticker TEXT NOT NULL, client_id TEXT NOT NULL,
        book_side TEXT NOT NULL, approved_at TEXT NOT NULL, PRIMARY KEY (scope, order_id)
    )""",
    """CREATE TABLE IF NOT EXISTS manual_fills (
        scope TEXT NOT NULL, fill_id TEXT NOT NULL, order_id TEXT NOT NULL, ticker TEXT NOT NULL,
        book_side TEXT NOT NULL, quantity TEXT NOT NULL, yes_price TEXT NOT NULL, fee TEXT NOT NULL,
        filled_at TEXT NOT NULL, PRIMARY KEY (scope, fill_id)
    )""",
    """CREATE TABLE IF NOT EXISTS manual_positions (
        scope TEXT NOT NULL, ticker TEXT NOT NULL, status TEXT NOT NULL, side TEXT NOT NULL,
        generation TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (scope, ticker)
    )""",
    """CREATE TABLE IF NOT EXISTS manual_exit_orders (
        scope TEXT NOT NULL, client_id TEXT NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL,
        quantity TEXT NOT NULL, bid TEXT NOT NULL, status TEXT NOT NULL, order_id TEXT,
        created_at TEXT NOT NULL, PRIMARY KEY (scope, client_id), UNIQUE (scope, order_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS manual_one_pending_exit ON manual_exit_orders (scope, ticker)
        WHERE status = 'pending'""",
)


class EvidenceError(ValueError):
    """The exchange did not provide sufficient consistent evidence to act."""


class PendingExit(EvidenceError):
    """The order matches an exit intent that still needs a verified read-back."""


class Deferred(Exception):
    """Local priority gate stopped this request before it was sent."""


class RequestBudget:
    def __init__(self, paused, monotonic=time.monotonic, sleep=time.sleep):
        self.paused, self.monotonic, self.sleep = paused, monotonic, sleep
        self.next_request = 0.0

    def __call__(self):
        if self.paused():
            raise Deferred()
        wait = self.next_request - self.monotonic()
        if wait > 0:
            self.sleep(wait)
        if self.paused():
            raise Deferred()
        self.next_request = self.monotonic() + 0.5


def number(raw, label):
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        raise EvidenceError("invalid " + label) from None
    if not value.is_finite():
        raise EvidenceError("invalid " + label)
    return value


def quantity(raw):
    value = number(raw, "contract count")
    if value != value.quantize(Decimal("0.01")):
        raise EvidenceError("unsupported contract granularity")
    return value


@dataclass(frozen=True)
class Settings:
    arm: Decimal
    gap: Decimal
    window_s: int
    floor: Decimal

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        flag = env.get("MANUAL_AUTO_SELL_ENABLED", "0").strip().lower()
        if flag in ("", "0", "false"):
            return None
        if flag not in ("1", "true"):
            raise ValueError("MANUAL_AUTO_SELL_ENABLED must be 0 or 1")
        arm = number(env.get("MANUAL_AUTO_SELL_ARM_CENTS", "95"), "manual arm cents") / 100
        gap = number(env.get("MANUAL_AUTO_SELL_GAP_USD", "100"), "manual gap")
        window = number(env.get("MANUAL_AUTO_SELL_WINDOW_S", "300"), "manual window")
        floor = number(env.get("MANUAL_AUTO_SELL_FLOOR_CENTS", "85"), "manual floor cents") / 100
        if not (0 < floor <= arm < 1 and gap >= 0 and 1 <= window <= 900 and window == int(window)):
            raise ValueError("manual thresholds require 0 < floor <= arm < 100 cents, gap >= 0, and 1-900 seconds")
        return cls(arm, gap, int(window), floor)

    def decide(self, state, seconds_left, bid, gap):
        if not 0 < seconds_left <= self.window_s or state == "settle":
            return state, False
        if state != "armed" and bid < self.arm:
            return state, False
        if gap > self.gap and bid >= self.arm:
            return "armed", False
        return ("settle", False) if bid < self.floor else ("armed", True)


class Ledger:
    def __init__(self, trader):
        self.trader = trader
        settings = trader.settings
        if settings.subaccount is None:
            raise ValueError("manual auto-sell requires explicit KALSHI_SUBACCOUNT (0 for primary)")
        self.scope = "%s:%s:%s" % (settings.env, settings.subaccount, settings.exchange_index)

    def _order_identity(self, order):
        ticker, oid, cid = (order.get(k) for k in ("ticker", "order_id", "client_order_id"))
        side = order.get("book_side")
        settings = self.trader.settings
        if (not isinstance(ticker, str) or not ticker.startswith(kc.SERIES + "-") or
                not isinstance(oid, str) or not oid or not isinstance(cid, str) or side not in ("bid", "ask") or
                order.get("outcome_side") != ("yes" if side == "bid" else "no") or
                order.get("exchange_index") != settings.exchange_index or
                order.get("subaccount_number") != settings.subaccount):
            raise EvidenceError("order identity, account, shard, or market not verified")
        return oid, ticker, cid, side

    def _owner(self, db, order):
        oid, ticker, cid, side = self._order_identity(order)
        bot = db.run("SELECT 1 FROM trader_orders WHERE mode = 'live' "
                     "AND (exchange_order_id = %s OR client_order_id = %s)", (oid, cid)).fetchone()
        if bot or cid.startswith("b15:"):
            return "bot"
        attempt = db.run("SELECT ticker, side, order_id, status FROM manual_exit_orders "
                         "WHERE scope = %s AND client_id = %s", (self.scope, cid)).fetchone()
        if attempt:
            expected = "ask" if attempt[1] == "yes" else "bid"
            if attempt[0] == ticker and expected == side and attempt[3] != "rejected":
                if attempt[2] == oid:
                    return "exit"
                if attempt[2] is None and attempt[3] == "pending":
                    raise PendingExit("awaiting read-back of " + cid)
            raise EvidenceError("manual exit has not been verified")
        approval = db.run("SELECT ticker, client_id, book_side FROM manual_orders WHERE scope = %s AND order_id = %s",
                          (self.scope, oid)).fetchone()
        if approval and tuple(approval) == (ticker, cid, side):
            return "manual"
        raise EvidenceError("order is not approved: %s" % oid)

    def approve(self, order, oid, at):
        identity = self._order_identity(order)
        if oid != identity[0] or identity[2].startswith(("b15:", EXIT_PREFIX)):
            raise EvidenceError("order is not eligible for manual approval")
        with self.trader._db() as db:
            if db.run("SELECT 1 FROM trader_orders WHERE mode = 'live' "
                      "AND (exchange_order_id = %s OR client_order_id = %s)", (oid, identity[2])).fetchone():
                raise EvidenceError("order belongs to the bot")
            db.run("INSERT INTO manual_orders (scope, order_id, ticker, client_id, book_side, approved_at) "
                   "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING", (self.scope, *identity, at))
            if self._owner(db, order) != "manual":
                raise EvidenceError("approval conflicts with ownership ledger")
        LOG.info("manual exit | approved | ticker=%s | order_id=%s", identity[1], oid)

    def _record_fill(self, db, fill, order):
        oid, ticker, _, side = self._order_identity(order)
        settings = self.trader.settings
        fid, at = fill.get("fill_id"), fill.get("created_time")
        if (not isinstance(fid, str) or not fid or not isinstance(at, str) or not at or
                fill.get("order_id") != oid or fill.get("ticker") != ticker or fill.get("book_side") != side or
                fill.get("outcome_side") != ("yes" if side == "bid" else "no") or
                fill.get("exchange_index") != settings.exchange_index or
                fill.get("subaccount_number") != settings.subaccount):
            raise EvidenceError("fill does not match verified order " + oid)
        count = quantity(fill.get("count_fp"))
        price = number(fill.get("yes_price_dollars"), "YES fill price")
        no_price = number(fill.get("no_price_dollars"), "NO fill price")
        fee = number(fill.get("fee_cost"), "fill fee")
        if count <= 0 or not 0 < price < 1 or price + no_price != 1 or fee < 0:
            raise EvidenceError("invalid fill amounts")
        try:
            moment = feeds.parse_time(at)
        except ValueError:
            raise EvidenceError("invalid fill timestamp") from None
        record = (oid, ticker, side, str(count.normalize()), str(price.normalize()), str(fee.normalize()), at)
        db.run("INSERT INTO manual_fills "
               "(scope, fill_id, order_id, ticker, book_side, quantity, yes_price, fee, filled_at) "
               "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
               (self.scope, fid, *record))
        existing = db.run("SELECT order_id, ticker, book_side, quantity, yes_price, fee, filled_at "
                          "FROM manual_fills WHERE scope = %s AND fill_id = %s", (self.scope, fid)).fetchone()
        if tuple(existing) != record:
            raise EvidenceError("conflicting fill ID " + fid)
        return (count if side == "bid" else -count), moment

    def classify_fill(self, fill, order):
        with self.trader._db() as db:
            owner = self._owner(db, order)
            if owner == "bot":
                raise EvidenceError("fill belongs to another bot order")
            self._record_fill(db, fill, order)
            return owner

    def entry_allowed(self, db, ticker):
        db.run("INSERT INTO manual_positions (scope, ticker, status, side) VALUES (%s, %s, 'entry', '') "
               "ON CONFLICT DO NOTHING", (self.scope, ticker))
        return db.run("UPDATE manual_positions SET status = 'entry' "
                      "WHERE scope = %s AND ticker = %s AND status = 'entry'",
                      (self.scope, ticker)).rowcount == 1

    def position(self, ticker, orders, fills, net):
        if net == 0:
            return None
        by_id = {}
        with self.trader._db() as db:
            if db.run("SELECT 1 FROM trader_orders WHERE mode = 'live' AND ticker = %s", (ticker,)).fetchone():
                raise EvidenceError("bot and manual exposure may be mixed")
            for order in orders:
                oid, actual_ticker, _, _ = self._order_identity(order)
                if actual_ticker != ticker or oid in by_id:
                    raise EvidenceError("unexpected or duplicate position order")
                if order.get("status") not in ("canceled", "executed"):
                    raise EvidenceError("position order %s is still active" % oid)
                filled = quantity(order.get("fill_count_fp"))
                if filled < 0:
                    raise EvidenceError("negative order fill count")
                if filled:
                    if self._owner(db, order) == "bot":
                        raise EvidenceError("bot and manual exposure are mixed")
                    by_id[oid] = order, filled
            seen, counts, timeline = set(), {}, {}
            for fill in fills:
                oid, fid = fill.get("order_id"), fill.get("fill_id")
                if oid not in by_id or not isinstance(fid, str) or fid in seen:
                    raise EvidenceError("position fills do not match the order history")
                seen.add(fid)
                signed, moment = self._record_fill(db, fill, by_id[oid][0])
                timeline.setdefault(moment, []).append((fid, signed))
                counts[oid] = counts.get(oid, Decimal(0)) + abs(signed)
            total, generation = Decimal(0), ""
            for moment in sorted(timeline):
                group = timeline[moment]
                if min(signed for _, signed in group) < 0 < max(signed for _, signed in group):
                    raise EvidenceError("simultaneous opposite fills obscure position lifecycle")
                after = total + sum(signed for _, signed in group)
                if total == 0 or (after != 0 and (total > 0) != (after > 0)):
                    generation = min(fid for fid, _ in group)
                total = after
            if total != net or any(counts.get(oid) != order[1] for oid, order in by_id.items()):
                raise EvidenceError("position count does not match verified fills")
        return ("yes" if net > 0 else "no"), generation

    def observe(self, ticker, side, generation, seconds_left, bid, gap):
        with self.trader._db() as db:
            params = (self.scope, ticker)
            db.run("INSERT INTO manual_positions (scope, ticker, status, side, generation) "
                   "VALUES (%s, %s, 'watch', %s, %s) ON CONFLICT DO NOTHING", (*params, side, generation))
            cur = db.run("UPDATE manual_positions SET side = %s, generation = %s, "
                         "status = CASE WHEN side = %s AND generation = %s THEN status "
                         "ELSE 'watch' END WHERE scope = %s AND ticker = %s AND status <> 'entry' RETURNING status",
                         (side, generation, side, generation, *params))
            row = cur.fetchone()
            if not row:
                return False
            state, sell = self.trader.manual_settings.decide(row[0], seconds_left, bid, gap)
            if state != row[0]:
                db.run("UPDATE manual_positions SET status = %s WHERE scope = %s AND ticker = %s", (state, *params))
                LOG.info("manual exit | %s | ticker=%s | side=%s | bid=%s | gap=%s", state, ticker, side, bid, gap)
            return sell

    def claim(self, ticker, side, generation, bid, count, at):
        cid = EXIT_PREFIX + uuid.uuid4().hex
        with self.trader._db() as db:
            if not db.run("UPDATE manual_positions SET status = 'armed' WHERE scope = %s AND ticker = %s "
                          "AND side = %s AND generation = %s AND status = 'armed'",
                          (self.scope, ticker, side, generation)).rowcount:
                return None
            if db.run("SELECT 1 FROM trader_orders WHERE mode = 'live' AND ticker = %s", (ticker,)).fetchone():
                return None
            if not db.run("INSERT INTO manual_exit_orders (scope, client_id, ticker, side, quantity, bid, "
                          "status, created_at) VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s) "
                          "ON CONFLICT DO NOTHING", (self.scope, cid, ticker, side, str(count), str(bid), at)).rowcount:
                return None
        return cid

    def pending(self):
        return self.trader._q("SELECT * FROM manual_exit_orders WHERE scope = %s AND status = 'pending'",
                              (self.scope,))

    def update_attempt(self, cid, state, oid=None):
        self.trader._x("UPDATE manual_exit_orders SET status = %s, order_id = COALESCE(%s, order_id) "
                       "WHERE scope = %s AND client_id = %s AND status = 'pending'",
                       (state, oid, self.scope, cid))

    def resolve(self, attempt, order, fills):
        oid, ticker, cid, book_side = self._order_identity(order)
        side = attempt["side"]
        bid = number(attempt["bid"], "attempt bid")
        limit = bid if side == "yes" else 1 - bid
        if (ticker != attempt["ticker"] or cid != attempt["client_id"] or
                oid != (attempt["order_id"] or oid) or book_side != ("ask" if side == "yes" else "bid") or
                number(order.get("yes_price_dollars"), "order price") != limit or
                order.get("status") not in ("executed", "canceled")):
            raise EvidenceError("exit order identity or terminal state is not verified")
        filled = quantity(order.get("fill_count_fp"))
        if not 0 <= filled <= quantity(attempt["quantity"]):
            raise EvidenceError("exit fill count exceeds requested quantity")
        with self.trader._db() as db:
            seen, actual = set(), Decimal(0)
            for fill in fills:
                fid = fill.get("fill_id")
                if not isinstance(fid, str) or fid in seen:
                    raise EvidenceError("duplicate or invalid exit fill")
                seen.add(fid)
                yes_price = number(fill.get("yes_price_dollars"), "exit fill price")
                if (yes_price if side == "yes" else 1 - yes_price) < bid:
                    raise EvidenceError("exit fill below order limit")
                signed, _ = self._record_fill(db, fill, order)
                actual += abs(signed)
            if actual != filled:
                raise EvidenceError("exit fills have not caught up with the order")
            db.run("UPDATE manual_exit_orders SET status = 'done', order_id = %s "
                   "WHERE scope = %s AND client_id = %s AND status = 'pending'", (oid, self.scope, cid))
        LOG.info("manual exit | reconciled | ticker=%s | order_id=%s | filled=%s", ticker, oid, filled)


class Worker:
    def __init__(self, trader, client, paused, *, clock=feeds.CLOCK, monotonic=time.monotonic,
                 spot=feeds.fetch_spot, book=None):
        self.trader, self.ledger, self.client = trader, trader.manual, client
        self.settings = trader.manual_settings
        self.clock, self.monotonic, self.paused, self.spot = clock, monotonic, paused, spot
        self.book = book or self._book
        self.tickers = set()
        self.next_discovery = self.cooldown = 0.0

    def _book(self, ticker):
        started = self.clock.now()
        book = self.client.get_orderbook(ticker)
        finished = self.clock.now()
        elapsed = finished - started
        if elapsed.total_seconds() < 0:
            raise EvidenceError("clock changed during quote read")
        return feeds.parse_orderbook({"orderbook_fp": book}, ticker, started + elapsed / 2,
                                     elapsed.total_seconds() * 1000)

    def run(self):
        while True:
            started = self.monotonic()
            self.step()
            time.sleep(max(0.0, started + 5 - self.monotonic()))

    def step(self):
        try:
            self.tick()
        except Deferred:
            return
        except kc.KalshiAPIError as exc:
            if exc.status == 429:
                self.cooldown = self.monotonic() + max(30, exc.retry_after_s or 0)
            LOG.warning("manual exit | API deferred | %s", exc)
        except (kc.KalshiError, feeds.FeedError, EvidenceError) as exc:
            LOG.warning("manual exit | deferred | %s", exc)
        except Exception:
            LOG.exception("manual exit | tick failed")
            self.cooldown = self.monotonic() + 30

    def tick(self):
        if self.monotonic() < self.cooldown or self.paused():
            return
        for attempt in self.ledger.pending():
            if self.paused():
                return
            try:
                oid = attempt["order_id"]
                order = (self.client.get_order(oid) if oid else
                         self.client.find_order(attempt["ticker"], attempt["client_id"]))
                if order:
                    oid = order.get("order_id")
                    if not isinstance(oid, str) or not oid:
                        raise EvidenceError("exit read-back has no order ID")
                    self.ledger.resolve(attempt, order, self.client.list_fills(order_id=oid))
            except kc.KalshiAPIError as exc:
                if exc.status != 404:
                    raise
            except EvidenceError as exc:
                LOG.warning("manual exit | recovery deferred | ticker=%s | %s", attempt["ticker"], exc)
        if not self.trader.settings.live or self.trader.blocked() or self.paused():
            return
        if self.monotonic() >= self.next_discovery:
            positions = self.client.list_positions()
            self.tickers = {p["ticker"] for p in positions if p["ticker"].startswith(kc.SERIES + "-")}
            self.next_discovery = self.monotonic() + 30
        pending = {row["ticker"] for row in self.ledger.pending()}
        for ticker in sorted(self.tickers - pending):
            if self.paused():
                return
            try:
                self.evaluate(ticker)
            except (EvidenceError, feeds.FeedError) as exc:
                LOG.warning("manual exit | skipped | ticker=%s | %s", ticker, exc)

    def evaluate(self, ticker):
        market = self.client.get_market(ticker)
        if (market.get("ticker") != ticker or market.get("status") not in ("active", "open") or
                market.get("exchange_index") != self.trader.settings.exchange_index):
            self.tickers.discard(ticker)
            return
        try:
            close = feeds.parse_time(market.get("close_time"))
        except ValueError:
            raise EvidenceError("invalid market close time") from None
        strike = number(market.get("floor_strike"), "strike")
        if (market.get("strike_type") not in ("greater", "greater_or_equal") or strike <= 0 or
                not 0 < (close - self.clock.now()).total_seconds() <= self.settings.window_s):
            return
        if self.paused():
            return
        orders = self.client.list_orders(ticker=ticker)
        fills = self.client.list_fills(ticker=ticker)
        positions = self.client.list_positions(ticker=ticker)
        if not positions:
            return
        if len(positions) != 1 or positions[0].get("ticker") != ticker:
            raise EvidenceError("unexpected position lookup")
        net = quantity(positions[0].get("position_fp"))
        position = self.ledger.position(ticker, orders, fills, net)
        if position is None or self.paused():
            return
        side, generation = position
        spot, book = self.spot(timeout=3), self.book(ticker)
        now = self.clock.now()
        age_limit = self.trader.settings
        if (spot is None or book is None or book.ticker != ticker or
                feeds.check_spot(spot, now, max_age=min(age_limit.max_spot_age_s, 15)) or
                not 0 <= (now - book.captured_at).total_seconds() <= age_limit.max_quote_age_s):
            raise EvidenceError("spot or quote is stale or missing")
        levels = book.yes_bids if side == "yes" else book.no_bids
        if not levels:
            raise EvidenceError("held side has no bid")
        bid = number(levels[0][0], "held side bid")
        if not 0 < bid < 1 or bid != bid.quantize(Decimal("0.0001")):
            raise EvidenceError("held side bid is not a valid limit")
        gap = (spot.price - strike) * (1 if side == "yes" else -1)
        if not self.ledger.observe(ticker, side, generation, (close - now).total_seconds(), bid, gap):
            return
        if self.paused() or self.trader.blocked():
            return
        cid = self.ledger.claim(ticker, side, generation, bid, abs(net), feeds.iso_z(now))
        if cid is None:
            return
        def verify_before_send():
            blocked = self.paused() or self.trader.blocked()
            last = self.clock.now()
            if (blocked or not 0 < (close - last).total_seconds() <= self.settings.window_s or
                    feeds.check_spot(spot, last, max_age=min(age_limit.max_spot_age_s, 15)) or
                    not 0 <= (last - book.captured_at).total_seconds() <= age_limit.max_quote_age_s):
                raise Deferred()

        try:
            resp = self.client.sell_reduce_only(ticker, side, bid, abs(net), cid, before_send=verify_before_send)
        except Deferred:
            self.ledger.update_attempt(cid, "rejected")
            raise
        except kc.KalshiAPIError as exc:
            if exc.status in (400, 401, 403, 429):
                self.ledger.update_attempt(cid, "rejected")
            raise
        oid = resp.get("order_id")
        ts = resp.get("ts_ms")
        if (resp.get("client_order_id") != cid or not isinstance(oid, str) or not oid or
                type(ts) is not int or ts <= 0 or
                not 0 <= quantity(resp.get("fill_count")) <= abs(net) or quantity(resp.get("remaining_count")) != 0):
            raise EvidenceError("IOC response is ambiguous; attempt remains pending")
        self.ledger.update_attempt(cid, "pending", oid)
        LOG.info("manual exit | accepted | ticker=%s | side=%s | bid=%s | count=%s | order_id=%s",
                 ticker, side, bid, abs(net), oid)
