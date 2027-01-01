"""Independent Exchange 2 / Subaccount 1 worker for the other crypto markets."""
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal

import capture
import allocator
import entry_filter
import feeds
import kalshi_client as kc
import late_entry
import live_hook
import risk
import store
from log_config import configure_logging
from trader import Trader


LOG = logging.getLogger("coin15")
COINS = {
    "ETH": ("1.1428", "1.730567", "0.653044"),
    "SOL": ("0.0482", "0.072982", "0.027540"),
    "XRP": ("0.0006", "0.000893", "0.000337"),
}
WORKER_LOCK = 1550001503


def switch(env, name, default=False):
    text = env.get(name, str(int(default))).strip()
    if text not in ("0", "1"):
        raise ValueError(f"{name} must be 0 or 1")
    return text == "1"


@dataclass(frozen=True)
class Coin:
    symbol: str
    enabled: bool
    size: int | risk.BalancePercent
    early: bool
    early_gap: Decimal
    late: late_entry.Settings

    @property
    def series(self):
        return f"KX{self.symbol}15M"

    @property
    def product(self):
        return f"{self.symbol}-USD"


def settings(env):
    limits = {"DAILY_LOSS_LIMIT": env.get("COIN_DAILY_LOSS_LIMIT_USD", "5"),
              "BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD": env.get("COIN_DEPLOY_LOSS_LIMIT_USD", "5"),
              "MAX_SPREAD_CENTS": env.get("COIN_MAX_SPREAD_CENTS", "2")}
    rules = risk.Settings.from_env({**limits, "MIN_ENTRY_CENTS": "40", "MAX_ENTRY_CENTS": "69",
                                    "KALSHI_SUBACCOUNT": "1", "KALSHI_EXCHANGE_INDEX": "2",
                                    "KALSHI_ENV": env.get("COIN_KALSHI_ENV", "prod")})
    rules = replace(rules, live=switch(env, "COIN_LIVE"), kill_switch=switch(env, "COIN_KILL_SWITCH"))
    coins = []
    for symbol, (early_gap, calm_width, sniper_gap) in COINS.items():
        prefix = f"COIN_{symbol}_"
        def on(suffix, default=False):
            return switch(env, prefix + suffix, default)

        key = prefix + "CONTRACTS"
        text = env.get(key, "1").strip()
        size = risk.BalancePercent.parse(text, key)
        if size is None:
            if not text.isascii() or not text.isdecimal() or not 1 <= int(text) <= 2147483647:
                raise ValueError(f"{key} must be a positive integer or a percentage")
            size = int(text)
        early_gap = live_hook._positive(prefix + "EARLY_GAP_USD", env, Decimal(early_gap))
        late = late_entry.Settings.from_env({
            "BTC_LATE_MODE": "on",
            "BTC_LATE_CONTRACTS": str(size),
            "BTC_LATE_LEADER_ENABLED": str(int(on("LATE80", symbol in ("SOL", "XRP")))),
            "BTC_LATE_LEADER70_ENABLED": str(int(on("LATE70"))),
            "BTC_LATE_SNIPER_ENABLED": str(int(on("SNIPER"))),
            "BTC_LATE_LEADER_MAX_RANGE_USD": str(live_hook._positive(
                prefix + "CALM_RANGE_USD", env, Decimal(calm_width))),
            "BTC_LATE_SNIPER_MAX_STRIKE_GAP_USD": str(live_hook._positive(
                prefix + "SNIPER_GAP_USD", env, Decimal(sniper_gap))),
        })
        late = replace(late, leader_require_calm=on("LATE80_CALM"))
        coins.append(Coin(symbol, on("ENABLED", True), size, on("EARLY", symbol == "ETH"), early_gap, late))
    return rules, coins


class Signals:
    def __init__(self, coin, ticker, opened, rules, emit, clock=feeds.CLOCK):
        self.coin, self.ticker, self.opened, self.rules = coin, ticker, opened, rules
        self.emit, self.clock = emit, clock
        self.close = opened + timedelta(minutes=15)
        self.evaluator = late_entry.Evaluator(coin.late)
        self.scan = (
            live_hook.Scan(ticker, opened.timestamp(), clock, coin.early_gap, 62, rules,
                           submit=lambda decision, _: emit("early", decision),
                           lockout_max_cents=70, filter_rules=entry_filter.settings({}))
            if coin.early else None
        )

    def observe(self, began, strike, spot, book):
        captured = book.captured_at if book else self.clock.now()
        in_early = began - self.opened.timestamp() < 62
        row = capture.snapshot_row(self.ticker, "open" if in_early else "late",
                                   self.opened, captured, book, spot, strike)
        if self.scan and not self.scan.done:
            self.scan.observe(row, began)
        age = row.get("spot_age_s")
        if age is None or not 0 <= age <= self.rules.max_spot_age_s:
            row["spot"] = None
        for verdict in self.evaluator.observe(row):
            LOG.info("coin signal | %s | rule=%s reason=%s side=%s ask=%s", self.ticker,
                     verdict.rule, verdict.reason, verdict.direction, verdict.ask)
            if verdict.reason == "trigger":
                self.emit("late", (self.ticker, self.close, verdict, self.coin.late))


