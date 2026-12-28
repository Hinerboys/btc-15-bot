import logging
import math
import os
import signal
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from datetime import timedelta

import psycopg2
import requests

import feeds
from collector import db, source

LOG = logging.getLogger("collector")
PRE, POST = 5, 120
SLOT_GRACE = 1.75
LOOP_WAIT = 0.15
DB_BUFFER = 1000


@dataclass(frozen=True)
class Settings:
    series: tuple
    offsets: tuple
    open_every: float
    late_every: float
    kalshi_gap: float

    @classmethod
    def from_env(cls, env):
        names = tuple(s.strip() for s in env.get("COLLECTOR_SERIES", ",".join(source.DEFAULT_SERIES)).split(","))
        unknown = set(names) - source.PRODUCTS.keys()
        if unknown:
            raise ValueError(f"COLLECTOR_SERIES has unknown series: {', '.join(repr(s) for s in sorted(unknown))}")
        if len(set(names)) != len(names):
            raise ValueError("COLLECTOR_SERIES must not repeat a series")

        def period(name, default, minimum, maximum):
            value = float(env.get(name, default))
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            return value

        kalshi_gap = period("COLLECTOR_KALSHI_GAP_S", 1.5, 1.5, 60)
        phase = kalshi_gap + 0.5
        open_every = period("COLLECTOR_OPEN_EVERY_S", max(6, phase * len(names)), 6, 120)
        late_every = period("COLLECTOR_LATE_EVERY_S", max(30, phase * len(names)), 15, 300)
        raw_offsets = env.get("COLLECTOR_OFFSETS_S")
        offsets = (tuple(float(s) for s in raw_offsets.split(",")) if raw_offsets is not None
                   else tuple(phase * i for i in range(len(names))))
        period_min = min(open_every, late_every)
        ordered = sorted(offsets)
        if len(offsets) != len(names) or not all(0 <= x < period_min for x in offsets):
            raise ValueError("COLLECTOR_OFFSETS_S must give one nonnegative phase below both cadences per series")
        if any(b - a < kalshi_gap - 1e-9 for a, b in zip(ordered, ordered[1:] + [ordered[0] + period_min])):
            raise ValueError("collector cadence and offsets must space slots by at least COLLECTOR_KALSHI_GAP_S")
        return cls(names, offsets, open_every, late_every, kalshi_gap)


def can_capture(market, now):
    return now < market.closed and not market.graded and market.status not in {"closed", "determined"}


def slot(market, now, offset, settings):
    if not can_capture(market, now):
        return None
    elapsed = (now - market.opened).total_seconds()
    if elapsed < POST:
        kind, start, every = "open", offset - PRE, settings.open_every
    else:
        kind, start, every = "late", POST + offset, settings.late_every
    if elapsed < start:
        return None
    index = math.floor((elapsed - start) / every)
    scheduled = start + index * every
    if elapsed - scheduled >= SLOT_GRACE:
        return None
    return kind, index, market.opened + timedelta(seconds=scheduled)


def late_slot_imminent(window, now, offset, cadence, lead):
    market = window.market
    if not can_capture(market, now):
        return False
    first = market.opened + timedelta(seconds=POST + offset)
    index = max(0, math.ceil((now - first).total_seconds() / cadence))
    if window.last_slot == ("late", index):
        index += 1
    due = first + timedelta(seconds=index * cadence)
    return due < market.closed and (due - now).total_seconds() < lead


@dataclass
class Window:
    market: source.Market
    last_slot: tuple | None = None
    rows: int = 0
    open_rows: int = 0
    book_errors: int = 0
    strike_due: float = 0
    strike_tries: int = 0


