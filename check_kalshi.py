"""Kalshi connection check for the KXBTC15M bot.

    python check_kalshi.py                        read-only: clock, login, balance, open market; sends no order
    python check_kalshi.py --place-test-orders    also rests, confirms and cancels a 1 cent YES bid and a 1 cent NO bid
    python check_kalshi.py --place-test-orders --test-preopen    ... plus one on the next, not yet open, market

KALSHI_ENV=demo checks the demo exchange. Run it from Railway, whose clock is right, not from a PC whose clock
drifts: Kalshi rejects requests signed more than 30 s off. Do not run it while the bot is trading live.
The credentials come only from KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY and are never printed.
Exit status: 0 all checks passed, 1 a check failed (including a test order that filled: you then hold a position),
2 a test order may still be resting (cancel it by hand).
"""
import argparse
import json
import sys
import textwrap
import time
from datetime import datetime, timezone
from decimal import Decimal

import kalshi_client as kc
import risk

TEST_CENTS = 1
TEST_TTL_S = 180             # every test order also expires on its own, even if this script dies
MIN_SECONDS_TO_CLOSE = 90    # the order test needs about this long
PREOPEN_MIN_S = 25           # the pre-open test needs this long before the next market opens
READBACK_TRIES = 8           # Kalshi's order reads can lag a moment behind its writes
READBACK_PAUSE_S = 0.8
MIN_SHARD_DOLLARS = Decimal("0.02")
CONFIRM = {"prod": "PLACE-PROD", "demo": "PLACE-DEMO"}
AUTH_HINTS = (     # Kalshi's 401 and 403 causes
    ("subaccount_is_restricted_by_API_key", "this key is locked to one subaccount: unset KALSHI_SUBACCOUNT, or set "
                                            "it to the subaccount the key is locked to"),
    ("INCORRECT_API_KEY_SIGNATURE", "the private key does not match the key id, or its line breaks were damaged"),
    ("NOT_FOUND", "Kalshi does not know this key here: wrong KALSHI_ENV (prod and demo keys are separate) "
                  "or the key was deleted"),
    ("PERMISSION_DENIED", "the key is not allowed from this address (IP allowlist) or lacks a permission"),
    ("INVALID_PARAMETER", "a signature header was malformed; check KALSHI_API_KEY_ID for stray characters"),
    ("insufficient_scope", "the key needs both read and write permission; create a new key with both"),
)
ORDER_HINTS = (
    ("insufficient_shard_balance", "no money on this exchange shard; move funds to the Crypto & Commodities "
                                   "shard in Kalshi"),
    ("insufficient_balance", "not enough balance for even a 1 cent order; if the money is in a subaccount, set "
                            "KALSHI_SUBACCOUNT to its number"),
)


def explain(exc):
    """' (hint)' for a Kalshi error that has a known cause, else ''. Key hints apply only to 401 and 403, so a
    404 market_not_found is never blamed on the key."""
    text = " ".join(str(getattr(exc, name, "")) for name in ("code", "message", "details")).lower()
    hints = (AUTH_HINTS if getattr(exc, "status", None) in (401, 403) else ()) + ORDER_HINTS
    for needle, hint in hints:
        if needle.lower() in text:
            return " (%s)" % hint
    return ""


def money(value):
    return "$" + format(value, ".2f")


def fill_count(order):
    """An order's fill_count_fp as a Decimal, or None when it is missing or not a number."""
    value = (order or {}).get("fill_count_fp")
    if value in (None, ""):
        return None
    try:
        return kc.dec(value)
    except ValueError:
        return None


