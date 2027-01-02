"""Paper-compatible late signals evaluated on the capture stream."""
import logging
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from risk import BalancePercent


LOG = logging.getLogger("btc15.late")
LEADER70_START, LEADER70_END = 90, 45
LEADER70_MIN, LEADER70_MAX = 70, 80
ANTISPIKE_LOOKBACK_S = 60       # Late 80 anti-spike compares with the leader side's price this long before
ANTISPIKE_TOLERANCE_S = 10      # using the snapshot nearest that moment, at most this far from it
FLAG_AT_S, FLAG_TOLERANCE_S = 60, 3   # the flagged-side gate reads the snapshot nearest +60 s (within 3 s)


def _decimal(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


@dataclass(frozen=True)
class Rule:
    enabled: bool
    low: int
    high: int


@dataclass(frozen=True)
class Settings:
    mode: str
    contracts: int | BalancePercent
    contracts_80: int | BalancePercent
    contracts_70: int | BalancePercent
    contracts_sniper: int | BalancePercent
    price_buffer_cents: int
    min_rest: int
    leader: Rule
    leader_start: int
    leader_end: int
    range_window: int
    range_max: Decimal
    range_spots: int
    range_gap: int
    sniper: Rule
    sniper_target: int
    sniper_tolerance: int
    sniper_gap: Decimal
    leader_require_calm: bool = True
    antispike_cents: int = 0
    antispike_scope: str = "snapshot"
    skip_flagged_side: bool = False

    @property
    def leader70(self):
        return Rule(self.contracts_70 != 0, LEADER70_MIN, LEADER70_MAX)

    def size_for(self, rule):
        return {"leader": self.contracts_80, "leader70": self.contracts_70, "sniper": self.contracts_sniper}[rule]

    def describe(self):
        return {
            "BTC_LATE_MODE": self.mode,
            "BTC_LATE_CONTRACTS": _describe_size(self.contracts),
            "BTC_LATE_CONTRACTS_80": _describe_size(self.contracts_80),
            "BTC_LATE_CONTRACTS_70": _describe_size(self.contracts_70),
            "BTC_LATE_CONTRACTS_SNIPER": _describe_size(self.contracts_sniper),
            "BTC_LATE_PRICE_BUFFER_CENTS": self.price_buffer_cents,
            "BTC_LATE_LEADER70_ENABLED": "on" if self.leader70.enabled else "off",
            "BTC_LATE_MIN_REST_S": self.min_rest,
            "BTC_LATE_LEADER_ENABLED": "on" if self.leader.enabled else "off",
            "BTC_LATE_LEADER_START_S_TO_CLOSE": self.leader_start,
            "BTC_LATE_LEADER_END_S_TO_CLOSE": self.leader_end,
            "BTC_LATE_LEADER_MIN_PRICE_CENTS": self.leader.low,
            "BTC_LATE_LEADER_MAX_PRICE_CENTS": self.leader.high,
            "BTC_LATE_LEADER_RANGE_WINDOW_S": self.range_window,
            "BTC_LATE_LEADER_MAX_RANGE_USD": self.range_max,
            "BTC_LATE_LEADER_RANGE_MIN_SPOTS": self.range_spots,
            "BTC_LATE_LEADER_RANGE_MAX_START_GAP_S": self.range_gap,
            "BTC_LATE_ANTISPIKE_CENTS": self.antispike_cents or "off",
            "BTC_LATE_ANTISPIKE_SCOPE": self.antispike_scope,
            "BTC_LATE_SKIP_FLAGGED_SIDE": "on" if self.skip_flagged_side else "off",
            "BTC_LATE_SNIPER_ENABLED": "on" if self.sniper.enabled else "off",
            "BTC_LATE_SNIPER_TARGET_S_TO_CLOSE": self.sniper_target,
            "BTC_LATE_SNIPER_TOLERANCE_S": self.sniper_tolerance,
            "BTC_LATE_SNIPER_MAX_STRIKE_GAP_USD": self.sniper_gap,
            "BTC_LATE_SNIPER_MIN_PRICE_CENTS": self.sniper.low,
            "BTC_LATE_SNIPER_MAX_PRICE_CENTS": self.sniper.high,
        }

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ

        def raw(name, default):
            return (env.get("BTC_LATE_" + name) or "").strip().lower() or str(default)

        def number(name, default, low, high, kind=int):
            try:
                n = kind(raw(name, default))
                if low <= n <= high:
                    return n
            except (ValueError, InvalidOperation):
                pass
            raise ValueError(f"BTC_LATE_{name} must be between {low} and {high}")

        def switch(name, default):
            value = raw(name, default)
            if value not in ("1", "on", "true", "yes", "0", "off", "false", "no"):
                raise ValueError(f"BTC_LATE_{name} must be on or off")
            return value in ("1", "on", "true", "yes")

        def enabled(name, default):
            value = raw(name + "_ENABLED", default)
            if value not in ("1", "on", "true", "yes", "0", "off", "false", "no"):
                raise ValueError(f"BTC_LATE_{name}_ENABLED must be on or off")
            return value in ("1", "on", "true", "yes")

        def rule(name, low, high):
            low = number(name + "_MIN_PRICE_CENTS", low, 1, 99)
            high = number(name + "_MAX_PRICE_CENTS", high, low, 99)
            return Rule(enabled(name, "1"), low, high)

        scope = raw("ANTISPIKE_SCOPE", "snapshot")
        if scope not in ("snapshot", "market"):
            raise ValueError("BTC_LATE_ANTISPIKE_SCOPE must be snapshot or market")
        mode = raw("MODE", "off")
        if mode not in ("off", "shadow", "on"):
            raise ValueError("BTC_LATE_MODE must be off, shadow, or on")
        start = number("LEADER_START_S_TO_CLOSE", 300, 1, 900)
        window = number("LEADER_RANGE_WINDOW_S", 180, 1, 900)
        target = number("SNIPER_TARGET_S_TO_CLOSE", 60, 1, 899)
        def order_size(name, default, low):
            text = raw(name, "")
            if not text:
                return default
            return BalancePercent.parse(text, "BTC_LATE_" + name) or number(name, default, low, 2147483647)

        size = order_size("CONTRACTS", 10, 1)
        size_70_default = size if enabled("LEADER70", "0") else 0
        return cls(mode, size, order_size("CONTRACTS_80", size, 1),
                   order_size("CONTRACTS_70", size_70_default, 0), order_size("CONTRACTS_SNIPER", size, 1),
                   number("PRICE_BUFFER_CENTS", 0, 0, 10), number("MIN_REST_S", 5, 1, 600),
                   rule("LEADER", 80, 90), start, number("LEADER_END_S_TO_CLOSE", 120, 0, start - 1),
                   window, number("LEADER_MAX_RANGE_USD", 53, Decimal("0.0001"), 1000000, Decimal),
                   number("LEADER_RANGE_MIN_SPOTS", 20, 2, 10000),
                   number("LEADER_RANGE_MAX_START_GAP_S", 10, 0, window),
                   rule("SNIPER", 50, 95), target,
                   number("SNIPER_TOLERANCE_S", 6, 0, min(target, 900 - target)),
                   number("SNIPER_MAX_STRIKE_GAP_USD", 20, Decimal("0.0001"), 1000000, Decimal),
                   antispike_cents=number("ANTISPIKE_CENTS", 0, 0, 50), antispike_scope=scope,
                   skip_flagged_side=switch("SKIP_FLAGGED_SIDE", "0"))


def _describe_size(size):
    return str(size) if isinstance(size, BalancePercent) else size


@dataclass(frozen=True)
class Verdict:
    rule: str
    reason: str
    row: dict | None = None
    direction: str | None = None
    ask: Decimal | None = None
    strike: Decimal | None = None
    width: Decimal | None = None


class Evaluator:
    def __init__(self, settings, duration=900, flag_check=None):
        """flag_check(direction, row) -> (fired, missing): the Early skip filter's parts for that side at that
        snapshot, used by BTC_LATE_SKIP_FLAGGED_SIDE. Without it the gate counts as missing data (no block)."""
        self.settings = settings
        self.duration = duration
        self.flag_check = flag_check
        self.flag_decided = not settings.skip_flagged_side
        self.flagged = None                # the side Late 80 may not buy in this market, once the gate fired
        self.flag_fired = ()
        self.flag_logged = False
        self.strike = None
        self.rows = []
        self.done = set()
        self.spike_logged = set()

    def observe(self, row):
        if self.settings.mode == "off":
            return []
        at, spot, strike = (_decimal(row.get(k)) for k in ("seconds_from_open", "spot", "strike"))
        if self.strike is None and row.get("strike_known") and strike is not None and strike > 0:
            self.strike = strike
        if at is None or not 0 <= at <= self.duration:
            return []
        if spot is not None and spot > 0:
            self.rows.append((at, spot, row))
        gate = [] if self.flag_decided else self._flag_gate(at)
        return gate + self.advance(at)

    def _flag_gate(self, now):
        """Decide once, at the first snapshot at or after +60 s, from the valid snapshot nearest +60 s (within 3 s,
        ties to the earlier one) as gate_study.py does: the Early skip filter for the side BTC is on there."""
        if now < FLAG_AT_S:
            return []
        self.flag_decided = True
        near = [(abs(at - FLAG_AT_S), at, spot, row) for at, spot, row in self.rows
                if abs(at - FLAG_AT_S) <= FLAG_TOLERANCE_S]
        if not near or self.strike is None or min(near, key=lambda p: p[:2])[2] == self.strike:
            LOG.info("late flag gate | at=+%ss | reason=late_flag_missing | no side at +60s | Late 80 not blocked",
                     now)
            return [Verdict("leader_flag", "late_flag_missing", strike=self.strike)]
        _, at, spot, row = min(near, key=lambda p: p[:2])
        direction = "UP" if spot > self.strike else "DOWN"
        try:
            fired, missing = self.flag_check(direction, row) if self.flag_check else ((), ("all",))
        except Exception:
            LOG.exception("late flag gate failed | Late 80 not blocked")
            fired, missing = (), ("error",)
        self.flag_fired = tuple(fired)
        if fired:
            self.flagged = direction
        reason = "late_flagged_side" if fired else "late_flag_missing" if missing else "late_flag_clear"
        LOG.info("late flag gate | at=+%ss | side=%s | fired=%s | missing=%s | reason=%s | %s", at, direction,
                 ",".join(fired) or "none", ",".join(missing) or "none", reason,
                 "Late 80 blocks %s for this market" % direction if fired else "Late 80 not blocked")
        return [Verdict("leader_flag", reason, row, direction, strike=self.strike)]

    def _quote(self, spot, row):
        direction = "UP" if spot > self.strike else "DOWN"
        price = _decimal(row.get("yes_ask" if direction == "UP" else "yes_bid"))
        if price is None or not 0 < price < 1:
            return direction, None
        return direction, price if direction == "UP" else round(1 - price, 6)

    def _leader(self, now):
        s = self.settings
        return self._leader_in_window(now, "leader", s.leader, s.leader_start, s.leader_end,
                                      calm=s.leader_require_calm, antispike=s.antispike_cents)

    def _leader70(self, now):
        return self._leader_in_window(now, "leader70", self.settings.leader70, LEADER70_START, LEADER70_END, calm=False)

    def _rise(self, at, direction, ask):
        """How far the side being bought rose over the last ANTISPIKE_LOOKBACK_S: its price now minus its price in the
        snapshot nearest that far back (within ANTISPIKE_TOLERANCE_S). None when no usable snapshot exists."""
        target = at - ANTISPIKE_LOOKBACK_S
        earlier = [(abs(t - target), t, row) for t, _, row in self.rows if abs(t - target) <= ANTISPIKE_TOLERANCE_S]
        if not earlier:
            return None
        _, _, row = min(earlier, key=lambda p: (p[0], p[1]))
        price = _decimal(row.get("yes_ask" if direction == "UP" else "yes_bid"))
        if price is None or not 0 < price < 1:
            return None
        return ask - (price if direction == "UP" else 1 - price)

    def _antispike_blocks(self, name, at, direction, ask, limit):
        """True when this snapshot must not trigger because the leader's price spiked. Missing history allows it."""
        rise = self._rise(at, direction, ask)
        if (name, at) not in self.spike_logged:
            self.spike_logged.add((name, at))
            if rise is None:
                LOG.info("late antispike | rule=%s | at=%ss | side=%s | ask=%s | reason=late_antispike_missing | "
                         "no snapshot %d+/-%ds earlier | allowed", name, at, direction, ask,
                         ANTISPIKE_LOOKBACK_S, ANTISPIKE_TOLERANCE_S)
            elif rise * 100 >= limit:
                market = self.settings.antispike_scope == "market"
                LOG.info("late antispike | rule=%s | at=%ss | side=%s | ask=%s | reason=%s | "
                         "rise_cents=%s | limit_cents=%d | %s", name, at, direction, ask,
                         "late_antispike_market" if market else "late_antispike", _cents(rise), limit,
                         "market skipped" if market else "skipped")
        return rise is not None and rise * 100 >= limit

    def _leader_in_window(self, now, name, rule, start_s, end_s, *, calm, antispike=0):
        s = self.settings
        start = self.duration - start_s
        end = self.duration - end_s
        window = [(at, spot, row) for at, spot, row in self.rows if start <= at <= end]
        missing_range = spiked = flagged = False
        if self.strike is not None:
            for at, spot, row in window:
                if spot == self.strike:
                    continue
                direction, ask = self._quote(spot, row)
                if not _in_band(ask, rule):
                    continue
                if antispike and self._antispike_blocks(name, at, direction, ask, antispike):
                    if s.antispike_scope == "market":
                        # the first spike ends this rule for the market; advance() never evaluates it again
                        return Verdict(name, "late_antispike_market", row, direction, ask, self.strike)
                    spiked = True
                    continue
                if name == "leader" and direction == self.flagged:
                    flagged = True
                    if not self.flag_logged:
                        self.flag_logged = True
                        LOG.info("late flagged side | rule=leader | at=%ss | side=%s | ask=%s | "
                                 "reason=late_flagged_side | fired=%s | skipped", at, direction, ask,
                                 ",".join(self.flag_fired))
                    continue
                if not calm:
                    return Verdict(name, "trigger", row, direction, ask, self.strike)
                oldest = at - s.range_window
                points = [(t, value) for t, value, _ in self.rows if oldest <= t <= at]
                if len(points) < s.range_spots or points[0][0] > oldest + s.range_gap:
                    missing_range = True
                    continue
                width = max(v for _, v in points) - min(v for _, v in points)
                if width < s.range_max:
                    return Verdict(name, "trigger", row, direction, ask, self.strike, width)
        if now > end or now >= self.duration:
            reason = ("missing_strike" if self.strike is None else "missing_snapshots" if not window else
                      "late_antispike" if spiked else "late_flagged_side" if flagged else
                      "missing_range" if missing_range else "no_trigger")
            return Verdict(name, reason, strike=self.strike)
        return None

    def _sniper(self, now):
        s = self.settings
        target = self.duration - s.sniper_target
        points = [(at, spot, row) for at, spot, row in self.rows if abs(at - target) <= s.sniper_tolerance]
        best = min(points, key=lambda p: (abs(p[0] - target), p[0])) if points else None
        if now < target or (now < target + s.sniper_tolerance and
                            (best is None or now - target < abs(best[0] - target) or self.strike is None)):
            return None
        if self.strike is None:
            return Verdict("sniper", "missing_strike")
        if best is None:
            return Verdict("sniper", "missing_snapshot", strike=self.strike)
        _, spot, row = best
        if spot == self.strike:
            return Verdict("sniper", "no_leader", row, strike=self.strike)
        direction, ask = self._quote(spot, row)
        reason = ("gap_too_wide" if abs(spot - self.strike) >= s.sniper_gap else
                  "missing_quote" if ask is None else "trigger" if _in_band(ask, s.sniper) else "out_of_range")
        return Verdict("sniper", reason, row, direction, ask, self.strike)

    def advance(self, now):
        verdicts = []
        if self.settings.mode == "off":
            return verdicts
        for rule, evaluate in (("leader", self._leader), ("sniper", self._sniper), ("leader70", self._leader70)):
            if rule not in self.done and getattr(self.settings, rule).enabled:
                verdict = evaluate(now)
                if verdict is not None:
                    self.done.add(rule)
                    verdicts.append(verdict)
        return verdicts


def _cents(value):
    return format((value * 100).normalize(), "f")


def _in_band(ask, rule):
    tolerance = Decimal("0.000000001")
    return ask is not None and rule.low - 100 * tolerance <= ask * 100 <= rule.high + 100 * tolerance


def record(ticker, close, settings, verdicts):
    if settings.mode == "off":
        return
    import live_hook
    import store

    for v in verdicts:
        row = v.row or {}
        LOG.info("late verdict | %s | mode=%s rule=%s reason=%s side=%s ask=%s", ticker,
                 settings.mode, v.rule, v.reason, v.direction, v.ask)
        conn = None
        try:
            conn = store.connect(connect_timeout=3, statement_timeout_ms=5000)
            inserted = store.save_late_verdict(conn, ticker, settings.mode, v, row)
            if not inserted or v.reason != "trigger" or settings.mode != "on":
                continue
            result = live_hook.enter_late(ticker, close, v, settings)
            store.save_late_execution(conn, ticker, settings.mode, v.rule, result.status, result.reason)
        except Exception:
            LOG.exception("late verdict processing failed | %s | rule=%s", ticker, v.rule)
        finally:
            if conn is not None:
                conn.close()
