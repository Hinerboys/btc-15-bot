"""check_kalshi.main run end to end: the real KalshiClient against the in-memory fake exchange."""
import ast
import json
import socket
from decimal import Decimal
from pathlib import Path

import pytest
import requests

import check_kalshi as ck
import kalshi_client as kc
import risk
from fake_exchange import KEY_ID, NEXT_TICKER, T0, TICKER, FakeExchange, Probe, ed_key, pem, rsa_key

D = Decimal
CREATE = "/portfolio/events/orders"
RUN_TS = int(T0 + 100)     # the check stamps its client_order_ids with the clock at the start of the run


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the check must only talk to the fake exchange")
    monkeypatch.setattr(requests.Session, "request", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


class Run:
    """One run of check_kalshi.main against a fake exchange. Extra keyword arguments set attributes on the fake."""

    def __init__(self, env="prod", *, key=None, client_key=None, client_key_id=KEY_ID, keyed=True,
                 now=T0 + 100, offset=0.0, subaccount=None, **attrs):
        key = key if key is not None else ed_key()
        self.env = env
        self.ex = FakeExchange(env=env, key=key, now=now)
        self.ex.local_offset = offset
        for name, value in attrs.items():
            setattr(self.ex, name, value)
        self.probe = Probe(self.ex)
        id_, signer = (client_key_id, client_key if client_key is not None else key) if keyed else (None, None)
        self.client = kc.KalshiClient(id_, signer, env=env, session=self.probe, clock=self.ex.clock,
                                      sleep=self.ex.sleep, subaccount=subaccount)
        self.lines, self.prompts, self.code = [], [], None

    def go(self, *argv, answer="PLACE-PROD", environ=None):
        def ask(prompt):
            self.prompts.append(prompt)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        settings = dict({"KALSHI_ENV": self.env}, **(environ or {}))
        self.code = ck.main(list(argv), client_factory=lambda s: self.client, input_fn=ask, out=self.lines.append,
                            clock=self.ex.clock, sleep=self.ex.sleep, environ=settings)
        return self

    @property
    def text(self):
        return "\n".join(self.lines)

    def tagged(self, tag):
        return [line for line in self.lines if line.startswith("[%s]" % tag.center(4))]

    def sent(self):
        """The create-order bodies Kalshi received."""
        return [r.body for r in self.ex.creates()]

    def shown(self):
        """The create-order bodies the check printed in its preview."""
        return [json.loads(line.split("body ", 1)[1]) for line in self.lines if line.strip().startswith("body ")]


def check_body(body, ticker, side, price, tag):
    """The exact order body: YES-leg side and price, a whole-contract count, post-only, shard 2, expiry set."""
    body = dict(body)
    expiry = body.pop("expiration_time")
    assert type(expiry) is int and T0 + 100 + 180 <= expiry <= T0 + 100 + 180 + 30
    assert body == {"ticker": ticker, "client_order_id": "chk:%d:%s" % (RUN_TS, tag), "side": side, "count": "1.00",
                    "price": price, "time_in_force": "good_till_canceled",
                    "self_trade_prevention_type": "taker_at_cross", "post_only": True, "exchange_index": 2}
    assert body["post_only"] is True and type(body["exchange_index"]) is int


def without_expiry(body):
    return {k: v for k, v in body.items() if k != "expiration_time"}


# ---- the read-only check ---------------------------------------------------------------------------------

def test_a_dry_run_reads_but_sends_no_order_and_previews_the_exact_requests():
    run = Run().go()
    assert run.code == 0, run.text
    assert run.ex.writes == [] and run.prompts == []
    assert all(r.method == "GET" for r in run.ex.log)
    text = run.text
    for expected in ("READ-ONLY, no order is sent", "(ed25519)", "Orders this check would send",
                     "POST https://external-api.kalshi.com/trade-api/v2/portfolio/events/orders",
                     "KALSHI-ACCESS-KEY=test...6789", "KALSHI-ACCESS-SIGNATURE=<redacted>",
                     "GET https://external-api-read.kalshi.com/trade-api/v2/portfolio/orders/<order_id>",
                     "DELETE https://external-api.kalshi.com/trade-api/v2/portfolio/events/orders/<order_id>"
                     "?market_ticker=" + TICKER,
                     "Only read-only requests were sent"):
        assert expected in text
    yes, no = run.shown()
    check_body(yes, TICKER, "bid", "0.0100", "yes")
    check_body(no, TICKER, "ask", "0.9900", "no")


def test_the_read_only_steps_report_clock_shard_balance_orders_and_the_open_market():
    run = Run().go()
    assert run.tagged("FAIL") == [] and run.tagged("WARN") == []
    for expected in ("clock offset +0.0 s (local minus Kalshi; Kalshi allows 30 s)",
                     "shard 2 (Crypto & Commodities) is active and trading",
                     "logged in; balance $20.00 in total, $20.00 on shard 2",
                     "by shard: 0 $0.00, 2 $20.00",
                     "no resting orders on the account", "0 fill(s) in the last 24 h",
                     "0 market(s) with an open position",
                     "open market " + TICKER + ": status active", "strike 87000.5 greater_or_equal",
                     "orderbook: best YES bid 47, best YES ask 49 (cents)",
                     "Result: 8 ok, 0 warnings, 0 failures."):
        assert expected in run.text


def test_the_output_is_plain_ascii():
    assert all(ord(ch) < 128 for ch in Run().go("--place-test-orders").text)


def test_secrets_never_appear_in_the_output():
    run = Run().go("--place-test-orders")
    signatures = {r.headers["KALSHI-ACCESS-SIGNATURE"] for r in run.ex.log if "KALSHI-ACCESS-SIGNATURE" in r.headers}
    pem_body = [line for line in pem(ed_key()).splitlines() if line and not line.startswith("-----")]
    assert signatures and pem_body
    assert KEY_ID not in run.text and kc.mask_key_id(KEY_ID) in run.text
    for secret in list(signatures) + pem_body:
        assert secret not in run.text


# ---- no key, clock, login ------------------------------------------------------------------------------------

def test_without_a_key_only_public_requests_are_made():
    run = Run(keyed=False).go()
    assert run.code == 0, run.text
    assert "KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY are not set" in run.text
    assert "key id (not set)" in run.text and "KALSHI-ACCESS-KEY=<your key id>" in run.text
    assert run.ex.log and all("KALSHI-ACCESS-KEY" not in r.headers for r in run.ex.log)
    assert all(r.method == "GET" and r.endpoint.startswith(("/exchange/", "/markets")) for r in run.ex.log)
    assert "open market " + TICKER in run.text


def test_without_a_key_the_order_test_refuses_to_run():
    run = Run(keyed=False).go("--place-test-orders")
    assert run.code == 1
    assert "not logged in, so no order was sent" in run.text
    assert run.ex.writes == [] and run.prompts == []


@pytest.mark.parametrize("offset, shown", [(-44.0, "-44.0"), (44.0, "+44.0"), (-12.0, "-12.0")])
def test_a_clock_kalshi_would_reject_stops_the_check_before_any_signed_call(offset, shown):
    run = Run(offset=offset).go("--place-test-orders")
    assert run.code == 1
    assert "clock offset %s s" % shown in run.text
    assert "w32tm /resync" in run.text and "Railway" in run.text
    assert [(r.method, r.endpoint) for r in run.ex.log] == [("GET", "/exchange/status")]
    assert all("KALSHI-ACCESS-KEY" not in r.headers for r in run.ex.log) and run.prompts == []


def test_a_small_clock_offset_only_warns():
    run = Run(offset=-5.0).go("--place-test-orders")
    assert run.code == 0, run.text
    assert any("clock offset -5.0 s" in line for line in run.tagged("WARN"))
    assert len(run.ex.creates()) == 2


def test_a_wrong_private_key_fails_the_login_with_a_hint_and_sends_nothing():
    run = Run(client_key=rsa_key()).go("--place-test-orders")
    assert run.code == 1
    assert "login or balance failed" in run.text and "does not match the key id" in run.text
    assert "not logged in, so no order was sent" in run.text
    assert run.ex.writes == [] and run.prompts == []


def test_an_unknown_key_id_points_at_the_environment():
    run = Run(client_key_id="some-other-key-id").go()
    assert run.code == 1
    assert "login or balance failed" in run.text and "wrong KALSHI_ENV" in run.text


def test_a_market_on_another_shard_is_never_traded():
    run = Run()
    run.ex.markets[TICKER]["exchange_index"] = 0
    run.go("--place-test-orders")
    assert run.code == 1
    assert "exchange_index 0 but KALSHI_EXCHANGE_INDEX is 2" in run.text
    assert "no usable open market, so no order was sent" in run.text
    assert run.ex.writes == [] and run.prompts == []


def test_no_open_market_is_a_warning_for_a_dry_run_and_a_failure_for_the_order_test():
    run = Run()
    run.ex.markets.clear()
    assert run.go().code == 0
    assert "no KXBTC15M market is open right now" in run.text and "KXBTC15M-<the open market>" in run.text
    run = Run()
    run.ex.markets.clear()
    assert run.go("--place-test-orders").code == 1
    assert "no usable open market, so no order was sent" in run.text
    assert run.ex.writes == [] and run.prompts == []


def test_too_little_time_before_the_close_stops_the_order_test():
    run = Run(now=T0 + 840).go("--place-test-orders")
    assert run.code == 1
    assert "the test needs 90 s" in run.text
    assert run.ex.writes == [] and run.prompts == []


@pytest.mark.parametrize("funds", ["0", "0.01"])
def test_too_little_money_on_the_shard_stops_the_order_test(funds):
    run = Run()
    run.ex.balances[2] = D(funds)
    run.go("--place-test-orders")
    assert run.code == 1
    assert "not enough for the test orders; no order was sent" in run.text
    assert run.ex.writes == [] and run.prompts == []
    assert bool(run.tagged("WARN")) == (funds == "0")      # an empty shard also gets the how-to-fix warning


def test_two_cents_on_the_shard_is_enough():
    run = Run()
    run.ex.balances[2] = D("0.02")
    run.go("--place-test-orders")
    assert run.code == 0, run.text
    assert len(run.ex.creates()) == 2 and run.ex.balances[2] == D("0.02")


def test_money_on_the_wrong_shard_is_explained():
    run = Run()
    run.ex.balances.update({0: D(20), 2: D(0)})
    run.go("--place-test-orders")
    assert run.code == 1
    assert "logged in; balance $20.00 in total, $0.00 on shard 2" in run.text
    assert "until funds are moved to the Crypto & Commodities shard" in run.text
    assert run.ex.writes == []


def test_a_resting_order_that_is_not_ours_is_reported_and_left_alone():
    run = Run()
    run.client.create_order(TICKER, "yes", 1, 1, "someone-elses-order")
    run.ex.log.clear()
    run.go("--place-test-orders")
    assert run.code == 0, run.text
    assert any("1 resting order(s) already on the account: " + TICKER in line for line in run.tagged("WARN"))
    assert [o["client_order_id"] for o in run.ex.resting()] == ["someone-elses-order"]


# ---- the order test ----------------------------------------------------------------------------------------

def test_the_order_test_rests_reads_back_and_cancels_a_yes_then_a_no_bid():
    run = Run().go("--place-test-orders")
    assert run.code == 0, run.text
    assert run.prompts == ["Type PLACE-PROD to continue: "]
    creates = run.ex.creates()
    assert len(creates) == 2
    check_body(creates[0].body, TICKER, "bid", "0.0100", "yes")     # buy YES at 1 cent
    check_body(creates[1].body, TICKER, "ask", "0.9900", "no")      # buy NO at 1 cent = sell YES at 99 cents
    assert all(r.url == "https://external-api.kalshi.com/trade-api/v2" + CREATE for r in creates)
    # one order at a time: each is cancelled before the next is placed
    assert [(r.method, r.endpoint) for r in run.ex.writes] == [
        ("POST", CREATE), ("DELETE", CREATE + "/order-1"), ("POST", CREATE), ("DELETE", CREATE + "/order-2")]
    assert [r.params for r in run.ex.calls("DELETE")] == [{"market_ticker": TICKER}] * 2
    assert run.ex.resting() == [] and [o["status"] for o in run.ex.orders.values()] == ["canceled", "canceled"]
    assert run.ex.fills == [] and run.ex.balances[2] == D(20)
    for expected in (
            "YES 1c bid accepted: order_id order-1, fill_count 0, remaining_count 1",
            "YES 1c bid read back: resting, bid, yes price 0.0100, no price 0.9900, size 1.00",
            "YES 1c bid cancel confirmed: status canceled",
            "NO 1c bid accepted: order_id order-2, fill_count 0, remaining_count 1",
            "NO 1c bid read back: resting, ask, yes price 0.9900, no price 0.0100, size 1.00",
            "NO 1c bid cancel confirmed: status canceled",
            "Result: ", "0 failures."):
        assert expected in run.text
    assert "!!!" not in run.text and "Only read-only" not in run.text


def test_the_preview_is_what_is_really_sent():
    run = Run().go("--place-test-orders")
    assert "Orders this check sends" in run.text
    shown, sent = run.shown(), run.sent()
    assert len(shown) == len(sent) == 2
    assert [without_expiry(b) for b in shown] == [without_expiry(b) for b in sent]


def test_the_order_test_works_with_an_rsa_key():
    run = Run(key=rsa_key()).go("--place-test-orders")
    assert run.code == 0, run.text
    assert "(rsa)" in run.text and len(run.ex.creates()) == 2 and run.ex.resting() == []


def test_a_subaccount_is_used_by_the_reads_the_preview_and_the_test_orders():
    run = Run(subaccount=3)
    run.ex.balances[2] = D(0)
    run.ex.wallet(3)[2] = D(20)
    run.go("--place-test-orders")
    assert run.code == 0, run.text
    assert "logged in; balance $20.00 in total, $20.00 on shard 2" in run.text
    shown, sent = run.shown(), run.sent()
    assert len(shown) == len(sent) == 2 and all(b["subaccount"] == 3 for b in shown + sent)
    assert [without_expiry(b) for b in shown] == [without_expiry(b) for b in sent]
    assert run.ex.resting() == [] and all(o["_sub"] == 3 for o in run.ex.orders.values())
    assert run.ex.wallet(3)[2] == D(20) and run.ex.balances[2] == 0, "paid from subaccount 3 and refunded there"
    named = [r for r in run.ex.log if r.endpoint.startswith("/portfolio")
             and not (r.method == "GET" and r.endpoint.startswith("/portfolio/orders/"))]
    assert named and all(3 in (r.params.get("subaccount"), (r.body or {}).get("subaccount")) for r in named)


def test_money_in_a_subaccount_is_pointed_out_when_the_setting_is_missing():
    run = Run()
    run.ex.balances[2] = D(0)
    run.ex.wallet(3)[2] = D(20)
    run.go("--place-test-orders")
    assert run.code == 1 and run.ex.orders == {}
    assert "refused" in run.text and "set KALSHI_SUBACCOUNT to its number" in run.text


@pytest.mark.parametrize("answer", ["", "yes", "y", "place-prod", "PLACE-DEMO", "PLACE-PROD now", "PLACE PROD"])
def test_without_the_exact_phrase_no_order_is_sent(answer):
    run = Run().go("--place-test-orders", answer=answer)
    assert run.code == 1
    assert "no confirmation, so no order was sent" in run.text
    assert run.ex.writes == [] and run.prompts == ["Type PLACE-PROD to continue: "]


def test_no_keyboard_input_means_no_confirmation():
    run = Run().go("--place-test-orders", answer=EOFError())
    assert run.code == 1 and run.ex.writes == []
    assert "no confirmation, so no order was sent" in run.text


def test_stray_whitespace_around_the_phrase_is_tolerated():
    run = Run().go("--place-test-orders", answer="  PLACE-PROD \n")
    assert run.code == 0 and len(run.ex.creates()) == 2


def test_the_confirm_flag_replaces_the_prompt_and_must_match_exactly():
    run = Run().go("--place-test-orders", "--confirm", "PLACE-PROD", answer=AssertionError("must not prompt"))
    assert run.code == 0, run.text
    assert run.prompts == [] and len(run.ex.creates()) == 2
    run = Run().go("--place-test-orders", "--confirm", "place-prod", answer=AssertionError("must not prompt"))
    assert run.code == 1 and run.prompts == [] and run.ex.writes == []


def test_demo_uses_the_demo_hosts_and_its_own_phrase():
    run = Run("demo").go("--place-test-orders", answer="PLACE-PROD")
    assert run.code == 1 and run.ex.writes == []
    assert run.prompts == ["Type PLACE-DEMO to continue: "]
    run = Run("demo").go("--place-test-orders", answer="PLACE-DEMO")
    assert run.code == 0, run.text
    assert "env=demo" in run.text
    assert [r.url for r in run.ex.creates()] == ["https://external-api.demo.kalshi.co/trade-api/v2" + CREATE] * 2
    assert all(r.url.startswith("https://external-api-read.demo.kalshi.co/") for r in run.ex.calls("GET"))


def test_live_1_in_the_environment_warns_before_the_order_test_only():
    run = Run().go("--place-test-orders", environ={"LIVE": "1"})
    assert run.code == 0, run.text
    assert any("LIVE=1 is set here" in line for line in run.tagged("WARN"))
    assert "LIVE=1 is set here" not in Run().go(environ={"LIVE": "1"}).text


def test_an_invalid_setting_is_reported_without_starting_a_client():
    lines = []

    def never(settings):
        raise AssertionError("no client should be built")

    assert ck.main([], client_factory=never, out=lines.append, environ={"LIVE": "maybe"}) == 1
    assert lines and "invalid setting" in lines[0] and "LIVE" in lines[0]


def test_test_preopen_needs_place_test_orders():
    with pytest.raises(SystemExit) as stop:
        ck.main(["--test-preopen"], client_factory=lambda s: None, out=lambda text: None, environ={})
    assert stop.value.code == 2


# ---- the cleanup guarantee -------------------------------------------------------------------------------

def test_an_unexpected_crash_still_cancels_the_resting_order():
    run = Run()
    armed = [True]

    def crash(method, endpoint):
        if armed[0] and method == "GET" and endpoint.startswith("/portfolio/orders/"):
            armed[0] = False
            raise RuntimeError("boom")

    run.probe.before = crash
    run.go("--place-test-orders")
    assert run.code == 1
    assert "unexpected RuntimeError: boom" in run.text
    assert "cleanup: cancelling test order chk:%d:yes" % RUN_TS in run.text
    assert run.ex.resting() == [] and run.ex.balances[2] == D(20)
    assert len(run.ex.creates()) == 1                  # the NO test never started
    assert "!!!" not in run.text


def test_a_crash_after_kalshi_accepted_the_order_but_before_its_reply_was_seen_still_cancels_it():
    run = Run()
    armed = [True]

    def crash(method, endpoint, resp):
        if armed[0] and method == "POST" and endpoint == CREATE:
            armed[0] = False
            raise RuntimeError("lost the reply")

    run.probe.after = crash
    run.go("--place-test-orders")
    assert run.code == 1 and "unexpected RuntimeError: lost the reply" in run.text
    assert run.ex.resting() == [] and len(run.ex.orders) == 1 and len(run.ex.creates()) == 1
    assert "cleanup: cancelling test order chk:%d:yes" % RUN_TS in run.text


def test_ctrl_c_still_cancels_the_resting_order():
    run = Run()
    armed = [True]

    def interrupt(method, endpoint):
        if armed[0] and method == "GET" and endpoint.startswith("/portfolio/orders/"):
            armed[0] = False
            raise KeyboardInterrupt()

    run.probe.before = interrupt
    run.go("--place-test-orders")
    assert run.code == 1 and "interrupted" in run.text
    assert run.ex.resting() == [] and len(run.ex.creates()) == 1


def test_a_cancel_that_fails_once_is_retried_by_the_cleanup():
    run = Run()
    run.ex.inject("DELETE", CREATE, "status", status=503, code="service_unavailable", times=1)
    run.go("--place-test-orders")
    assert run.code == 1
    assert "cancel not confirmed" in run.text and "cleanup: cancelling test order" in run.text
    assert run.ex.resting() == [] and "!!!" not in run.text
    assert len(run.ex.creates()) == 1


def test_exit_status_2_names_the_order_when_it_cannot_be_cancelled():
    run = Run()
    run.ex.inject("DELETE", CREATE, "status", status=503, code="service_unavailable", times=100)
    run.go("--place-test-orders")
    assert run.code == 2
    assert "!!! A TEST ORDER MAY STILL BE RESTING" in run.text
    assert "!!!   %s | client_order_id chk:%d:yes | order_id order-1" % (TICKER, RUN_TS) in run.text
    assert "expires by itself within 180 seconds" in run.text
    assert [o["client_order_id"] for o in run.ex.resting()] == ["chk:%d:yes" % RUN_TS]
    assert len(run.ex.creates()) == 1 and "Result:" not in run.text
    # the backstop the message promises: the order carries an expiry and Kalshi drops it by itself
    assert run.ex.creates()[0].body["expiration_time"] <= int(run.ex.now) + 180
    run.ex.sleep(200)
    assert run.client.get_order("order-1")["status"] == "canceled"


# ---- refusals, lost replies, wrong read-backs ---------------------------------------------------------

@pytest.mark.parametrize("status, code, hint", [
    (404, "insufficient_shard_balance", "move funds to the Crypto & Commodities shard"),
    (400, "insufficient_balance", "not enough balance"),
    (403, "insufficient_scope:write", "both read and write permission"),
])
def test_a_refused_order_stops_the_test_with_a_hint_and_nothing_resting(status, code, hint):
    run = Run()
    run.ex.inject("POST", CREATE, "status", status=status, code=code, message="refused for the test")
    run.go("--place-test-orders")
    assert run.code == 1
    assert "YES 1c bid was refused: %s refused for the test" % code in run.text and hint in run.text
    assert "stopping after the YES test; no further order is sent" in run.text
    assert len(run.ex.creates()) == 1 and run.ex.orders == {} and run.ex.calls("DELETE") == []
    assert "!!!" not in run.text


def test_explain_blames_the_key_only_for_authentication_errors():
    def err(status, code, message="", details=None):
        return kc.KalshiAPIError(status, code, message, details)

    assert "does not match the key id" in ck.explain(err(401, "authentication_error", "bad", "INCORRECT_API_KEY_SIGNATURE"))
    assert "wrong KALSHI_ENV" in ck.explain(err(401, "authentication_error", "bad", "NOT_FOUND"))
    assert "IP allowlist" in ck.explain(err(403, "permission_denied", "no"))
    assert "KALSHI_SUBACCOUNT" in ck.explain(err(403, "subaccount_is_restricted_by_API_key", "locked"))
    assert ck.explain(err(404, "market_not_found", "no such market")) == ""
    assert ck.explain(err(404, "not_found", "order not found")) == ""
    assert ck.explain(err(500, "internal_error", "boom")) == ""
    assert ck.explain(RuntimeError("x")) == ""


def test_a_lost_reply_is_resolved_by_looking_the_order_up_never_by_resending():
    run = Run()
    run.ex.inject("POST", CREATE, "timeout_after")           # Kalshi processed it, the reply never arrived
    run.go("--place-test-orders")
    assert run.code == 0, run.text
    assert any("looking for the order by client_order_id" in line for line in run.tagged("WARN"))
    assert len(run.ex.creates()) == 2                         # one per leg: the YES order was not resent
    assert sorted(o["client_order_id"] for o in run.ex.orders.values()) == ["chk:%d:no" % RUN_TS,
                                                                           "chk:%d:yes" % RUN_TS]
    assert run.ex.resting() == []


def test_an_order_that_cannot_be_found_after_a_lost_reply_is_reported_not_assumed_absent():
    run = Run()
    run.ex.inject("POST", CREATE, "timeout")                  # the request never reached Kalshi
    run.go("--place-test-orders")
    assert run.code == 2
    assert "cannot tell whether the order exists" in run.text
    assert "!!!   %s | client_order_id chk:%d:yes | order_id unknown" % (TICKER, RUN_TS) in run.text
    assert len(run.ex.creates()) == 1 and run.ex.orders == {}


def test_a_test_order_that_gets_filled_is_reported_and_stops_the_test():
    run = Run()

    def fill_before_cancel(method, endpoint):
        if method == "DELETE" and not run.ex.fills:
            run.ex.fill(endpoint.rsplit("/", 1)[1])

    run.probe.before = fill_before_cancel
    run.go("--place-test-orders")
    assert run.code == 1
    assert "was FILLED, so a position exists" in run.text
    assert "POSITION HELD" in run.text and "filled 1.00 contract(s)" in run.text
    assert len(run.ex.creates()) == 1 and "!!!" not in run.text


def test_a_test_order_that_fills_in_part_before_the_cancel_still_reports_the_position_and_stops():
    # Kalshi then shows the order as canceled, so only fill_count_fp tells that contracts were bought
    run = Run()

    def fill_part_before_cancel(method, endpoint):
        if method == "DELETE" and not run.ex.fills:
            run.ex.fill(endpoint.rsplit("/", 1)[1], "0.40")

    run.probe.before = fill_part_before_cancel
    run.go("--place-test-orders")
    assert run.code == 1, run.text
    assert [o["status"] for o in run.ex.orders.values()] == ["canceled"] and run.ex.resting() == []
    assert run.ex.positions[TICKER]["yes"] == D("0.40")
    assert "YES 1c bid was FILLED, so a position exists: 0.40 contract(s) on %s" % TICKER in run.text
    assert "fill_count_fp 0.40" in run.text and "cancel confirmed: status" not in run.text
    assert "POSITION HELD" in run.text and "filled 0.40 contract(s)" in run.text
    assert "stopping after the YES test" in run.text
    assert len(run.ex.creates()) == 1, "the NO leg must not be sent"
    assert "!!!" not in run.text and "0 failures" not in run.text


def test_an_unreadable_fill_count_on_a_cancelled_order_is_a_failure_that_stops_the_test():
    run = Run()

    def drop_the_fill_count(method, endpoint, resp):
        if method == "GET" and endpoint.startswith("/portfolio/orders/") and resp.status_code == 200:
            payload = resp.json()
            if payload["order"]["status"] == "canceled":
                payload["order"].pop("fill_count_fp")
                resp._content = json.dumps(payload).encode()

    run.probe.after = drop_the_fill_count
    run.go("--place-test-orders")
    assert run.code == 1, run.text
    assert "no readable fill_count_fp" in run.text and "a fill cannot be ruled out" in run.text
    assert "cancel confirmed: status" not in run.text and "POSITION HELD" not in run.text
    assert len(run.ex.creates()) == 1 and run.ex.resting() == [] and "!!!" not in run.text


def test_a_clean_cancel_reports_the_zero_fill_count():
    run = Run().go("--place-test-orders")
    assert run.code == 0, run.text
    assert "YES 1c bid cancel confirmed: status canceled, fill_count_fp 0.00" in run.text
    assert "NO 1c bid cancel confirmed: status canceled, fill_count_fp 0.00" in run.text
    assert "POSITION HELD" not in run.text


def test_the_cleanup_reports_a_fill_it_finds():
    run = Run()
    armed = [True]

    def fill_then_crash(method, endpoint):
        if armed[0] and method == "GET" and endpoint.startswith("/portfolio/orders/"):
            armed[0] = False
            run.ex.fill("order-1", "0.40")
            raise RuntimeError("boom")

    run.probe.before = fill_then_crash
    run.go("--place-test-orders")
    assert run.code == 1
    assert "cleanup: cancelling test order chk:%d:yes" % RUN_TS in run.text
    assert "YES 1c bid was FILLED, so a position exists: 0.40 contract(s)" in run.text
    assert "POSITION HELD" in run.text and run.ex.resting() == [] and len(run.ex.creates()) == 1


def test_a_create_reply_that_shows_a_fill_is_a_failure():
    run = Run()

    def claim_a_fill(method, endpoint, resp):
        if method == "POST" and endpoint == CREATE and run.ex.orders.get("order-1", {}).get("status") == "resting" \
                and len(run.ex.creates()) == 1:
            payload = resp.json()
            payload.update(fill_count="1.00", remaining_count="0.00")
            resp._content = json.dumps(payload).encode()

    run.probe.after = claim_a_fill
    run.go("--place-test-orders")
    assert run.code == 1
    assert "YES 1c bid accepted but fill_count=1.00 remaining_count=0.00 (expected 0 and 1)" in run.text
    assert run.ex.resting() == []


def test_an_echoed_client_order_id_that_differs_is_a_failure():
    run = Run()

    def echo_wrong(method, endpoint, resp):
        if method == "POST" and endpoint == CREATE and len(run.ex.creates()) == 1:
            payload = resp.json()
            payload["client_order_id"] = "somebody-else"
            resp._content = json.dumps(payload).encode()

    run.probe.after = echo_wrong
    run.go("--place-test-orders")
    assert run.code == 1
    assert "echoed client_order_id 'somebody-else'" in run.text
    assert run.ex.resting() == []


def test_a_read_back_with_the_wrong_side_is_a_failure_and_the_order_is_still_cancelled():
    run = Run()

    def wrong_side(method, endpoint, resp):
        if method == "GET" and endpoint.startswith("/portfolio/orders/") and resp.status_code == 200:
            payload = resp.json()
            payload["order"].update(book_side="ask", outcome_side="no")
            resp._content = json.dumps(payload).encode()

    run.probe.after = wrong_side
    run.go("--place-test-orders")
    assert run.code == 1
    assert "YES 1c bid read back WRONG" in run.text
    assert "stopping after the YES test" in run.text
    assert len(run.ex.creates()) == 1 and run.ex.resting() == []
    assert [o["status"] for o in run.ex.orders.values()] == ["canceled"]


def test_the_order_reads_that_lag_behind_the_writes_are_retried():
    run = Run()
    run.ex.new_order_404_reads = 2
    run.ex.cancel_lag_reads = 2
    run.go("--place-test-orders")
    assert run.code == 0, run.text
    assert run.ex.resting() == [] and len(run.ex.creates()) == 2


# ---- the pre-open test -----------------------------------------------------------------------------------

def next_market(run, **kw):
    run.ex.add_market(NEXT_TICKER, T0 + 900, T0 + 1800, yes=[], no=[], **kw)


def test_the_preopen_test_reports_that_kalshi_accepts_an_order_before_the_market_opens():
    run = Run(accept_preopen=True)
    next_market(run)
    assert run.ex.markets[NEXT_TICKER]["status"] == "initialized"
    run.go("--place-test-orders", "--test-preopen")
    assert run.code == 0, run.text
    creates = run.ex.creates()
    assert [r.body["ticker"] for r in creates] == [TICKER, TICKER, NEXT_TICKER]
    check_body(creates[2].body, NEXT_TICKER, "bid", "0.0100", "pre")
    assert "RESULT: Kalshi ACCEPTS an order on a market that is not yet open" in run.text
    assert run.ex.resting() == [] and run.ex.balances[2] == D(20) and "!!!" not in run.text


def test_the_preopen_test_reports_that_kalshi_refuses_an_order_before_the_market_opens():
    run = Run()
    next_market(run)
    run.go("--place-test-orders", "--test-preopen")
    assert run.code == 0, run.text
    assert [r.body["ticker"] for r in run.ex.creates()] == [TICKER, TICKER, NEXT_TICKER]
    assert "RESULT: Kalshi REFUSES orders on a market that is not yet open (market_inactive" in run.text
    assert "the bot must wait for the market to open" in run.text
    assert run.ex.resting() == [] and "!!!" not in run.text and run.tagged("FAIL") == []


def test_the_preopen_test_is_skipped_when_the_next_market_is_not_listed():
    run = Run().go("--place-test-orders", "--test-preopen")
    assert run.code == 0, run.text
    assert "pre-open test skipped: the next market is not listed yet" in run.text
    assert len(run.ex.creates()) == 2


def test_the_preopen_test_is_skipped_when_the_next_market_is_already_open():
    run = Run()
    next_market(run, status="active")
    run.go("--place-test-orders", "--test-preopen")
    assert run.code == 0, run.text
    assert "pre-open test skipped: %s is active, not initialized" % NEXT_TICKER in run.text
    assert len(run.ex.creates()) == 2


def test_the_preopen_test_is_skipped_when_the_open_is_seconds_away():
    run = Run()
    next_market(run)
    jumped = []

    def late(method, endpoint, resp):      # time passes between requests, never during one
        if method == "DELETE" and len(run.ex.creates()) == 2 and not jumped:
            jumped.append(True)
            run.ex.now = T0 + 880

    run.probe.after = late
    run.go("--place-test-orders", "--test-preopen")
    assert run.code == 0, run.text
    assert "pre-open test skipped: the next market opens in under 25 s" in run.text
    assert len(run.ex.creates()) == 2 and run.ex.resting() == []


def test_the_preopen_test_does_not_run_after_a_failed_leg():
    run = Run(accept_preopen=True)
    next_market(run)
    run.ex.inject("POST", CREATE, "status", status=400, code="invalid_order", message="refused")
    run.go("--place-test-orders", "--test-preopen")
    assert run.code == 1
    assert len(run.ex.creates()) == 1 and "pre-open" not in run.text.split("stopping after")[1]


# ---- the client the script builds from the environment -------------------------------------------------------

def test_default_client_is_built_from_the_environment(monkeypatch):
    monkeypatch.setenv("KALSHI_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()).replace("\n", "\\n"))      # as pasted into Railway
    client = ck.default_client(risk.Settings.from_env({"KALSHI_ENV": "demo", "MAX_CLOCK_SKEW_S": "7"}))
    assert (client.has_key, client.key_type, client.env, client.exchange_index) == (True, "ed25519", "demo", 2)
    assert client._max_skew == 7


def test_default_client_without_any_key_is_public_only(monkeypatch):
    monkeypatch.delenv("KALSHI_API_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    assert not ck.default_client(risk.Settings.from_env({})).has_key


@pytest.mark.parametrize("env,expected", [({}, None), ({"KALSHI_SUBACCOUNT": "3"}, 3), ({"KALSHI_SUBACCOUNT": "0"}, 0)])
def test_default_client_carries_the_subaccount_setting(monkeypatch, env, expected):
    monkeypatch.setenv("KALSHI_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()))
    assert ck.default_client(risk.Settings.from_env(env)).subaccount == expected


def test_a_bad_subaccount_setting_stops_the_check_before_any_client_is_built():
    lines = []

    def never(settings):
        raise AssertionError("no client should be built")

    assert ck.main([], client_factory=never, out=lines.append, environ={"KALSHI_SUBACCOUNT": "64"}) == 1
    assert "invalid setting" in lines[0] and "KALSHI_SUBACCOUNT" in lines[0]


def test_a_half_configured_key_is_an_error_that_names_the_missing_variable(monkeypatch):
    monkeypatch.setenv("KALSHI_API_KEY_ID", KEY_ID)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    lines = []
    assert ck.main([], out=lines.append, environ={}) == 1
    assert "cannot start the Kalshi client" in lines[0] and "KALSHI_PRIVATE_KEY" in lines[0]


def test_a_malformed_private_key_does_not_leak_its_text(monkeypatch):
    secret = "TOP-SECRET-GARBAGE-0123456789"
    monkeypatch.setenv("KALSHI_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----\n%s\n-----END PRIVATE KEY-----" % secret)
    lines = []
    assert ck.main([], out=lines.append, environ={}) == 1
    text = "\n".join(lines)
    assert "cannot start the Kalshi client" in text and secret not in text


def test_the_check_cannot_reach_the_bots_orders_or_database():
    tree = ast.parse(Path(ck.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported.isdisjoint({"trader", "store", "bot", "feeds", "psycopg2", "sqlite3"})