def market_close_ts(market):
    """Unix seconds of a market's close_time, or None when it is missing or unreadable."""
    try:
        dt = datetime.fromisoformat(str((market or {}).get("close_time")).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def default_client(settings):
    return kc.KalshiClient.from_env(env=settings.env, exchange_index=settings.exchange_index, require_key=False,
                                    subaccount=settings.subaccount, max_skew_s=settings.max_clock_skew_s)


def _print(text):
    print(text, flush=True)


class Check:
    def __init__(self, args, settings, client, *, out=_print, input_fn=input, clock=time.time, sleep=time.sleep):
        self.args, self.s, self.c = args, settings, client
        self.out, self.input_fn, self.clock, self.sleep = out, input_fn, clock, sleep
        self.counts = {"OK": 0, "WARN": 0, "FAIL": 0}
        self.entries = []          # every test order this run may have created
        self.run_ts = int(clock())
        self.shard_dollars = None

    def say(self, tag, text):
        if tag in self.counts:
            self.counts[tag] += 1
        self.out("[%s] %s" % (tag.center(4), text))

    # ---- run

    def run(self):
        s, c = self.s, self.c
        mode = "PLACE TEST ORDERS (asks for confirmation)" if self.args.place_test_orders else "READ-ONLY, no order is sent"
        self.out("Kalshi check | env=%s | exchange_index=%s | key id %s%s | %s"
                 % (s.env, s.exchange_index, c.key_id_masked, " (%s)" % c.key_type if c.has_key else "", mode))
        self.out(textwrap.fill("rules: " + " ".join("%s=%s" % kv for kv in s.describe().items()), 100,
                               subsequent_indent="       "))
        if s.live and self.args.place_test_orders:
            self.say("WARN", "LIVE=1 is set here: do not run the order test while the bot is trading")
        try:
            self.steps()
        except kc.KalshiError as exc:
            self.say("FAIL", "%s%s" % (exc, explain(exc)))
        except KeyboardInterrupt:
            self.say("FAIL", "interrupted")
        except Exception as exc:  # whatever happened, still cancel below and report honestly
            self.say("FAIL", "unexpected %s: %s" % (type(exc).__name__, exc))
        finally:
            self.cleanup_all()
        return self.finish()

    def steps(self):
        if not self.clock_ok():
            return
        self.exchange()
        logged_in = self.account() if self.c.has_key else self.no_key()
        market = self.market()
        self.preview(market)
        if self.args.place_test_orders:
            if logged_in:
                self.place(market)
            else:
                self.say("FAIL", "not logged in, so no order was sent")

    def no_key(self):
        self.say("WARN", "KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY are not set: login, balance and orders were not "
                 "checked, only the public parts")
        return False

    def finish(self):
        stray = [e for e in self.entries if not e["done"]]
        held = [e for e in self.entries if e["held"]]
        self.out("")
        if held:
            self.out("POSITION HELD: a test order was filled, so you now own contracts you did not mean to buy "
                     "(1 cent each at most):")
            for e in held:
                self.out("  %s | %s | client_order_id %s | filled %s" % (e["ticker"], e["label"], e["cid"], e["held"]))
            self.out("  Look at Kalshi (Portfolio, Positions). It settles with the market like any other position.")
        if stray:
            self.out("!!! A TEST ORDER MAY STILL BE RESTING. Cancel it by hand in Kalshi (Portfolio, Orders):")
            for e in stray:
                self.out("!!!   %s | client_order_id %s | order_id %s" % (e["ticker"], e["cid"], e["order_id"] or "unknown"))
            self.out("!!! It also expires by itself within %d seconds of being placed." % TEST_TTL_S)
            return 2
        self.out("Result: %(OK)d ok, %(WARN)d warnings, %(FAIL)d failures." % self.counts)
        if not self.args.place_test_orders:
            self.out("Only read-only requests were sent. To test order placement: python check_kalshi.py --place-test-orders")
        return 1 if self.counts["FAIL"] else 0

    # ---- read-only checks

    def clock_ok(self):
        limit = self.s.max_clock_skew_s
        try:
            skew = self.c.measure_clock()
        except kc.KalshiError as exc:
            self.say("FAIL", "cannot measure the clock offset: %s" % exc)
            return False
        if abs(skew) > limit:
            self.say("FAIL", "clock offset %+.1f s (limit %.0f s): %s" % (skew, limit, kc.skew_message(skew)))
            return False
        if abs(skew) > 3:
            self.say("WARN", "clock offset %+.1f s (local minus Kalshi); Kalshi allows 30 s" % skew)
        else:
            self.say("OK", "clock offset %+.1f s (local minus Kalshi; Kalshi allows 30 s)" % skew)
        return True

    def exchange(self):
        try:
            status = self.c.exchange_status()
        except kc.KalshiError as exc:
            self.say("WARN", "exchange status unavailable: %s" % exc)
            return
        index = self.s.exchange_index
        shard = next((x for x in status.get("exchange_index_statuses") or [] if x.get("exchange_index") == index), None)
        if shard is None:
            self.say("WARN", "exchange status does not list shard %s" % index)
        elif shard.get("exchange_active") and shard.get("trading_active"):
            self.say("OK", "shard %s (%s) is active and trading" % (index, shard.get("description")))
        else:
            self.say("WARN", "shard %s (%s): exchange_active=%s trading_active=%s" % (
                index, shard.get("description"), shard.get("exchange_active"), shard.get("trading_active")))

    def account(self):
        s, c = self.s, self.c
        try:
            total = c.get_balance()
            shard = c.get_balance(s.exchange_index)
        except kc.KalshiError as exc:
            self.say("FAIL", "login or balance failed: %s%s" % (exc, explain(exc)))
            return False
        self.shard_dollars = shard["dollars"]
        self.say("OK", "logged in; balance %s in total, %s on shard %s" % (money(total["dollars"]),
                                                                          money(shard["dollars"]), s.exchange_index))
        if total["breakdown"]:
            self.out("       by shard: " + ", ".join("%s %s" % (k, money(v)) for k, v in sorted(total["breakdown"].items())))
        if shard["dollars"] <= 0:
            self.say("WARN", "shard %s has no money: KXBTC15M orders fail with insufficient_shard_balance until funds "
                     "are moved to the Crypto & Commodities shard in Kalshi" % s.exchange_index)
        self.probe("resting orders", lambda: c.list_orders(status="resting"),
                   lambda r: ("%d resting order(s) already on the account: %s" % (len(r), ", ".join(
                       str(o.get("ticker")) for o in r[:5])), "WARN") if r else ("no resting orders on the account", "OK"))
        self.probe("fills", lambda: c.list_fills(min_ts=int(self.clock() - 86400)),
                   lambda r: ("%d fill(s) in the last 24 h" % len(r), "OK"))
        self.probe("positions", c.list_positions, lambda r: ("%d market(s) with an open position" % len(r), "OK"))
        return True

    def probe(self, name, call, describe):
        try:
            result = call()
        except kc.KalshiError as exc:
            self.say("FAIL", "could not read %s: %s%s" % (name, exc, explain(exc)))
            return
        text, tag = describe(result)
        self.say(tag, text)

    def market(self):
        s, c = self.s, self.c
        try:
            markets = sorted(c.list_markets(status="open"), key=lambda m: m.get("close_time") or "")
        except kc.KalshiError as exc:
            self.say("FAIL", "cannot list open %s markets: %s" % (kc.SERIES, exc))
            return None
        if not markets:
            self.say("WARN", "no %s market is open right now, so the order test cannot run (a new one opens every "
                     "15 minutes)" % kc.SERIES)
            return None
        m = markets[0]
        closes = market_close_ts(m)
        left = "?" if closes is None else "%d" % (closes - self.clock())
        self.say("OK", "open market %s: status %s, closes %s (in %s s), strike %s %s, settles %s s after close" % (
            m.get("ticker"), m.get("status"), m.get("close_time"), left, m.get("floor_strike"), m.get("strike_type"),
            m.get("settlement_timer_seconds")))
        if m.get("exchange_index") != s.exchange_index:
            self.say("FAIL", "this market is on exchange_index %s but KALSHI_EXCHANGE_INDEX is %s, so orders would "
                     "go to the wrong shard" % (m.get("exchange_index"), s.exchange_index))
            return None
        try:
            bid, ask = kc.best_quotes(c.get_orderbook(m["ticker"]))
        except kc.KalshiError as exc:
            self.say("WARN", "orderbook unavailable: %s" % exc)
        else:
            self.say("OK", "orderbook: best YES bid %s, best YES ask %s (cents)" % (bid, ask))
        return m

    # ---- what the order test sends

    def order_args(self, ticker, outcome, tag, closes):
        cid = "chk:%d:%s" % (self.run_ts, tag)
        expiration = int(min(self.clock() + TEST_TTL_S, closes - 15))
        body = kc.order_body(ticker, outcome, TEST_CENTS, 1, cid, exchange_index=self.c.exchange_index,
                             expiration_ts=expiration, subaccount=self.c.subaccount)
        return cid, expiration, body

    def preview(self, market):
        ticker = market["ticker"] if market else kc.SERIES + "-<the open market>"
        closes = market_close_ts(market) if market else None
        if closes is None:
            closes = self.clock() + 600
        read, write = kc.HOSTS[self.s.env]["read"], kc.HOSTS[self.s.env]["write"]
        verb = "sends" if self.args.place_test_orders else "would send"
        self.out("")
        self.out("Orders this check %s (a 1 cent bid is at most 1 cent at risk each; both are cancelled):" % verb)
        for n, outcome in enumerate(("yes", "no"), 1):
            _, _, body = self.order_args(ticker, outcome, outcome, closes)
            note = ("buys YES at 1 cent: side bid, price 0.0100" if outcome == "yes" else
                    "buys NO at 1 cent: a NO bid is a YES ask at 99 cents, so side ask, price 0.9900")
            self.out(" %d. %s test (%s)" % (n, outcome.upper(), note))
            self.out("    POST %s/portfolio/events/orders" % write)
            self.out("    headers KALSHI-ACCESS-KEY=%s KALSHI-ACCESS-TIMESTAMP=<now in ms> KALSHI-ACCESS-SIGNATURE=<redacted>"
                     % (self.c.key_id_masked if self.c.has_key else "<your key id>"))
            self.out("    body " + json.dumps(body))
            self.out("    then GET %s/portfolio/orders/<order_id>: expect status resting, same side and price" % read)
            self.out("    then DELETE %s/portfolio/events/orders/<order_id>?market_ticker=%s, and read it back: expect "
                     "status canceled and fill_count_fp 0 (a fill stops the check)" % (write, ticker))
        if self.args.test_preopen:
            self.out(" 3. pre-open test: the same 1 cent YES bid on the next market while it is not yet open")
        self.out("")

    # ---- the order test

    def place(self, market):
        if market is None:
            self.say("FAIL", "no usable open market, so no order was sent")
            return
        if self.shard_dollars is not None and self.shard_dollars < MIN_SHARD_DOLLARS:
            self.say("FAIL", "shard %s has %s, not enough for the test orders; no order was sent"
                     % (self.s.exchange_index, money(self.shard_dollars)))
            return
        closes = market_close_ts(market)
        left = None if closes is None else closes - self.clock()
        if left is None or left < MIN_SECONDS_TO_CLOSE:
            self.say("FAIL", "the open market closes in %s s; the test needs %d s. Run again right after the next "
                     "market opens; no order was sent" % ("an unknown time" if left is None else "%d" % left,
                                                         MIN_SECONDS_TO_CLOSE))
            return
        if not self.confirm(market):
            self.say("FAIL", "no confirmation, so no order was sent")
            return
        for outcome in ("yes", "no"):
            if not self.leg(market["ticker"], outcome, outcome, closes):
                self.say("INFO", "stopping after the %s test; no further order is sent" % outcome.upper())
                return
        if self.args.test_preopen:
            self.preopen(closes)

    def confirm(self, market):
        phrase = CONFIRM[self.s.env]
        self.out("About to send REAL orders to Kalshi (%s): a 1 cent YES bid and a 1 cent NO bid, 1 contract each, "
                 "on %s." % (self.s.env, market["ticker"]))
        self.out("Each is confirmed resting, cancelled and the cancel confirmed. At most 2 cents is at risk, and each "
                 "also expires by itself after %d s." % TEST_TTL_S)
        if self.args.confirm is not None:
            answer = self.args.confirm
        else:
            try:
                answer = self.input_fn("Type %s to continue: " % phrase)
            except EOFError:
                answer = ""
        return answer.strip() == phrase

    def leg(self, ticker, outcome, tag, closes, *, strict=True, label=None):
        """Rest, read back, cancel and confirm the cancel of one 1 cent bid. True when every step held."""
        label = label or "%s 1c bid" % outcome.upper()
        cid, expiration, _ = self.order_args(ticker, outcome, tag, closes)
        entry = {"ticker": ticker, "cid": cid, "order_id": None, "done": False, "error": None, "label": label,
                 "held": None}
        self.entries.append(entry)
        if not self.submit(entry, outcome, expiration, label, strict):
            return False
        good = self.verify(entry, outcome, label, strict)
        return self.cancel(entry, label) and good

    def submit(self, entry, outcome, expiration, label, strict):
        """Send the create call once. True once the order is known to exist."""
        try:
            resp = self.c.create_order(entry["ticker"], outcome, TEST_CENTS, 1, entry["cid"], expiration_ts=expiration)
        except (kc.KalshiAPIError, kc.ClockSkewError) as exc:
            entry["done"] = True   # a definite refusal: nothing rests
            entry["error"] = "%s %s" % (getattr(exc, "code", None) or getattr(exc, "status", ""),
                                        getattr(exc, "message", exc))
            self.say("FAIL" if strict else "INFO", "%s was refused: %s%s" % (label, entry["error"], explain(exc)))
            return False
        except kc.KalshiOutcomeUnknown as exc:
            self.say("WARN", "%s: no usable reply (%s); looking for the order by client_order_id" % (label, exc))
            order = self.find(entry)
            if order is None:
                self.say("FAIL", "%s: cannot tell whether the order exists" % label)
                return False
            entry["order_id"] = order.get("order_id")
            return bool(entry["order_id"])
        entry["order_id"] = resp.get("order_id")
        if not entry["order_id"]:
            self.say("FAIL", "%s was accepted but the reply has no order_id" % label)
            return False
        fill, remaining = kc.dec(resp.get("fill_count")), kc.dec(resp.get("remaining_count"))
        if resp.get("client_order_id") not in (None, "", entry["cid"]):
            self.say("FAIL", "%s: Kalshi echoed client_order_id %r, expected %r" % (label, resp.get("client_order_id"), entry["cid"]))
        if (fill, remaining) == (0, 1):
            self.say("OK", "%s accepted: order_id %s, fill_count 0, remaining_count 1" % (label, entry["order_id"]))
        elif strict:
            self.say("FAIL", "%s accepted but fill_count=%s remaining_count=%s (expected 0 and 1)" % (label, fill, remaining))
        else:
            self.say("INFO", "%s ACCEPTED, fill_count=%s remaining_count=%s" % (label, fill, remaining))
        return True

    def verify(self, entry, outcome, label, strict):
        order = self.read_until(entry, lambda o: o.get("status") == "resting")
        if order is None:
            self.say("FAIL", "%s: the order cannot be read back" % label)
            return False
        if not strict:
            self.say("INFO", "%s read back: status %s" % (label, order.get("status")))
            return True
        problem = kc.order_problem(order, entry["ticker"], outcome, TEST_CENTS, 1)
        if problem:
            self.say("FAIL", "%s read back WRONG: %s" % (label, problem))
            return False
        if order.get("status") != "resting":
            self.say("FAIL", "%s read back with status %r, expected resting" % (label, order.get("status")))
            return False
        self.say("OK", "%s read back: resting, %s, yes price %s, no price %s, size %s" % (
            label, order.get("book_side"), order.get("yes_price_dollars"), order.get("no_price_dollars"),
            order.get("initial_count_fp")))
        return True

    def cancel(self, entry, label):
        try:
            resp = self.c.cancel_order(entry["order_id"], entry["ticker"])
        except kc.KalshiAPIError as exc:
            if exc.status != 404:
                self.say("FAIL", "%s: cancel failed: %s%s" % (label, exc, explain(exc)))
                return False
            self.say("WARN", "%s: cancel returned 404 (already filled, expired or cancelled); checking" % label)
        except kc.KalshiOutcomeUnknown as exc:
            self.say("WARN", "%s: cancel got no usable reply (%s); checking the order" % (label, exc))
        else:
            self.say("OK", "%s cancel accepted: reduced_by %s" % (label, kc.dec(resp.get("reduced_by"))))
        order = self.read_until(entry, lambda o: o.get("status") in ("canceled", "executed"))
        state = None if order is None else order.get("status")
        if state not in ("canceled", "executed"):
            self.say("FAIL", "%s: cancel not confirmed (status %s)" % (label, state))
            return False
        entry["done"] = True    # nothing rests any more; whether it filled first is judged next
        if self.filled(entry, order):
            return False
        self.say("OK", "%s cancel confirmed: status canceled, fill_count_fp %s" % (label, fill_count(order)))
        return True

    def filled(self, entry, order):
        """True, after a FAIL line, when a test order that no longer rests was filled (a position exists) or when its
        fill count cannot be read, so a fill cannot be ruled out. The check then sends no further order."""
        count = fill_count(order)
        if order.get("status") == "executed" or (count is not None and count > 0):
            entry["held"] = "%s contract(s)" % count if count else "an unknown number of contracts"
            self.say("FAIL", "%s was FILLED, so a position exists: %s on %s (status %s, fill_count_fp %s). Look at your "
                     "Kalshi portfolio" % (entry["label"], entry["held"], entry["ticker"], order.get("status"),
                                           order.get("fill_count_fp")))
            return True
        if count is None:
            self.say("FAIL", "%s: the cancelled order has no readable fill_count_fp (%r), so a fill cannot be ruled "
                     "out: look at your Kalshi portfolio" % (entry["label"], order.get("fill_count_fp")))
            return True
        return False

    def preopen(self, closes):
        if closes - self.clock() < PREOPEN_MIN_S:
            self.say("INFO", "pre-open test skipped: the next market opens in under %d s, too close to tell "
                     "before from after" % PREOPEN_MIN_S)
            return
        try:
            later = self.c.markets_closing_between(closes + 1, closes + 1200)
        except kc.KalshiError as exc:
            self.say("WARN", "cannot list the next market: %s" % exc)
            return
        if not later:
            self.say("INFO", "pre-open test skipped: the next market is not listed yet")
            return
        nxt = later[0]
        if nxt.get("status") != "initialized":
            self.say("INFO", "pre-open test skipped: %s is %s, not initialized" % (nxt.get("ticker"), nxt.get("status")))
            return
        label = "pre-open YES 1c bid on %s" % nxt["ticker"]
        self.leg(nxt["ticker"], "yes", "pre", market_close_ts(nxt) or closes + 900, strict=False, label=label)
        entry = self.entries[-1]
        if entry["order_id"]:
            self.say("INFO", "RESULT: Kalshi ACCEPTS an order on a market that is not yet open")
        elif entry["done"]:
            self.say("INFO", "RESULT: Kalshi REFUSES orders on a market that is not yet open (%s); the bot must "
                     "wait for the market to open" % entry["error"])

    # ---- reads with retry, and cleanup

    def read_until(self, entry, done):
        """get_order until done(order); order reads lag, so a 404 or an old state is retried. Last order read."""
        last = None
        for attempt in range(READBACK_TRIES):
            if attempt:
                self.sleep(READBACK_PAUSE_S)
            try:
                last = self.c.get_order(entry["order_id"])
            except kc.KalshiAPIError as exc:
                if exc.status != 404:
                    raise
                continue
            if done(last):
                break
        return last

    def find(self, entry):
        for attempt in range(READBACK_TRIES):
            if attempt:
                self.sleep(READBACK_PAUSE_S)
            try:
                order = self.c.find_order(entry["ticker"], entry["cid"])
            except kc.KalshiError:
                continue
            if order:
                return order
        return None

    def cleanup_all(self):
        """Runs in a finally block: cancel any test order that may still rest, however the run ended."""
        for entry in self.entries:
            if entry["done"]:
                continue
            try:
                self.cleanup(entry)
            except Exception as exc:
                self.say("WARN", "cleanup of %s failed: %s: %s" % (entry["cid"], type(exc).__name__, exc))

    def cleanup(self, entry):
        if entry["order_id"] is None:
            order = self.find(entry)
            if order is None:
                return
            entry["order_id"] = order.get("order_id")
        self.say("INFO", "cleanup: cancelling test order %s" % entry["cid"])
        try:
            self.c.cancel_order(entry["order_id"], entry["ticker"])
        except kc.KalshiAPIError as exc:
            if exc.status != 404:
                self.say("WARN", "cleanup cancel failed: %s" % exc)
        except kc.KalshiOutcomeUnknown as exc:
            self.say("WARN", "cleanup cancel got no usable reply: %s" % exc)
        order = self.read_until(entry, lambda o: o.get("status") in ("canceled", "executed"))
        if order is not None and order.get("status") in ("canceled", "executed"):
            entry["done"] = True
            self.filled(entry, order)


def build_parser():
    parser = argparse.ArgumentParser(description="Check the Kalshi connection for the KXBTC15M bot.",
                                     epilog="Set KALSHI_ENV=demo to check the demo exchange.")
    parser.add_argument("--place-test-orders", action="store_true",
                        help="really rest, confirm and cancel a 1 cent YES bid and a 1 cent NO bid "
                             "(asks for a typed confirmation; at most 2 cents at risk)")
    parser.add_argument("--test-preopen", action="store_true",
                        help="with --place-test-orders: also try a 1 cent YES bid on the next market while it is "
                             "not yet open")
    parser.add_argument("--confirm", metavar="PHRASE",
                        help="give the confirmation phrase (PLACE-PROD, or PLACE-DEMO with KALSHI_ENV=demo) here "
                             "instead of typing it, for a shell that cannot read keyboard input")
    return parser


def main(argv=None, *, client_factory=None, input_fn=input, out=_print, clock=time.time, sleep=time.sleep,
         environ=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.test_preopen and not args.place_test_orders:
        parser.error("--test-preopen needs --place-test-orders")
    try:
        settings = risk.Settings.from_env(environ)
    except ValueError as exc:
        out("[FAIL] invalid setting: %s" % exc)
        return 1
    try:
        client = (client_factory or default_client)(settings)
    except kc.KalshiError as exc:
        out("[FAIL] cannot start the Kalshi client: %s" % exc)
        out("       Set KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY (the key as PEM text) as environment variables.")
        return 1
    return Check(args, settings, client, out=out, input_fn=input_fn, clock=clock, sleep=sleep).run()


if __name__ == "__main__":
    sys.exit(main())