class Collector:
    def __init__(self, settings, kalshi, coinbase, clock, connect=db.connect, monotonic=time.monotonic):
        self.settings, self.kalshi, self.coinbase, self.clock = settings, kalshi, coinbase, clock
        self.connect, self.monotonic = connect, monotonic
        self.offsets = dict(zip(settings.series, settings.offsets))
        self.discovery = dict.fromkeys(settings.series, 0.0)
        self.windows, self.spots, self.spot_unavailable = {}, {}, {}
        self.conn = None
        self.market_rows, self.snapshots, self.checks = [], deque(maxlen=DB_BUFFER), []
        self.flush_due = self.settlement_due = self.heartbeat_due = 0.0
        self.pending_settlement = None
        self.dropped = self.feed_errors = 0

    def step(self):
        self.clock.sync_if_due()
        now, mono = self.clock.now(), self.monotonic()
        self.finish_windows(now)
        self.flush(mono)
        now, mono = self.clock.now(), self.monotonic()
        if mono >= self.heartbeat_due:
            counts = {series: 0 for series in self.settings.series}
            for w in self.windows.values():
                counts[w.market.series] += w.rows
            LOG.info("heartbeat | active %d | rows %s | pending snapshots %d | dropped %d | feed errors %d | "
                     "kalshi 429s %d | coinbase 429s %d | kalshi pause %.0fs | db %s",
                     len(self.windows), ",".join(f"{s}:{n}" for s, n in counts.items()),
                     len(self.snapshots), self.dropped, self.feed_errors,
                     self.kalshi.throttles, self.coinbase.throttles, max(0, self.kalshi.cooldown_until - mono),
                     "connected" if self.conn is not None else "retrying")
            self.heartbeat_due = mono + 300
        if not self.kalshi.ready() or len(self.market_rows) >= 500:
            return
        eligible = []
        for w in self.windows.values():
            candidate = slot(w.market, now, self.offsets[w.market.series], self.settings)
            if candidate is not None and candidate[:2] != w.last_slot:
                eligible.append((candidate, w))
        if eligible:
            candidate, w = min(eligible, key=lambda item: item[0][2])
            w.last_slot = candidate[:2]
            self.capture(w, candidate)
            return
        # Discovery repeats at intervals that can align with the same late slot every cycle.
        lead = max(self.settings.kalshi_gap, source.READ_TIMEOUT) + LOOP_WAIT
        if any(late_slot_imminent(w, now, self.offsets[w.market.series], self.settings.late_every, lead)
               for w in self.windows.values()):
            return
        key = min(self.discovery, key=self.discovery.get)
        if mono >= self.discovery[key]:
            self.discover(key, now, mono)
            return
        strike = next((w for w in self.windows.values() if not w.market.graded and w.market.strike is None
                       and w.strike_tries < 3
                       and 8 <= (now - w.market.opened).total_seconds() < POST and mono >= w.strike_due), None)
        if strike:
            strike.strike_due, strike.strike_tries = mono + 20, strike.strike_tries + 1
            self.refresh(strike.market.series, strike.market.ticker)
            return
        if self.pending_settlement is not None:
            series, ticker = self.pending_settlement
            self.pending_settlement = None
            self.refresh(series, ticker)
            self.checks.append((self.clock.now(), series, ticker))
            self.settlement_due = mono + 5

    def discover(self, series, now, mono):
        self.discovery[series] = mono + 30
        try:
            markets = source.discover(self.kalshi, series, now)
        except feeds.FeedError:
            self.feed_errors += 1
            return
        for m in markets:
            self.observe(m)
        if any(m.opened > now and not m.graded for m in markets):
            self.discovery[series] = mono + 90

    def observe(self, market):
        self.market_rows.append(market)
        key = market.series, market.ticker
        if key in self.windows:
            win = self.windows[key]
            win.market = replace(market, strike=win.market.strike) if market.strike is None else market
        elif not market.graded and market.closed > market.seen and market.status not in {"closed", "determined"}:
            self.windows[key] = Window(market)

    def refresh(self, series, ticker):
        try:
            self.observe(source.market_detail(self.kalshi, series, ticker, self.clock))
        except feeds.FeedError:
            self.feed_errors += 1

    def capture(self, win, candidate):
        m = win.market
        kind, _, due = candidate
        errors = []
        product = source.PRODUCTS[m.series]
        spot, spot_source = self.capture_spot(product, errors)
        if (self.clock.now() - due).total_seconds() >= SLOT_GRACE:
            return
        try:
            book = source.book_at(self.kalshi, m.ticker, self.clock, self.monotonic)
        except feeds.FeedError as exc:
            win.book_errors += 1
            book = None
            errors.append(f"book:{exc.code}")
        captured = book.captured_at if book else self.clock.now()
        if captured >= m.closed or (kind == "open" and (captured - m.opened).total_seconds() >= POST):
            return
        if spot is not None and spot[1] > captured:
            spot = None
            errors.append("spot:future")
        elif spot is not None and (captured - spot[1]).total_seconds() > 15:
            errors.append("spot:stale")
        if len(self.snapshots) == DB_BUFFER:
            self.dropped += 1
        self.snapshots.append(db.snapshot(m, kind, captured, book, spot, ",".join(errors) or None, spot_source))
        win.rows += 1
        win.open_rows += kind == "open"

    def capture_spot(self, product, errors):
        if product is None or self.monotonic() < self.spot_unavailable.get(product, 0):
            errors.append("spot:product_unavailable")
            return None, f"coinbase_exchange:{product}:unavailable" if product else "unavailable:no_coinbase_product"
        spot_source = f"coinbase_exchange:{product}"
        spot = self.spots.get(product)
        if self.coinbase.ready():
            try:
                fresh = source.spot_at(self.coinbase, product)
                self.spots[product] = fresh
                spot = fresh
            except feeds.FeedError as exc:
                if exc.code == "not_found":
                    self.spots.pop(product, None)
                    self.spot_unavailable[product] = self.monotonic() + 300
                    errors.append("spot:product_unavailable")
                    return None, f"{spot_source}:unavailable"
                errors.append(f"spot:{exc.code}")
        if spot is None:
            errors.append("spot:missing")
        return spot, spot_source

    def finish_windows(self, now):
        for key, w in list(self.windows.items()):
            if now >= w.market.closed:
                duration = min(POST, (w.market.closed - w.market.opened).total_seconds())
                open_slots = max(0, math.ceil((duration + PRE - self.offsets[key[0]]) / self.settings.open_every))
                LOG.info("capture | %s %s | rows %d | book errors %d | open slots missed %d",
                         *key, w.rows, w.book_errors, max(0, open_slots - w.open_rows))
                del self.windows[key]

    def flush(self, mono, force=False):
        if not force and mono < self.flush_due:
            return
        self.flush_due = mono + 3
        try:
            if self.conn is None:
                self.conn = self.connect()
                db.bootstrap(self.conn)
            if self.market_rows or self.snapshots or self.checks:
                db.save(self.conn, self.market_rows, self.snapshots, self.checks)
                self.market_rows.clear()
                self.snapshots.clear()
                self.checks.clear()
            if not force and self.pending_settlement is None and mono >= self.settlement_due:
                now = self.clock.now()
                self.pending_settlement = db.next_settlement(self.conn, self.settings.series,
                                                             now - timedelta(seconds=30),
                                                             now - timedelta(minutes=2))
                if self.pending_settlement is None:
                    self.settlement_due = mono + 30
        except psycopg2.Error as exc:
            LOG.warning("database retry | %s | pending snapshots %d", type(exc).__name__, len(self.snapshots))
            if self.conn is not None:
                self.conn.close()
                self.conn = None
            self.flush_due = self.monotonic() + 15
            # Do not let failed settlement bookkeeping accumulate during a DB outage.
            self.pending_settlement = None


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = Settings.from_env(os.environ)
    except ValueError as exc:
        raise SystemExit(f"invalid collector configuration: {exc}") from exc
    if not os.getenv("DATABASE_URL"):
        raise SystemExit("DATABASE_URL is required")
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    with requests.Session() as session:
        session.trust_env = False
        session.headers["User-Agent"] = "btc-15-market-collector"
        kalshi = source.ReadBudget(source.KALSHI, settings.kalshi_gap, session)
        coinbase = source.ReadBudget(source.COINBASE, 1, session)
        clock = feeds.Clock(fetch_epoch=lambda timeout: source.coinbase_epoch(coinbase))
        worker = Collector(settings, kalshi, coinbase, clock)
        LOG.info("collector started | %s | kalshi gap %.1fs", ",".join(settings.series), settings.kalshi_gap)
        try:
            while not stop.is_set():
                worker.step()
                stop.wait(LOOP_WAIT)
        finally:
            worker.flush(time.monotonic(), force=True)
            if worker.conn is not None:
                worker.conn.close()


if __name__ == "__main__":
    main()
