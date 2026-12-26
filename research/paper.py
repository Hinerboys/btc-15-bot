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
# Minute-3 arms decide from the worker's own spot+book capture at open+180s.
MINUTE3_STRATEGIES = {"calm_vol_gap35_min3_cap70": ("calm", 35, .70)}
STRATEGIES = tuple(GAP_STRATEGIES) + tuple(VOL_STRATEGIES) + tuple(MINUTE3_STRATEGIES)
MINUTE3_AT, MINUTE3_TOLERANCE = 180, 5  # same 5-second freshness window as the 70-75s quote
MINUTE3_WINDOW_END = 200  # stop trying to capture this many seconds after open
KALSHI_READ = "https://external-api-read.kalshi.com/trade-api/v2"
COINBASE_TICKER = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"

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
CREATE TABLE IF NOT EXISTS research.paper_captures (
  ticker text PRIMARY KEY, open_time timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), payload jsonb NOT NULL
);
"""

MARKETS_SQL = """
SELECT m.ticker, m.open_time, m.close_time,
       p.captured_at, p.spot, p.spot_time,
       q.captured_at, p.strike, q.yes_bid, q.yes_ask, q.yes_bid_size, q.yes_ask_size,
       k.strike, c.payload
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
LEFT JOIN research.paper_captures c ON c.ticker=m.ticker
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
    for start, close in candles:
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


def coinbase_candles(opened_ts):
    """Public, unauthenticated Coinbase candles for the hour before opened_ts."""
    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"granularity": 60, "start": iso(opened_ts - 3660), "end": iso(opened_ts - 60)})
    request = Request(f"{COINBASE_CANDLES}?{query}", headers={"User-Agent": "btc15-paper-research"})
    with urlopen(request, timeout=10) as response:
        rows = json.load(response)
    return [(row[0], row[4]) for row in rows]


