"""Prospective, snapshot-based paper comparison. Never submits orders."""
import argparse
import json
import logging
import math
import os
import statistics
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from research.evaluate import fee, wilson

EXPERIMENT = "delayed_gap_v4"
GAP_STRATEGIES = {"gap_15": 15, "gap_25": 25, "gap_35": 35,
                  "gap_50": 50, "gap_62_50": 62.5, "gap_65": 65}
# Prior-hour volatility arms: (bucket, inclusive |gap| dollars, maximum entry price).
VOL_STRATEGIES = {"normal_vol_gap50_cap70": ("normal", 50, .70),
                  "choppy_vol_gap75_cap70": ("choppy", 75, .70)}
# Minute-3 arms decide on the market state at exactly open+180s: the Coinbase one-minute candle
# ending then (spot) and the Kalshi one-minute candle ending then (bid/ask). Both are fetched only
# after the open blackout ends, so the worker sends no request inside it.
MINUTE3_STRATEGIES = {"calm_vol_gap35_min3_cap70": ("calm", 35, .70)}
# Scan-with-lockout arms, (inclusive |gap| dollars, maximum entry): every 5s from +5s to +120s check
# the price of the side BTC is on; any check above the cap locks the market out for good; otherwise
# buy at the first 30/60/90/120s mark with |gap| >= G and 40c <= price <= cap.
SCAN_STRATEGIES = {"scan_lockout_gap35_cap65": (35, .65), "scan_lockout_gap50_cap65": (50, .65),
                   "scan_lockout_gap50_cap70": (50, .70), "scan_lockout_gap35_cap70": (35, .70)}
# The same settings as one check at 60s, without lockout.
SINGLE60_STRATEGIES = {"single60_gap35_cap65": (35, .65), "single60_gap50_cap65": (50, .65),
                       "single60_gap50_cap70": (50, .70), "single60_gap35_cap70": (35, .70)}
# Early lockout, buy at 60s only: lock out if any check up to 60s is above the cap; otherwise buy
# at 60s if |gap| >= G and 40c <= price <= cap. Checks every 5s (5..60) or every 15s (15/30/45/60).
EARLY5_STRATEGIES = {"early5_lockout_gap35_cap65": (35, .65), "early5_lockout_gap35_cap75": (35, .75),
                     "early5_lockout_gap50_cap65": (50, .65),
                     "early5_lockout_gap50_cap70": (50, .70), "early5_lockout_gap35_cap70": (35, .70)}
EARLY15_STRATEGIES = {"early15_lockout_gap35_cap65": (35, .65), "early15_lockout_gap50_cap65": (50, .65),
                      "early15_lockout_gap50_cap70": (50, .70), "early15_lockout_gap35_cap70": (35, .70)}
# The same early5 arms with a skip filter: no buy when the previous 3 results all match the entry
# side, spot is in the top (YES) / bottom (NO) 20% of its trailing 3-hour range, or the 1-hour move
# exceeds $150 in the entry direction.
SKIPF_STRATEGIES = {"early5_lockout_gap35_cap65_skipf": "early5_lockout_gap35_cap65",
                    "early5_lockout_gap35_cap75_skipf": "early5_lockout_gap35_cap75"}
SKIPF_RANGE_SECONDS, SKIPF_RANGE_EDGE, SKIPF_MOVE_DOLLARS = 3 * 3600, .20, 150
# Skip-filter arms on the 70c early5 lockout (closest to live): name -> (base arm, streak length,
# 1-hour trend dollars, skipped entry-price band [low, high) or None). Range rule: 3h / 20% as above.
SKIPF2_STRATEGIES = {
    "early5_lockout_gap35_cap70_skip_streak4": ("early5_lockout_gap35_cap70", 4, 360, None),
    "early5_lockout_gap35_cap70_skip_streak3": ("early5_lockout_gap35_cap70", 3, 360, None),
    "early5_lockout_gap35_cap70_streak3_no55_60": ("early5_lockout_gap35_cap70", 3, 360, (.55, .60)),
    "early5_lockout_gap35_cap70_streak3_gap50": ("early5_lockout_gap50_cap70", 3, 360, None),
}
# Approved side-by-side Early shadow: replicas of live_hook.Scan frozen at the Railway settings read on
# 2026-12-31 (BTC_LOCKOUT_START_S=5, _END_S=60, _INTERVAL_S=5, _MAX_PRICE_CENTS=70; buy at +60s, $35,
# 40-70c; skip filter on, missing data = trade, 3h range 20%, streak 4, 1h trend $360). The lockout cap is
# separate from the entry cap. name -> (gap, entry cap, lockout cap, lockout checks, (streak, trend $) or None).
LIVE_EARLY_CHECKS = tuple(range(5, 61, 5))
SHADOW_EARLY_STRATEGIES = {
    "early_frozen_20261231_cap70": (35, .70, .70, LIVE_EARLY_CHECKS, (4, 360)),
    "early_frozen_20261231_cap69": (35, .69, .70, LIVE_EARLY_CHECKS, (4, 360)),
    # Approved 2027-01-01: bigger gap, cheaper entry, skip only strong 1-hour trends. |gap| >= $60 at +60s,
    # 40c <= price < 65c (whole-cent ticks in this range, so at most 64c), same 70c lockout every 5s from +5s.
    # Skip when the 1-hour move (spot at +60s minus the Coinbase 1-minute close one hour earlier) exceeds $360
    # in the entry direction; a missing move trades, as live's missing-data setting does.
    "early_gap60_under65_trend360": (60, .64, .70, LIVE_EARLY_CHECKS, (4, 360, ("move_1h_with_entry",))),
    # Approved 2027-01-01 (minute study): the frozen 69c baseline, skipped when the entry side's price rose
    # >= 5c since the +30s lockout check (SHADOW_SCAN_OPTIONS, as live BTC_ENTRY_SKIP_RISE_CENTS).
    "early_frozen_20261231_cap69_skiprise5": (35, .69, .70, LIVE_EARLY_CHECKS, (4, 360)),
    # Approved 2027-01-01: the frozen 69c baseline with the lockout raised to 75c (entry cap stays 69c).
    "early_frozen_20261231_cap69_lock75": (35, .69, .75, LIVE_EARLY_CHECKS, (4, 360)),
    # Approved 2027-01-01: the frozen 69c baseline, but buy at the first of the marks +45, +60 ... +120 s (every 15 s)
    # that qualifies; lockout checks every 5 s from +5 s continue up to the buy mark (SHADOW_SCAN_OPTIONS).
    "early_frozen_20261231_cap69_marks45to120": (35, .69, .70, tuple(range(5, 121, 5)), (4, 360)),
}
# name -> live_scan_arm keyword options. rise mirrors BTC_ENTRY_SKIP_RISE_CENTS=5 (latest observed check at or
# before mark - 30 s; none = allowed); mark lists the buy marks (first qualifying mark buys).
SHADOW_SCAN_OPTIONS = {
    "early_frozen_20261231_cap69_skiprise5": {"rise": (30, .05)},
    "early_frozen_20261231_cap69_marks45to120": {"mark": (45, 60, 75, 90, 105, 120)},
}


