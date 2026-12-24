"""Mastermind scoring for BTC 15 Bot: pure, point-based UP/DOWN/STAY decision for one 15-minute market.

Ported from the old bot's mastermind_v3.py with the strategy-vote group removed.
Positive points favour UP, negative favour DOWN. Group multipliers, caps and the STAY band are
starting values from the old 63-78 market sweep and must be re-tuned on this bot's own data.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

GROUP_SCALE = {'5m': -2, '10m': 0, '15m': -0.5, 'provisional': 0, '30m': 2, 'volatility': -1}
MOVE_SCALE = {'5m': 0.25, '15m': 1}
VOLATILITY_SCALE = 0.5
CAP = 3
STAY_BAND = 6
TOD_SCALE = {'00-06': 1.0, '06-12': 1.0, '12-18': 1.0, '18-24': 1.0}


def _sign(v):
    return 0 if v is None or v == 0 else (1 if v > 0 else -1)


def move_points(change, scale=1):
    """BTC move in dollars: <$10 = 0, $10-25 = 1, $25-100 = 2 with the move, $100+ = 3 against it (snap back)."""
    if change is None:
        return 0
    size = abs(change)
    if size < 10 * scale:
        return 0
    return (1 if size < 25 * scale else 2 if size < 100 * scale else -3) * _sign(change)


def share_points(results, n):
    """Last n results (newest first, 'yes'/'no'). 70%/75%/80% one way = 1/2/3 points AGAINST that side."""
    window = results[:n]
    if len(window) < n:
        return 0
    ups = sum(r == 'yes' for r in window)
    share = max(ups, n - ups) / n
    points = 3 if share >= 0.8 else 2 if share >= 0.75 else 1 if share >= 0.7 else 0
    return -points * (1 if ups > n - ups else -1)


def reversal_points(results):
    """3 of the same result in a row = 4 points against it, 4 or more = 7."""
    if not results or results[0] not in ('yes', 'no'):
        return 0
    run = 0
    for r in results:
        if r != results[0]:
            break
        run += 1
    points = 7 if run >= 4 else 4 if run == 3 else 0
    return -points if results[0] == 'yes' else points


def volatility_points(range_pct):
    """60-minute high-low as % of price: <0.15 = 0, then 0.15 / 0.3 / 0.5 = 1 / 2 / 3."""
    if range_pct is None or range_pct < 0.15:
        return 0
    return 3 if range_pct >= 0.5 else 2 if range_pct >= 0.3 else 1


def tod_group(when=None):
    """6-hour US Pacific group label, e.g. '12-18'. Naive times are UTC."""
    when = when or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    hour = when.astimezone(ZoneInfo('America/Los_Angeles')).hour
    return '%02d-%02d' % (hour // 6 * 6, hour // 6 * 6 + 6)


def score(d300, d600, d900, d1800, d3600, results, provisional=None, range_pct=None, when=None):
    """Return (total, parts). d* are BTC dollar changes over 5/10/15/30/60 minutes; results newest first."""
    parts = {
        '5m': move_points(d300, MOVE_SCALE.get('5m', 1)),
        '10m': move_points(d600),
        '15m': move_points(d900, MOVE_SCALE.get('15m', 1)),
        '30m': move_points(d1800),
        '60m': move_points(d3600),
        'provisional': {'UP': 1, 'DOWN': -1}.get(provisional, 0),
        'volatility': volatility_points(None if range_pct is None else range_pct / VOLATILITY_SCALE) * _sign(d300),
    }
    parts = {k: v * GROUP_SCALE.get(k, 1) for k, v in parts.items()}
    for n in (10, 20, 50, 100):
        parts['last%d' % n] = share_points(results, n)
    parts['reversal'] = reversal_points(results)
    parts = {k: max(-CAP, min(CAP, v)) for k, v in parts.items()}
    k = TOD_SCALE.get(tod_group(when), 1.0)
    return sum(parts.values()) * k, parts


def decide(d300, d600, d900, d1800, d3600, results, provisional=None, range_pct=None, when=None, may_stay=True):
    """Return (decision, reason). STAY inside the band unless may_stay is False; ties fall back to 10m, 5m, then provisional."""
    total, parts = score(d300, d600, d900, d1800, d3600, results, provisional, range_pct, when)
    reason = 'total %+g [%s]' % (total, ' '.join('%s%+g' % kv for kv in parts.items()))
    if may_stay and abs(total) <= STAY_BAND:
        return 'STAY', reason
    if total:
        return ('UP' if total > 0 else 'DOWN'), reason
    for s in (_sign(d600), _sign(d300), parts['provisional']):
        if s:
            return ('UP' if s > 0 else 'DOWN'), reason
    return 'UP', reason