def http_json(url, timeout=5):
    request = Request(url, headers={"User-Agent": "btc15-paper-research"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def fetch_spot_now():
    """Latest Coinbase BTC-USD trade: (price, ISO trade time)."""
    data = http_json(COINBASE_TICKER)
    return float(data["price"]), data["time"]


def best_level(levels):
    """Highest-priced (dollars, size) bid with size > 0 from Kalshi's [[price, size], ...] strings."""
    usable = [(float(price), float(size)) for price, size in levels or [] if float(size) > 0]
    return max(usable) if usable else (None, None)


def fetch_book_now(ticker):
    """Public Kalshi order-book top: yes_bid, yes_ask (= 1 - best NO bid) and displayed sizes."""
    book = http_json(f"{KALSHI_READ}/markets/{ticker}/orderbook")["orderbook_fp"]
    yes_bid, yes_bid_size = best_level(book.get("yes_dollars"))
    no_bid, no_bid_size = best_level(book.get("no_dollars"))
    return {"yes_bid": yes_bid, "yes_bid_size": yes_bid_size,
            "yes_ask": None if no_bid is None else round(1 - no_bid, 6), "yes_ask_size": no_bid_size}


def market_ticker(opened_ts):
    """KXBTC15M ticker named for the close time in US Eastern, e.g. KXBTC15M-26DEC241045-45."""
    from zoneinfo import ZoneInfo
    close = datetime.fromtimestamp(opened_ts + 900, timezone.utc).astimezone(ZoneInfo("America/New_York"))
    months = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
    return "KXBTC15M-%02d%s%02d%02d%02d-%02d" % (close.year % 100, months[close.month - 1], close.day,
                                                 close.hour, close.minute, close.minute)


def capture_minute3(conn, opened_ts, clock=time.time, fetch_spot=fetch_spot_now, fetch_book=fetch_book_now):
    """One spot then one book request for the market that opened at opened_ts. Returns True once stored.

    This is the paper worker's only request inside the open blackout: two public requests per market,
    after the live bot's own capture window (which ends at +120s)."""
    opened = datetime.fromtimestamp(opened_ts, timezone.utc)
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT ticker FROM public.markets
                       WHERE open_time BETWEEN %s - interval '2 seconds' AND %s + interval '2 seconds'
                         AND ticker LIKE 'KXBTC15M-%%' ORDER BY open_time LIMIT 1""", (opened, opened))
        found = cur.fetchone()
        ticker = found[0] if found else market_ticker(opened_ts)
        cur.execute("SELECT 1 FROM research.paper_captures WHERE ticker=%s", (ticker,))
        if cur.fetchone():
            return True
    spot_sent = clock()
    spot, spot_time = fetch_spot()
    spot_received = clock()
    book_sent = clock()
    book = fetch_book(ticker)
    book_at = (book_sent + clock()) / 2
    payload = {"ticker": ticker, "source": "coinbase_ticker+kalshi_orderbook",
               "spot": spot, "spot_time": spot_time,
               "spot_requested_s": round(spot_sent - opened_ts, 3),
               "spot_received_s": round(spot_received - opened_ts, 3),
               "book_at_s": round(book_at - opened_ts, 3), **book}
    with conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO research.paper_captures(ticker, open_time, payload)
                       VALUES (%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                    (ticker, opened, json.dumps(payload, allow_nan=False)))
    logging.info("PAPER MINUTE3 CAPTURE %s spot=%s yes_bid=%s yes_ask=%s at=+%ss", ticker, spot,
                 book["yes_bid"], book["yes_ask"], payload["book_at_s"])
    return True


def minute3_decision(capture, strike, opened):
    """The +180s decision inputs from a stored capture, or a reason they are unusable."""
    if not capture:
        return None, "missing_capture"
    spot, bid, ask = (number(capture.get(k)) for k in ("spot", "yes_bid", "yes_ask"))
    received, book_at = capture.get("spot_received_s"), capture.get("book_at_s")
    try:
        traded = datetime.fromisoformat(capture["spot_time"].replace("Z", "+00:00"))
        spot_age = opened.timestamp() + received - traded.timestamp()
    except (AttributeError, KeyError, TypeError, ValueError):
        spot_age = None
    low, high = MINUTE3_AT, MINUTE3_AT + MINUTE3_TOLERANCE
    fresh = (received is not None and book_at is not None and low <= received <= high
             and low <= book_at <= high and book_at >= received
             and spot_age is not None and -2 <= spot_age <= MINUTE3_TOLERANCE)  # 2s clock-skew allowance
    gap = spot - strike if spot and strike and spot > 0 and strike > 0 else None
    decision = {"decision_s": book_at, "spot": spot, "spot_time": capture.get("spot_time"),
                "spot_age_s": None if spot_age is None else round(spot_age, 3), "strike": strike,
                "gap": gap, "yes_bid": bid, "yes_ask": ask,
                "yes_bid_size": number(capture.get("yes_bid_size")),
                "yes_ask_size": number(capture.get("yes_ask_size")), "fresh": fresh}
    return decision, None if fresh else "stale_capture"


def in_blackout(now_ts):
    position = now_ts % 900
    return position >= 900 - BLACKOUT_BEFORE or position < BLACKOUT_AFTER


def observation(row, vol=None):
    (ticker, opened, closed, spot_at, spot, spot_time, quote_at, strike, bid, ask,
     bid_size, ask_size, *extra) = row
    any_strike, capture = (extra + [None, None])[:2]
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
    minute3, problem = minute3_decision(capture, number(any_strike), opened)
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
                price = a if direction == "yes" else round(1 - b, 6)
                size = minute3["yes_ask_size"] if direction == "yes" else minute3["yes_bid_size"]
                if size is None or size < 1:
                    reason = "insufficient_displayed_size"
                elif price > cap + 1e-9:
                    reason = "above_cap"
        result["strategies"][name] = {
            "direction": direction, "observed_ask": price, "displayed_size": size,
            "simulated_entry": price if direction and reason is None else None, "skip_reason": reason}
    return result


def summarize(rows, started_at, experiment=EXPERIMENT):
    output = {"experiment": experiment, "started_at": started_at.isoformat(),
              "observed_markets": len(rows), "strategies": {}, "days_utc": {}}
    output["strategies"] = strategy_summary(rows)
    for day in sorted({payload["open_time"][:10] for payload, _ in rows}):
        subset = [(payload, result) for payload, result in rows if payload["open_time"][:10] == day]
        output["days_utc"][day] = {"observed_markets": len(subset),
                                    "strategies": strategy_summary(subset)}
    return output


def strategy_summary(rows):
    output = {}
    # Older experiments lack newer arms; report only arms they actually recorded.
    names = [name for name in STRATEGIES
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
            "signals": signals, "signal_coverage": signals / len(rows) if rows else None,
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
            f"PAPER {name}: signals={m['signals']} coverage={pct(m['signal_coverage'])} "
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


def collect(conn, fetch_candles=coinbase_candles, now=None):
    observations = []
    now_ts = int(now if now is not None else time.time())
    with conn, conn.cursor() as cur:
        cur.execute(MARKETS_SQL, (EXPERIMENT, EXPERIMENT))
        rows = cur.fetchall()
        for row in rows:
            opened_ts = int(row[1].timestamp())
            if row[-1] is None and now_ts < opened_ts + MINUTE3_WINDOW_END:
                continue  # the +180s capture may still be written
            vol = None
            if not in_blackout(now_ts):
                try:
                    vol = volatility(fetch_candles(opened_ts), opened_ts)
                except Exception as exc:  # public endpoint; retry on a later cycle
                    logging.warning("PAPER VOLATILITY unavailable for %s: %s", row[0], exc)
            if vol is None and now_ts < opened_ts + VOLATILITY_DEADLINE:
                continue  # Observations are immutable, so wait rather than record a gap.
            data = observation(row, vol)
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
            logging.info("PAPER START experiment=%s prospective_start=%s; no orders", EXPERIMENT, start)
        if args.report:
            print(json.dumps(report(conn, args.experiment), indent=2), flush=True)
            return
        interval = int(os.getenv("PAPER_SUMMARY_SECONDS", "3600"))
        last, last_logged = None, None
        next_collect, captured = 0.0, set()
        while True:
            now = time.time()
            opened = int(now) // 900 * 900
            if (not args.once and opened not in captured
                    and MINUTE3_AT <= now - opened < MINUTE3_WINDOW_END):
                try:
                    if capture_minute3(conn, opened):
                        captured.add(opened)
                except Exception as exc:  # retried until the window closes
                    logging.warning("PAPER MINUTE3 CAPTURE failed: %s", exc)
            if now >= next_collect:
                collect(conn)
                lines = report_lines(report(conn))
                # Changed summaries are logged at most once per interval to fit Railway log exports.
                if lines != last and (last_logged is None or args.once
                                      or time.monotonic()-last_logged >= interval):
                    for line in lines:
                        logging.info("%s", line)
                    last, last_logged = lines, time.monotonic()
                next_collect = time.time() + 120
            if args.once:
                break
            capture_at = opened + MINUTE3_AT
            if opened in captured or time.time() >= opened + MINUTE3_WINDOW_END:
                capture_at += 900
            elif time.time() >= capture_at:
                capture_at = time.time() + 1  # retry inside the window
            time.sleep(max(.2, min(next_collect, capture_at) - time.time()))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