def window_open(epoch):
    return (int(epoch) // 900) * 900


def watch(coin, rules, emit, stop, offset, clock=feeds.CLOCK):
    """Read on independent schedules; only the main worker may mutate trader state or place orders."""
    opened_epoch = signals = strike = None
    last_tick = None
    while not stop.is_set():
        epoch = clock.epoch()
        opened = window_open(epoch)
        if opened != opened_epoch:
            opened_epoch, signals, strike, last_tick = opened, None, None, None
        tick = int((epoch - opened - offset) // 5) * 5
        if tick < 0 or tick == last_tick or tick > 875:
            stop.wait(0.15)
            continue
        last_tick = tick
        opened_at = capture.utc(opened)
        try:
            if signals is None:
                market = feeds.resolve_market(opened_at, timeout=1.25, series=coin.series)
                if market is None or not market["ticker"].startswith(coin.series + "-"):
                    LOG.warning("coin feeds | %s | no market for %s", coin.series, opened_at)
                    continue
                if feeds.parse_time(market["close_time"]) != opened_at + timedelta(minutes=15):
                    LOG.error("coin feeds | %s | unexpected market close", market["ticker"])
                    continue
                signals = Signals(coin, market["ticker"], opened_at, rules, emit, clock)
                strike = feeds.to_decimal(market.get("floor_strike"))
            elif not strike:
                market = feeds.kalshi_market(signals.ticker, timeout=1.25)
                strike = feeds.to_decimal(market.get("floor_strike"))
            if tick < 5:
                continue
            spot = feeds.fetch_spot(timeout=1.25, product=coin.product)
            book = feeds.fetch_orderbook(signals.ticker, timeout=1.25, skip_throttled=True)
        except feeds.FeedError as exc:
            LOG.warning("coin feeds | %s | %s", coin.series, exc)
            spot = book = None
        if signals is not None:
            signals.observe(epoch, strike, spot, book)


def dispatch(trader, event, kind, clock=feeds.CLOCK):
    if kind == "early":
        now = clock.now()
        trader.enter_decision(dict(event, decided_at=now, spot_age_s=(now - event["spot_time"]).total_seconds()))
    else:
        trader.enter_late(*event, capture_now=clock.epoch())


def run(trader, coins, lease, stop, allocation=None):
    events = queue.SimpleQueue()
    rules = trader.settings
    clock = feeds.CLOCK
    workers = []
    for index, coin in enumerate(coins):
        if coin.enabled and (coin.early or any(getattr(coin.late, name).enabled
                                              for name in ("leader", "leader70", "sniper"))):
            workers.append(threading.Thread(target=watch, name=coin.series, daemon=True,
                                            args=(coin, rules, lambda k, e: events.put((k, e)),
                                                  stop, index * 0.35)))
    active = False
    next_manage = 0
    next_allocation = 0
    while not stop.is_set():
        clock.sync_if_due()
        if clock.rtt is not None and not active:
            for worker in workers:
                worker.start()
            active = True
        if active and not all(worker.is_alive() for worker in workers):
            raise RuntimeError("coin signal worker exited")
        if time.monotonic() >= next_manage:
            with lease, lease.cursor() as cur:
                cur.execute("SELECT 1")
            trader.manage()
            next_manage = time.monotonic() + 5
        epoch = clock.epoch()
        if allocation is not None and clock.rtt is not None and 120 <= epoch - window_open(epoch) < 540 \
                and time.monotonic() >= next_allocation:
            allocation.step()
            next_allocation = time.monotonic() + 30
        try:
            kind, event = events.get(timeout=0.25)
        except queue.Empty:
            continue
        dispatch(trader, event, kind, clock)


def main():
    configure_logging()
    rules, coins = settings(os.environ)
    allocation_settings = allocator.Settings.from_env(os.environ)
    if allocation_settings.enabled and rules.env != "prod":
        raise ValueError("allocator requires the production account")
    trader = Trader(rules, coin_sizes={coin.series: coin.size for coin in coins}, clock=feeds.CLOCK.epoch)
    stop = threading.Event()
    lease = store.connect(statement_timeout_ms=5000)
    try:
        with lease, lease.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (WORKER_LOCK,))
            if not cur.fetchone()[0]:
                raise RuntimeError("another coin bot holds the worker lock")
        trader.initialize()
        LOG.info("coin settings | safety=%s", rules.describe())
        for coin in coins:
            LOG.info("coin settings | %s | enabled=%s size=%s early=%s early_gap=%s late80=%s calm=%s "
                     "calm_range=%s late70=%s sniper=%s sniper_gap=%s", coin.series, coin.enabled, coin.size,
                     coin.early, coin.early_gap, coin.late.leader.enabled, coin.late.leader_require_calm,
                     coin.late.range_max, coin.late.leader70.enabled, coin.late.sniper.enabled, coin.late.sniper_gap)
        trader.record_settings({
            "Safety": rules.describe(), "Allocator": vars(allocation_settings),
            **{coin.symbol: {"enabled": coin.enabled, "contracts": coin.size, "early": coin.early,
                             "early_gap_usd": coin.early_gap, "late80": coin.late.leader.enabled,
                             "late80_calm": coin.late.leader_require_calm, "calm_range_usd": coin.late.range_max,
                             "late70": coin.late.leader70.enabled, "sniper": coin.late.sniper.enabled,
                             "sniper_gap_usd": coin.late.sniper_gap} for coin in coins}})
        trader.log_totals()
        LOG.info("coin settings | allocator=%s", allocation_settings)
        allocation = None
        if allocation_settings.enabled:
            allocation = allocator.Allocator(trader, allocation_settings,
                                             kc.KalshiClient.from_env(env=rules.env, exchange_index=2))
        run(trader, coins, lease, stop, allocation)
    finally:
        stop.set()
        lease.close()


if __name__ == "__main__":
    main()