def shadow_scan(name, snapshots):
    threshold, cap, lock_cap, lock_checks, _ = SHADOW_EARLY_STRATEGIES[name]
    return live_scan_arm(snapshots, threshold, cap, lock_cap, lock_checks, **SHADOW_SCAN_OPTIONS.get(name, {}))


def decision_shift(arm):
    """Seconds between the arm's buy mark and +60 s, so the skip filter is judged at the actual decision."""
    return int((arm.get("trigger") or {}).get("second", 60)) - 60


def skip_only(skip):
    """Skip rules that may block an arm: None means every rule (streak, 3h range, 1h move)."""
    return skip[2] if skip and len(skip) > 2 else None


def restrict_skip(arm, only):
    """Keep only the allowed skip rules; others are recorded as ignored. Re-opens the entry if nothing fires."""
    detail = arm.get("skip_filter")
    if only is None or not detail:
        return arm
    detail["ignored"] = [rule for rule in detail["fired"] if rule not in only]
    detail["fired"] = [rule for rule in detail["fired"] if rule in only]
    detail["unavailable"] = [rule for rule in detail["unavailable"] if rule in only]
    if not detail["fired"] and arm.get("skip_reason") == "skip_filter":
        arm.update(simulated_entry=arm["trigger"]["price"], skip_reason=None)
    return arm
SHADOW_MARK, SHADOW_ALLOWANCE = 60, 2
# When the previous 3 results all match, buy the opposite side at 60s at its ask, 5c-95c.
FADE_STRATEGY, FADE_FLOOR, FADE_CAP = "fade_streak3", .05, .95
STRATEGIES = (tuple(GAP_STRATEGIES) + tuple(VOL_STRATEGIES) + tuple(MINUTE3_STRATEGIES)
              + tuple(SCAN_STRATEGIES) + tuple(SINGLE60_STRATEGIES)
              + tuple(EARLY5_STRATEGIES) + tuple(EARLY15_STRATEGIES)
              + tuple(SKIPF_STRATEGIES) + (FADE_STRATEGY,) + tuple(SKIPF2_STRATEGIES)
              + tuple(SHADOW_EARLY_STRATEGIES))
HISTORY_SQL = """
SELECT ticker, open_time, result FROM public.markets
WHERE ticker LIKE 'KXBTC15M-%%' AND open_time < %s AND open_time >= %s - interval '61 minutes'
ORDER BY open_time DESC LIMIT 4
"""
SCAN_CHECKS = tuple(range(5, 121, 5))
SCAN_MARKS = (30, 60, 90, 120)
EARLY5_CHECKS = tuple(range(5, 61, 5))
EARLY15_CHECKS = (15, 30, 45, 60)
EARLY_MARKS = (60,)
SCAN_MAX_AGE = 5      # a check uses the latest usable snapshot at most this many seconds old
SCAN_FLOOR = .40
SNAPSHOTS_SQL = """
SELECT seconds_from_open, yes_bid, yes_ask, yes_bid_size, yes_ask_size, spot, strike, strike_known
FROM public.snapshots
WHERE ticker=%s AND kind='open' AND seconds_from_open >= 0 AND seconds_from_open < 122
ORDER BY seconds_from_open
"""  # up to 122 s so the +120 s buy mark of the window arm has its 2 s snapshot allowance; checks <= 120 unchanged
MINUTE3_AT = 180
KALSHI_READ = "https://external-api-read.kalshi.com/trade-api/v2"
REQUEST_SPACING = 2.0  # seconds between this worker's public requests, like the collector

# Typical 15-minute move as a fraction of price: stdev(1-minute log returns over the 60 minutes
# before open) * sqrt(15). Cut-offs are the research buckets ($119 and $186 at BTC $80,000)
# converted to fractions so they scale with price.
VOL_CALM_BELOW = 119 / 80000      # 0.0014875
VOL_CHOPPY_ABOVE = 186 / 80000    # 0.002325
VOL_MIN_RETURNS = 50
COINBASE_CANDLES = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
BLACKOUT_BEFORE, BLACKOUT_AFTER = 30, 210  # same quiet window around opens as the collector
VOLATILITY_DEADLINE = 3600  # after this many seconds past open, record volatility as missing

DDL = """
CREATE SCHEMA IF NOT EXISTS research;
CREATE TABLE IF NOT EXISTS research.paper_experiments (
  id text PRIMARY KEY, started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS research.paper_observations (
  experiment text NOT NULL REFERENCES research.paper_experiments(id),
  ticker text NOT NULL, open_time timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  payload jsonb NOT NULL, PRIMARY KEY (experiment, ticker)
);
"""

MARKETS_SQL = """
SELECT m.ticker, m.open_time, m.close_time,
       p.captured_at, p.spot, p.spot_time,
       q.captured_at, p.strike, q.yes_bid, q.yes_ask, q.yes_bid_size, q.yes_ask_size,
       k.strike
FROM public.markets m
LEFT JOIN LATERAL (
  SELECT captured_at, spot, spot_time, strike FROM public.snapshots
  WHERE ticker=m.ticker AND kind='open'
    AND captured_at >= m.open_time + interval '55 seconds'
    AND captured_at <= m.open_time + interval '60 seconds'
    AND spot IS NOT NULL AND spot_time IS NOT NULL
    AND spot_time <= captured_at
    AND spot_time <= m.open_time + interval '60 seconds'
    AND spot_time >= m.open_time + interval '55 seconds'
  ORDER BY captured_at DESC LIMIT 1
) p ON true
LEFT JOIN LATERAL (
  SELECT captured_at, yes_bid, yes_ask, yes_bid_size, yes_ask_size
  FROM public.snapshots
  WHERE ticker=m.ticker AND kind='open'
    AND captured_at >= m.open_time + interval '70 seconds'
    AND captured_at <= m.open_time + interval '75 seconds'
  ORDER BY captured_at LIMIT 1
) q ON true
LEFT JOIN LATERAL (
  SELECT strike FROM public.snapshots
  WHERE ticker=m.ticker AND strike IS NOT NULL AND strike > 0
  ORDER BY captured_at LIMIT 1
) k ON true
WHERE m.ticker LIKE 'KXBTC15M-%%'
  AND m.open_time >= (SELECT started_at FROM research.paper_experiments WHERE id=%s)
  AND m.open_time + interval '180 seconds' <= clock_timestamp()
  AND NOT EXISTS (SELECT 1 FROM research.paper_observations o
                  WHERE o.experiment=%s AND o.ticker=m.ticker)
ORDER BY m.open_time, m.ticker
LIMIT 200
"""


def number(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def volatility(candles, opened_ts):
    """Prior-hour volatility from Coinbase 1-minute (start_ts, close) candles.

    Only candles that finished by the open are used: the newest starts one minute before it."""
    closes = {}
    for start, close, *_ in candles:
        start, close = int(start), number(close)
        if opened_ts - 3660 <= start <= opened_ts - 60 and close and close > 0:
            closes[start] = close
    returns = [math.log(closes[t] / closes[t - 60])
               for t in range(opened_ts - 3600, opened_ts - 59, 60)
               if t in closes and t - 60 in closes]
    result = {"source": "coinbase_1m_prior_60m", "returns": len(returns), "fraction": None,
              "dollars_15m": None, "price": closes[max(closes)] if closes else None,
              "bucket": None, "calm_below": VOL_CALM_BELOW, "choppy_above": VOL_CHOPPY_ABOVE}
    if len(returns) < VOL_MIN_RETURNS:
        return result
    fraction = statistics.stdev(returns) * math.sqrt(15)
    result.update(fraction=fraction, dollars_15m=fraction * result["price"],
                  bucket="calm" if fraction < VOL_CALM_BELOW else
                  "choppy" if fraction > VOL_CHOPPY_ABOVE else "normal")
    return result


_last_request = [0.0]


def paced_json(url, timeout=10):
    """Public, unauthenticated GET, at most one request per REQUEST_SPACING seconds."""
    wait = _last_request[0] + REQUEST_SPACING - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.monotonic()
    request = Request(url, headers={"User-Agent": "btc15-paper-research"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def coinbase_candles(opened_ts):
    """Coinbase 1-minute (start_ts, close, low, high) candles from 3 hours before the 60s decision to
    the one ending at +180s, in one request (under Coinbase's 300-candle limit).

    volatility() uses only candles finished by the open; the skip filter only candles finished by +60s;
    the minute-3 arm uses the candle starting at +120s, which finishes at +180s."""
    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"granularity": 60, "start": iso(opened_ts + 60 - SKIPF_RANGE_SECONDS),
                       "end": iso(opened_ts + MINUTE3_AT - 60)})
    return [(row[0], row[4], row[1], row[2]) for row in paced_json(f"{COINBASE_CANDLES}?{query}")]


def kalshi_minute3_quote(ticker, opened_ts):
    """Kalshi one-minute candle ending exactly at open+180s: closing YES bid/ask in dollars."""
    from research.backfill import SERIES, quote_prices
    end = opened_ts + MINUTE3_AT
    query = urlencode({"start_ts": end - 60, "end_ts": end, "period_interval": 1})
    payload = paced_json(f"{KALSHI_READ}/series/{SERIES}/markets/{ticker}/candlesticks?{query}")
    for candle in payload.get("candlesticks") or []:
        if int(candle.get("end_period_ts", 0)) == end:
            bid, ask = quote_prices(candle)
            return {"yes_bid": bid, "yes_ask": ask, "end_ts": end}
    return None


def minute3_decision(candles, quote, strike, opened_ts):
    """Decision inputs at open+180s, or the reason they are unusable."""
    spot = next((number(close) for start, close, *_ in candles or []
                 if int(start) == opened_ts + MINUTE3_AT - 60), None)
    if spot is None or quote is None or quote.get("end_ts") != opened_ts + MINUTE3_AT:
        return None, "missing_capture"
    gap = spot - strike if spot > 0 and strike and strike > 0 else None
    return {"decision_s": MINUTE3_AT, "spot": spot,
            "spot_source": "coinbase_1m_close_ending_+180s", "strike": strike, "gap": gap,
            "yes_bid": number(quote.get("yes_bid")), "yes_ask": number(quote.get("yes_ask")),
            "quote_source": "kalshi_1m_candle_close_ending_+180s"}, None


def scan_checks(snapshots):
    """One entry per SCAN_CHECKS second, from the live bot's ~1/s open snapshots (read after the fact).

    Each check uses the latest snapshot at or before that second, at most SCAN_MAX_AGE old, that has a
    valid book, a spot and a known strike; otherwise the check is None (missing)."""
    usable = []
    for at, bid, ask, bid_size, ask_size, spot, strike, known in snapshots or []:
        at, bid, ask, spot, strike = map(number, (at, bid, ask, spot, strike))
        if (at is not None and known and strike and strike > 0 and spot and spot > 0
                and bid is not None and ask is not None and 0 < bid <= ask < 1):
            usable.append((at, bid, ask, number(bid_size), number(ask_size), spot, strike))
    checks = {}
    for second in SCAN_CHECKS:
        found = [item for item in usable if second - SCAN_MAX_AGE <= item[0] <= second]
        if not found:
            checks[second] = None
            continue
        at, bid, ask, bid_size, ask_size, spot, strike = max(found)
        side = "yes" if spot > strike else "no"
        checks[second] = {"second": second, "snapshot_s": at, "spot": spot, "strike": strike,
                          "gap": spot - strike, "side": side,
                          "price": ask if side == "yes" else round(1 - bid, 6),
                          "yes_bid": bid, "yes_ask": ask,
                          "size": ask_size if side == "yes" else bid_size}
    return checks


def buyable(check, threshold, cap):
    """Reason the check cannot buy, or None. As the rule states, there is no displayed-size condition."""
    if check is None:
        return "missing_snapshot"
    if abs(check["gap"]) < threshold:
        return "below_threshold"
    if check["price"] > cap + 1e-9:
        return "above_cap"
    if check["price"] < SCAN_FLOOR - 1e-9:
        return "below_floor"
    return None


def scan_arm(checks, threshold, cap, seconds=SCAN_CHECKS, marks=SCAN_MARKS):
    lockout = trigger = None
    for second in seconds:
        check = checks.get(second)
        if check is None:
            continue
        if check["price"] > cap + 1e-9:
            lockout = {"second": second, "price": check["price"], "gap": check["gap"]}
            break
        if second in marks and buyable(check, threshold, cap) is None:
            trigger = check
            break
    if trigger:
        reason = None
    elif lockout:
        reason = "locked_out"
    elif all(checks.get(second) is None for second in seconds):
        reason = "missing_snapshots"
    elif all(checks.get(second) is None for second in marks):
        reason = "missing_snapshot"  # no lockout seen, but no buy mark could be checked
    else:
        reason = "no_trigger"
    return {"direction": trigger["side"] if trigger else None,
            "observed_ask": trigger["price"] if trigger else None,
            "displayed_size": trigger["size"] if trigger else None,
            "simulated_entry": trigger["price"] if trigger else None, "skip_reason": reason,
            "lockout": lockout, "trigger": trigger,
            "missing_checks": sum(checks.get(second) is None for second in seconds),
            "size_gate": False}


def live_scan_arm(snapshots, threshold, cap, lock_cap, lock_checks, mark=SHADOW_MARK, rise=None):
    """live_hook.Scan replayed from stored snapshots: each event (lockout checks plus the buy marks) uses the
    first snapshot at or after it and before it + min(2 s, next event); a missing or invalid event stops
    the market, as live does. Lockout compares against lock_cap; a buy needs 40c <= price <= cap. `mark` may be
    a tuple of buy marks: the first qualifying mark buys. rise=(seconds, limit) mirrors BTC_ENTRY_SKIP_RISE_CENTS:
    a qualifying mark is skipped when its side rose >= limit since the latest observed check at or before
    mark - seconds (none = allowed)."""
    usable = []
    for at, bid, ask, bid_size, ask_size, spot, strike, known in snapshots or []:
        at = number(at)
        if at is not None:
            usable.append((at, number(bid), number(ask), number(bid_size), number(ask_size),
                           number(spot), number(strike), known))
    usable.sort(key=lambda item: item[0])
    marks = tuple(mark) if isinstance(mark, (tuple, list)) else (mark,)
    events = sorted(set(lock_checks) | set(marks))
    checked, quotes = [], {}
    for index, second in enumerate(events):
        allowance = min(SHADOW_ALLOWANCE, events[index + 1] - second) if index + 1 < len(events) \
            else SHADOW_ALLOWANCE
        row = next((item for item in usable if second <= item[0] < second + allowance), None)
        if row is None:
            return dict(arm_none("missing_check"), stopped_at=second, checks=len(checked))
        at, bid, ask, bid_size, ask_size, spot, strike, known = row
        if (not known or not spot or spot <= 0 or not strike or strike <= 0
                or bid is None or ask is None or not 0 < bid < ask < 1):
            return dict(arm_none("data_unavailable"), stopped_at=second, checks=len(checked))
        quotes[second] = (bid, ask)
        side = "yes" if spot > strike else "no"
        price = ask if side == "yes" else round(1 - bid, 6)
        check = {"second": second, "snapshot_s": at, "spot": spot, "strike": strike, "gap": spot - strike,
                 "side": side, "price": price, "yes_bid": bid, "yes_ask": ask,
                 "size": ask_size if side == "yes" else bid_size}
        checked.append(second)
        if second in lock_checks and price > lock_cap + 1e-9:
            return dict(arm_none("locked_out"), lockout={"second": second, "price": price, "gap": spot - strike},
                        checks=len(checked))
        if second in marks:
            reason = buyable(check, threshold, cap)
            guard = None
            if reason is None and rise:
                earlier = [s for s in quotes if s <= second - rise[0]]
                before_s = max(earlier) if earlier else None
                before = None if before_s is None else (quotes[before_s][1] if side == "yes"
                                                        else round(1 - quotes[before_s][0], 6))
                change = None if before is None else round(price - before, 6)
                guard = {"seconds": rise[0], "limit": rise[1], "earlier_check": before_s, "price_before": before,
                         "change": change, "fired": change is not None and change >= rise[1] - 1e-9}
                if guard["fired"]:
                    reason = "price_rise"
            if reason is not None and second != marks[-1]:
                continue  # a later buy mark may still qualify, as live's Scan keeps going
            result = {"direction": side if reason is None else None,
                      "observed_ask": price if reason is None else None,
                      "displayed_size": check["size"] if reason is None else None,
                      "simulated_entry": price if reason is None else None, "skip_reason": reason,
                      "lockout": None, "trigger": check if reason is None else None, "check": check,
                      "checks": len(checked), "size_gate": False}
            if rise:
                result["rise_guard"] = guard
            return result
    return arm_none("no_trigger")


def arm_none(reason):
    return {"direction": None, "observed_ask": None, "displayed_size": None, "simulated_entry": None,
            "skip_reason": reason, "lockout": None, "trigger": None}


def single60_arm(checks, threshold, cap):
    check = checks.get(60)
    reason = buyable(check, threshold, cap)
    direction = check["side"] if check and abs(check["gap"]) >= threshold else None
    return {"direction": direction, "observed_ask": check["price"] if direction else None,
            "displayed_size": check["size"] if direction else None,
            "simulated_entry": check["price"] if reason is None else None, "skip_reason": reason,
            "check": check, "size_gate": False}


def streak(history, opened_ts, length=3):
    """Shared result of the `length` markets that opened 15, 30, ... minutes before, else None.

    history: (ticker, open_time, result) rows, newest first. All must be settled yes/no."""
    rows = list(history or [])[:length]
    expected = [opened_ts - 900 * k for k in range(1, length + 1)]
    if (len(rows) != length or [int(r[1].timestamp()) for r in rows] != expected
            or any(r[2] not in ("yes", "no") for r in rows)):
        return {"length": length, "known": False, "tickers": [r[0] for r in rows], "results": [r[2] for r in rows],
                "value": None}
    results = [r[2] for r in rows]
    return {"length": length, "known": True, "tickers": [r[0] for r in rows], "results": results,
            "value": results[0] if len(set(results)) == 1 else None}


def skip_filter(direction, spot, candles, prior, opened_ts, move_dollars=SKIPF_MOVE_DOLLARS):
    """Which skip rules fire for an entry `direction` at the 60s decision with spot `spot`."""
    decided = opened_ts + 60
    lows, highs, close_1h = [], [], None
    for start, close, *extra in candles or []:
        start, close = int(start), number(close)
        if close is None or close <= 0 or not decided - SKIPF_RANGE_SECONDS <= start <= decided - 60:
            continue  # only candles finished by the decision
        low, high = (number(extra[0]), number(extra[1])) if len(extra) >= 2 else (close, close)
        lows.append(low or close)
        highs.append(high or close)
        if start == decided - 3600:
            close_1h = close  # close one hour before the decision
    detail = {"streak": prior, "range_low": None, "range_high": None, "range_position": None,
              "move_1h": None, "move_limit": move_dollars, "fired": [], "unavailable": []}
    streak_rule = f"streak{(prior or {}).get('length', 3)}_same_side"
    if prior and prior["known"]:
        if prior["value"] == direction:
            detail["fired"].append(streak_rule)
    else:
        detail["unavailable"].append(streak_rule)
    if spot and lows and len(lows) >= SKIPF_RANGE_SECONDS // 60 * .9:
        low, high = min(lows + [spot]), max(highs + [spot])
        position = (spot - low) / (high - low) if high > low else .5
        detail.update(range_low=low, range_high=high, range_position=position)
        if (direction == "yes" and position >= 1 - SKIPF_RANGE_EDGE
                or direction == "no" and position <= SKIPF_RANGE_EDGE):
            detail["fired"].append("range_3h_extreme")
    else:
        detail["unavailable"].append("range_3h_extreme")
    if spot and close_1h:
        move = spot - close_1h
        detail["move_1h"] = move
        if direction == "yes" and move > move_dollars or direction == "no" and move < -move_dollars:
            detail["fired"].append("move_1h_with_entry")
    else:
        detail["unavailable"].append("move_1h_with_entry")
    return detail


def gate60(check, candles, prior, opened_ts, move_dollars=SKIPF_MOVE_DOLLARS):
    """The live Early skip filter (streak 4, 3h range 20%, 1h $360, missing data = trade) at +60 s for the side
    BTC is on at +60 s, whether or not Early would buy. Late gate arms skip entries on the flagged side."""
    if check is None:
        return None
    detail = skip_filter(check["side"], check["spot"], candles, prior, opened_ts, move_dollars)
    return dict(detail, side=check["side"], spot=check["spot"])


def skipf_arm(base, candles, prior, opened_ts, move_dollars=SKIPF_MOVE_DOLLARS, price_band=None):
    arm = dict(base)
    trigger = base.get("trigger")
    arm["skip_filter"] = None
    if trigger:
        arm["skip_filter"] = skip_filter(trigger["side"], trigger["spot"], candles, prior, opened_ts,
                                         move_dollars)
        if price_band and price_band[0] - 1e-9 <= trigger["price"] < price_band[1] - 1e-9:
            arm["skip_filter"]["fired"].append("entry_%d_%d" % (round(price_band[0] * 100),
                                                                round(price_band[1] * 100)))
        if arm["skip_filter"]["fired"]:
            arm.update(simulated_entry=None, skip_reason="skip_filter")
    return arm


def fade_arm(checks, prior):
    check = checks.get(60)
    arm = {"direction": None, "observed_ask": None, "displayed_size": None, "simulated_entry": None,
           "skip_reason": None, "streak": prior, "check": check}
    if not prior or not prior["known"]:
        arm["skip_reason"] = "missing_history"
    elif prior["value"] is None:
        arm["skip_reason"] = "no_streak"
    elif check is None:
        arm["skip_reason"] = "missing_snapshot"
    else:
        side = "no" if prior["value"] == "yes" else "yes"
        price = check["yes_ask"] if side == "yes" else round(1 - check["yes_bid"], 6)
        arm.update(direction=side, observed_ask=price)
        if price > FADE_CAP + 1e-9:
            arm["skip_reason"] = "above_cap"
        elif price < FADE_FLOOR - 1e-9:
            arm["skip_reason"] = "below_floor"
        else:
            arm["simulated_entry"] = price
    return arm


def add_missing_gate60(conn, fetch_candles=coinbase_candles, now=None, limit=40):
    """Add gate60 (flagged backfilled) to observations since 2026-12-28 recorded before it existed, with Coinbase
    candles as in collect(). At most `limit` markets per call; waits outside the open blackout. Returns updated."""
    if in_blackout(int(now if now is not None else time.time())):
        return 0
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT ticker, payload FROM research.paper_observations
                       WHERE experiment=%s AND open_time >= '2026-12-28T00:00:00+00:00' AND NOT payload ? 'gate60'
                       ORDER BY open_time DESC LIMIT %s""", (EXPERIMENT, limit))
        for ticker, payload in cur.fetchall():
            cur.execute(SNAPSHOTS_SQL, (ticker,))
            check = scan_checks(cur.fetchall()).get(60)
            opened_ts = int(datetime.fromisoformat(payload["open_time"]).timestamp())
            try:
                candles = fetch_candles(opened_ts) if check else None
            except Exception as exc:  # public endpoint; the gate is then recorded as unknown
                logging.warning("PAPER GATE60 candles unavailable for %s: %s", ticker, exc)
                candles, check = None, None
            gate = gate60(check, candles, payload.get("prior_results_4"), opened_ts)
            if gate is not None:
                gate["backfilled"] = True
            cur.execute("""UPDATE research.paper_observations SET payload = payload || jsonb_build_object('gate60', %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(gate, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER GATE60 BACKFILLED on %s recorded markets", updated)
    return updated


def in_blackout(now_ts):
    position = now_ts % 900
    return position >= 900 - BLACKOUT_BEFORE or position < BLACKOUT_AFTER


def observation(row, vol=None, candles=None, quote3=None, snapshots=None, history=None):
    (ticker, opened, closed, spot_at, spot, spot_time, quote_at, strike, bid, ask,
     bid_size, ask_size, *extra) = row
    any_strike = extra[0] if extra else None
    spot, strike, bid, ask, bid_size, ask_size = map(
        number, (spot, strike, bid, ask, bid_size, ask_size))
    result = {"ticker": ticker, "open_time": opened.isoformat(), "close_time": closed.isoformat(),
              "spot_captured_at": spot_at.isoformat() if spot_at else None,
              "spot_time": spot_time.isoformat() if spot_time else None,
              "quote_at": quote_at.isoformat() if quote_at else None,
              "spot": spot, "strike": strike, "yes_bid": bid, "yes_ask": ask,
              "yes_bid_size": bid_size, "yes_ask_size": ask_size, "volatility": vol,
              "strategies": {}}
    gap = spot - strike if spot is not None and strike is not None and spot > 0 and strike > 0 else None
    result["gap"] = gap
    book_ok = bid is not None and ask is not None and 0 < bid <= ask < 1

    def add_strategy(name, direction, reason, signal_at, cap=None):
        quote_after_signal = (quote_at is not None and signal_at is not None
                              and quote_at >= signal_at)
        usable_book = book_ok and quote_after_signal
        price = (ask if direction == "yes" else 1 - bid) if direction and usable_book else None
        size = (ask_size if direction == "yes" else bid_size) if direction and usable_book else None
        executable = price is not None and size is not None and size >= 1
        above_cap = executable and cap is not None and price > cap + 1e-9
        if direction and not quote_after_signal:
            reason = "missing_quote" if quote_at is None else "quote_precedes_signal"
        elif direction and not book_ok:
            reason = "missing_quote"
        elif direction and not executable:
            reason = "insufficient_displayed_size"
        elif above_cap:
            reason = "above_cap"
        result["strategies"][name] = {
            "direction": direction, "observed_ask": price, "displayed_size": size,
            "simulated_entry": price if executable and not above_cap else None, "skip_reason": reason}

    for name, threshold in GAP_STRATEGIES.items():
        direction = None if gap is None or abs(gap) <= threshold else ("yes" if gap > 0 else "no")
        reason = "missing_signal" if gap is None else "below_threshold" if not direction else None
        add_strategy(name, direction, reason, spot_at)
    bucket = (vol or {}).get("bucket")
    for name, (wanted, threshold, cap) in VOL_STRATEGIES.items():
        direction = None
        if gap is None:
            reason = "missing_signal"
        elif bucket is None:
            reason = "missing_volatility"
        elif bucket != wanted:
            reason = f"volatility_{bucket}"
        elif abs(gap) < threshold:
            reason = "below_threshold"
        else:
            direction, reason = ("yes" if gap > 0 else "no"), None
        add_strategy(name, direction, reason, spot_at, cap)
    minute3, problem = minute3_decision(candles, quote3, number(any_strike), int(opened.timestamp()))
    result["minute3"] = minute3
    for name, (wanted, threshold, cap) in MINUTE3_STRATEGIES.items():
        direction, reason, price, size = None, None, None, None
        gap3 = minute3["gap"] if minute3 else None
        if problem:
            reason = problem
        elif gap3 is None:
            reason = "missing_signal"
        elif bucket is None:
            reason = "missing_volatility"
        elif bucket != wanted:
            reason = f"volatility_{bucket}"
        elif abs(gap3) < threshold:
            reason = "below_threshold"
        else:
            direction = "yes" if gap3 > 0 else "no"
            b, a = minute3["yes_bid"], minute3["yes_ask"]
            if b is None or a is None or not 0 < b <= a < 1:
                reason = "missing_quote"
            else:
                # Candles carry no displayed size, so this arm cannot require one.
                price = a if direction == "yes" else round(1 - b, 6)
                if price > cap + 1e-9:
                    reason = "above_cap"
        result["strategies"][name] = {
            "direction": direction, "observed_ask": price, "displayed_size": size,
            "simulated_entry": price if direction and reason is None else None, "skip_reason": reason}
    checks = scan_checks(snapshots)
    result["scan_checks_missing"] = [second for second in SCAN_CHECKS if checks[second] is None]
    for name, (threshold, cap) in SCAN_STRATEGIES.items():
        result["strategies"][name] = scan_arm(checks, threshold, cap)
    for name, (threshold, cap) in SINGLE60_STRATEGIES.items():
        result["strategies"][name] = single60_arm(checks, threshold, cap)
    for name, (threshold, cap) in EARLY5_STRATEGIES.items():
        result["strategies"][name] = scan_arm(checks, threshold, cap, EARLY5_CHECKS, EARLY_MARKS)
    for name, (threshold, cap) in EARLY15_STRATEGIES.items():
        result["strategies"][name] = scan_arm(checks, threshold, cap, EARLY15_CHECKS, EARLY_MARKS)
    prior = streak(history, int(opened.timestamp()))
    result["prior_results"] = prior
    for name, base in SKIPF_STRATEGIES.items():
        result["strategies"][name] = skipf_arm(result["strategies"][base], candles, prior,
                                               int(opened.timestamp()))
    result["strategies"][FADE_STRATEGY] = fade_arm(checks, prior)
    priors = {3: prior, 4: streak(history, int(opened.timestamp()), 4)}
    result["prior_results_4"] = priors[4]
    result["gate60"] = gate60(checks.get(60), candles, priors[4], int(opened.timestamp()))
    for name, (base, length, move, band) in SKIPF2_STRATEGIES.items():
        result["strategies"][name] = skipf_arm(result["strategies"][base], candles, priors[length],
                                               int(opened.timestamp()), move, band)
    for name, (threshold, cap, lock_cap, lock_checks, skip) in SHADOW_EARLY_STRATEGIES.items():
        base = shadow_scan(name, snapshots)
        if skip:
            base = restrict_skip(skipf_arm(base, candles, priors[skip[0]],
                                           int(opened.timestamp()) + decision_shift(base), skip[1]),
                                 skip_only(skip))
        result["strategies"][name] = base
    return result


def stored_skip(payload, direction, spot, prior, move_dollars):
    """Skip-filter detail for a backfilled arm, rebuilt from another arm's stored range and 1-hour move
    (candles are not stored). None when no sibling arm recorded them."""
    source = next((arm["skip_filter"] for arm in payload.get("strategies", {}).values()
                   if isinstance(arm, dict) and (arm.get("skip_filter") or {}).get("range_low") is not None
                   and arm["skip_filter"].get("move_1h") is not None and arm.get("trigger")), None)
    if source is None:
        return None
    sibling_spot = next(arm["trigger"]["spot"] for arm in payload["strategies"].values()
                        if isinstance(arm, dict) and arm.get("skip_filter") is source)
    close_1h = sibling_spot - source["move_1h"]
    low, high = min(source["range_low"], spot), max(source["range_high"], spot)
    position = (spot - low) / (high - low) if high > low else .5
    move = spot - close_1h
    detail = {"streak": prior, "range_low": low, "range_high": high, "range_position": position,
              "move_1h": move, "move_limit": move_dollars, "fired": [], "unavailable": [],
              "source": "backfill_from_stored_sibling"}
    if prior and prior.get("known"):
        if prior["value"] == direction:
            detail["fired"].append(f"streak{prior['length']}_same_side")
    else:
        detail["unavailable"].append(f"streak{(prior or {}).get('length', 3)}_same_side")
    if direction == "yes" and position >= 1 - SKIPF_RANGE_EDGE or direction == "no" and position <= SKIPF_RANGE_EDGE:
        detail["fired"].append("range_3h_extreme")
    if direction == "yes" and move > move_dollars or direction == "no" and move < -move_dollars:
        detail["fired"].append("move_1h_with_entry")
    return detail


def backfill_shadow_arms(payload, snapshots, candles=None):
    """SHADOW_EARLY_STRATEGIES arms for an observation recorded before they existed (flagged backfilled).
    The skip filter uses a sibling arm's stored range/move, else `candles` (Coinbase, as in collect())."""
    added = {}
    opened_ts = int(datetime.fromisoformat(payload["open_time"]).timestamp()) if payload.get("open_time") else None
    for name, (threshold, cap, lock_cap, lock_checks, skip) in SHADOW_EARLY_STRATEGIES.items():
        if name in payload.get("strategies", {}):
            continue
        arm = shadow_scan(name, snapshots)
        if skip and arm.get("trigger"):
            prior = payload.get("prior_results_4" if skip[0] == 4 else "prior_results")
            detail = stored_skip(payload, arm["trigger"]["side"], arm["trigger"]["spot"], prior, skip[1])
            if detail is None and candles and opened_ts:
                detail = skip_filter(arm["trigger"]["side"], arm["trigger"]["spot"], candles, prior,
                                     opened_ts + decision_shift(arm), skip[1])
                detail["source"] = "backfill_coinbase_candles"
            if detail is None:
                arm.update(simulated_entry=None, skip_reason="backfill_skip_unavailable", skip_filter=None)
            else:
                arm["skip_filter"] = detail
                if detail["fired"]:
                    arm.update(simulated_entry=None, skip_reason="skip_filter")
                restrict_skip(arm, skip_only(skip))
        arm["backfilled"] = True
        added[name] = arm
    return added


def needs_candles(payload, snapshots):
    """True when a backfilled live replica would trigger but no sibling stored the skip-filter inputs."""
    for name, (threshold, cap, lock_cap, lock_checks, skip) in SHADOW_EARLY_STRATEGIES.items():
        arm = shadow_scan(name, snapshots)
        if skip and arm.get("trigger") and stored_skip(payload, arm["trigger"]["side"], arm["trigger"]["spot"],
                                                       None, skip[1]) is None:
            return True
    return False


def add_missing_shadow_arms(conn, fetch_candles=coinbase_candles, now=None):
    """Add SHADOW_EARLY_STRATEGIES to observations recorded before them; existing arms are never changed.
    Markets that need Coinbase candles wait while inside the open blackout. Returns rows updated."""
    names = list(SHADOW_EARLY_STRATEGIES)
    updated = 0
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT ticker, payload FROM research.paper_observations
                       WHERE experiment=%s AND NOT (payload->'strategies' ?& %s)""", (EXPERIMENT, names))
        for ticker, payload in cur.fetchall():
            cur.execute(SNAPSHOTS_SQL, (ticker,))
            snapshots = cur.fetchall()
            candles = None
            if needs_candles(payload, snapshots):
                if in_blackout(int(now if now is not None else time.time())):
                    continue
                try:
                    candles = fetch_candles(int(datetime.fromisoformat(payload["open_time"]).timestamp()))
                except Exception as exc:  # public endpoint; recorded as unavailable rather than retried forever
                    logging.warning("PAPER SHADOW candles unavailable for %s: %s", ticker, exc)
            added = backfill_shadow_arms(payload, snapshots, candles)
            cur.execute("""UPDATE research.paper_observations
                           SET payload = jsonb_set(payload, '{strategies}', (payload->'strategies') || %s::jsonb)
                           WHERE experiment=%s AND ticker=%s""",
                        (json.dumps(added, allow_nan=False), EXPERIMENT, ticker))
            updated += cur.rowcount
    if updated:
        logging.info("PAPER SHADOW ARMS BACKFILLED on %s recorded markets", updated)
    return updated


def summarize(rows, started_at, experiment=EXPERIMENT, names=STRATEGIES):
    output = {"experiment": experiment, "started_at": started_at.isoformat(),
              "observed_markets": len(rows), "strategies": {}, "days_utc": {}}
    output["strategies"] = strategy_summary(rows, names)
    for day in sorted({payload["open_time"][:10] for payload, _ in rows}):
        subset = [(payload, result) for payload, result in rows if payload["open_time"][:10] == day]
        output["days_utc"][day] = {"observed_markets": len(subset),
                                    "strategies": strategy_summary(subset, names)}
    return output


def strategy_summary(rows, names=STRATEGIES):
    output = {}
    # Older experiments lack newer arms; report only arms they actually recorded.
    names = [name for name in names
             if not rows or any(name in payload["strategies"] for payload, _ in rows)]
    for name in names:
        selected = [(payload["strategies"][name], outcome) for payload, outcome in rows
                    if name in payload["strategies"]]
        signals = sum(item["direction"] is not None for item, _ in selected)
        settled_signals = [(item, outcome) for item, outcome in selected
                           if item["direction"] is not None and outcome in ("yes", "no")]
        signal_wins = sum(item["direction"] == outcome for item, outcome in settled_signals)
        simulated = [(item, outcome) for item, outcome in selected if item["simulated_entry"] is not None]
        settled = [(item, outcome) for item, outcome in simulated if outcome in ("yes", "no")]
        wins = sum(item["direction"] == outcome for item, outcome in settled)
        pnl = [int(item["direction"] == outcome) - item["simulated_entry"] -
               fee(item["simulated_entry"]) for item, outcome in settled]
        reasons = {}
        for item, _ in selected:
            if item["skip_reason"]:
                reasons[item["skip_reason"]] = reasons.get(item["skip_reason"], 0) + 1
        output[name] = {
            "observed": len(selected),
            "signals": signals, "signal_coverage": signals / len(selected) if selected else None,
            "signals_settled": len(settled_signals), "signal_wins": signal_wins,
            "signal_accuracy": signal_wins / len(settled_signals) if settled_signals else None,
            "signal_accuracy_wilson95": wilson(signal_wins, len(settled_signals)),
            "simulated_entries": len(simulated), "settled": len(settled),
            "wins": wins, "accuracy": wins / len(settled) if settled else None,
            "accuracy_wilson95": wilson(wins, len(settled)),
            "mean_net_per_contract": sum(pnl) / len(pnl) if pnl else None,
            "total_net": sum(pnl) if pnl else None, "skip_reasons": reasons}
    return output


def report_lines(summary):
    """Compact log form of summarize(): one header plus one line per strategy."""
    def pct(value):
        return "n/a" if value is None else f"{value*100:.1f}%"

    def interval(bounds):
        return "n/a" if bounds is None else f"{bounds[0]*100:.1f}-{bounds[1]*100:.1f}%"

    def cents(value):
        return "n/a" if value is None else f"{value*100:+.2f}c"

    lines = [f"PAPER SUMMARY experiment={summary['experiment']} started={summary['started_at']} "
             f"observed_markets={summary['observed_markets']}"]
    for name, m in summary["strategies"].items():
        skips = ",".join(f"{k}={v}" for k, v in sorted(m["skip_reasons"].items())) or "none"
        lines.append(
            f"PAPER {name}: observed={m['observed']} signals={m['signals']} coverage={pct(m['signal_coverage'])} "
            f"signal_acc={m['signal_wins']}/{m['signals_settled']}={pct(m['signal_accuracy'])} "
            f"wilson95={interval(m['signal_accuracy_wilson95'])} | entries={m['simulated_entries']} "
            f"acc={m['wins']}/{m['settled']}={pct(m['accuracy'])} "
            f"wilson95={interval(m['accuracy_wilson95'])} net/contract={cents(m['mean_net_per_contract'])} "
            f"total={cents(m['total_net'])} skips={skips}")
    return lines


def connect():
    import psycopg2
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    return psycopg2.connect(url, connect_timeout=10, application_name="btc15_paper_research",
                            options="-c statement_timeout=15000 -c lock_timeout=2000")


def initialize(conn):
    with conn, conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute("INSERT INTO research.paper_experiments(id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (EXPERIMENT,))
        cur.execute("SELECT started_at FROM research.paper_experiments WHERE id=%s", (EXPERIMENT,))
        return cur.fetchone()[0]


def collect(conn, fetch_candles=coinbase_candles, now=None, fetch_quote=kalshi_minute3_quote):
    observations = []
    def clock():
        return int(now if now is not None else time.time())
    with conn, conn.cursor() as cur:
        cur.execute(MARKETS_SQL, (EXPERIMENT, EXPERIMENT))
        rows = cur.fetchall()
        for row in rows:
            opened_ts = int(row[1].timestamp())
            vol = candles = quote3 = None
            now_ts = clock()  # re-checked per market: a long cycle can run into the next open
            # No request inside the open blackout; markets wait for the next quiet cycle.
            if not in_blackout(now_ts):
                try:
                    candles = fetch_candles(opened_ts)
                    vol = volatility(candles, opened_ts)
                except Exception as exc:  # public endpoint; retry on a later cycle
                    logging.warning("PAPER VOLATILITY unavailable for %s: %s", row[0], exc)
                try:
                    quote3 = fetch_quote(row[0], opened_ts)
                except Exception as exc:
                    logging.warning("PAPER MINUTE3 quote unavailable for %s: %s", row[0], exc)
            cur.execute(HISTORY_SQL, (row[1], row[1]))  # database read: previous 4 results
            history = cur.fetchall()
            complete = (vol is not None and streak(history, opened_ts)["known"]
                        and minute3_decision(candles, quote3, None, opened_ts)[1] is None)
            if not complete and now_ts < opened_ts + VOLATILITY_DEADLINE:
                continue  # Observations are immutable, so wait rather than record a gap.
            cur.execute(SNAPSHOTS_SQL, (row[0],))  # database read; written by the live bot by +120s
            data = observation(row, vol, candles, quote3, cur.fetchall(), history)
            cur.execute("""INSERT INTO research.paper_observations(experiment,ticker,open_time,payload)
                           VALUES (%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                        (EXPERIMENT, row[0], row[1], json.dumps(data, allow_nan=False)))
            if cur.rowcount:
                observations.append(data)
    for data in observations:
        logging.info("PAPER OBSERVATION %s", json.dumps(data, allow_nan=False))
    return len(observations)


def report(conn, experiment=EXPERIMENT):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT started_at FROM research.paper_experiments WHERE id=%s", (experiment,))
        row = cur.fetchone()
        if not row:
            raise RuntimeError("Paper experiment not initialized")
        start = row[0]
        cur.execute("""SELECT o.payload, m.result FROM research.paper_observations o
                       LEFT JOIN public.markets m ON m.ticker=o.ticker
                       WHERE o.experiment=%s ORDER BY o.open_time, o.ticker""", (experiment,))
        return summarize(cur.fetchall(), start, experiment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true", help="Print current report and exit")
    parser.add_argument("--once", action="store_true", help="Collect once, report and exit")
    parser.add_argument("--experiment", default=EXPERIMENT,
                        help="With --report, show an earlier experiment such as delayed_gap_v3")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conn = connect()
    try:
        if not args.report:
            start = initialize(conn)
            from research.late import initialize_late
            initialize_late(conn)
            logging.info("PAPER START experiment=%s prospective_start=%s; no orders", EXPERIMENT, start)
        if args.report:
            print(json.dumps(report(conn, args.experiment), indent=2), flush=True)
            return
        interval = int(os.getenv("PAPER_SUMMARY_SECONDS", "3600"))
        last, last_logged = None, None
        from research.shadow import mode_setting, contracts_setting
        mode_setting(), contracts_setting()  # fail fast on an invalid AUTO_MODE / AUTO_CONTRACTS
        while True:
            from research.late import collect_late, late_lines
            collect(conn)
            add_missing_shadow_arms(conn)  # arms added after markets were recorded; no-op once filled
            try:
                add_missing_gate60(conn)  # replay input for the Early-gate Late arms; no-op once filled
            except Exception as exc:
                logging.warning("PAPER GATE60 backfill unavailable: %s", exc)
            try:
                from research.late import sync_minutes
                sync_minutes(conn)  # Coinbase 1-minute closes for the Sniper 24h-trend guard
            except Exception as exc:
                logging.warning("PAPER MINUTES sync unavailable: %s", exc)
            try:
                collect_late(conn)  # settled markets' stored late snapshots (+ the minute table)
                late = late_lines(conn)
            except Exception as exc:  # the open-time arms keep running
                logging.warning("PAPER LATE unavailable: %s", exc)
                late = []
            try:
                from research.shadow import shadow_lines
                late += shadow_lines(conn)
            except Exception as exc:  # comparisons and auto shadow never stop collection
                logging.warning("SHADOW unavailable: %s", exc)
            lines = report_lines(report(conn)) + late
            # Changed summaries are logged at most once per interval to fit Railway log exports.
            if lines != last and (last_logged is None or args.once
                                  or time.monotonic()-last_logged >= interval):
                for line in lines:
                    logging.info("%s", line)
                last, last_logged = lines, time.monotonic()
            if args.once:
                break
            time.sleep(120)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
