import base64
import json
import logging
from decimal import Decimal

import pytest
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding
from requests.structures import CaseInsensitiveDict

import kalshi_client as kc
from fake_exchange import (KEY_ID, NEXT_TICKER, T0, TICKER, FakeExchange, NoNetwork, ed_key, make_client,
                           make_exchange, pem, rsa_key)

PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)


def verify(key, signature_b64, message):
    """Raises if the signature is not valid for message under the key's public half."""
    raw = base64.b64decode(signature_b64, validate=True)
    if isinstance(key, ed25519.Ed25519PrivateKey):
        key.public_key().verify(raw, message.encode())
    else:
        key.public_key().verify(raw, message.encode(), PSS, hashes.SHA256())


def place(client, outcome="yes", price=47, cid="c1", ticker=TICKER, **kw):
    return client.create_order(ticker, outcome, price, 1, cid, **kw)


class Mutate:
    """A session that lets a test rewrite the fake exchange's responses."""

    def __init__(self, ex, fn):
        self.ex, self.fn = ex, fn

    def request(self, method, url, **kw):
        resp = self.ex.request(method, url, **kw)
        self.fn(method, url, resp)
        return resp


# ---- signing

@pytest.mark.parametrize("key", [ed_key(), rsa_key()], ids=["ed25519", "rsa"])
def test_signature_is_over_timestamp_method_and_path(key):
    headers = kc.auth_headers("kid", key, "post", "/trade-api/v2/portfolio/events/orders", 1766593800123.9)
    assert headers["KALSHI-ACCESS-KEY"] == "kid"
    assert headers["KALSHI-ACCESS-TIMESTAMP"] == "1766593800123"
    verify(key, headers["KALSHI-ACCESS-SIGNATURE"], "1766593800123POST/trade-api/v2/portfolio/events/orders")
    with pytest.raises(Exception):
        verify(key, headers["KALSHI-ACCESS-SIGNATURE"], "1766593800123GET/trade-api/v2/portfolio/events/orders")
    with pytest.raises(Exception):
        verify(key, headers["KALSHI-ACCESS-SIGNATURE"], "1766593800124POST/trade-api/v2/portfolio/events/orders")


@pytest.mark.parametrize("key", [ed_key(), rsa_key()], ids=["ed25519", "rsa"])
def test_requests_are_signed_without_the_query_string(key):
    ex, client = make_exchange(key=key)
    client.list_orders(ticker=TICKER)
    req = ex.calls("GET", "/portfolio/orders")[0]
    assert req.params["ticker"] == TICKER
    h = req.headers
    verify(key, h["KALSHI-ACCESS-SIGNATURE"], h["KALSHI-ACCESS-TIMESTAMP"] + "GET/trade-api/v2/portfolio/orders")
    assert h["KALSHI-ACCESS-KEY"] == KEY_ID
    assert abs(int(h["KALSHI-ACCESS-TIMESTAMP"]) / 1000 - ex.now) < 2


def test_delete_and_post_signatures_use_their_own_method_and_path():
    ex, client = make_exchange(key=rsa_key())
    oid = place(client)["order_id"]
    client.cancel_order(oid, TICKER)
    post, delete = ex.creates()[0], ex.calls("DELETE")[0]
    verify(rsa_key(), post.headers["KALSHI-ACCESS-SIGNATURE"],
           post.headers["KALSHI-ACCESS-TIMESTAMP"] + "POST/trade-api/v2/portfolio/events/orders")
    verify(rsa_key(), delete.headers["KALSHI-ACCESS-SIGNATURE"],
           delete.headers["KALSHI-ACCESS-TIMESTAMP"] + "DELETE/trade-api/v2/portfolio/events/orders/" + oid)
    assert delete.params == {"market_ticker": TICKER}


def test_a_wrong_key_is_refused_by_the_exchange_and_halts_nothing_silently():
    ex = FakeExchange(key=ed_key())
    client = make_client(ex, key=rsa_key())
    with pytest.raises(kc.KalshiAPIError) as info:
        client.get_balance(2)
    assert info.value.status == 401 and info.value.details == "INCORRECT_API_KEY_SIGNATURE"


# ---- keys

def variants(text):
    body = "".join(text.splitlines()[1:-1])
    return {
        "newlines": text,
        "escaped": text.replace("\n", "\\n"),
        "quoted": '"' + text.replace("\n", "\\n") + '"',
        "crlf": text.replace("\n", "\r\n"),
        "flattened": " ".join(text.split()),
        "padded": "\n\n  " + text + "  \n",
        "no_final_newline": text.rstrip("\n"),
        "one_body_line": text.splitlines()[0] + "\n" + body + "\n" + text.splitlines()[-1],
    }


@pytest.mark.parametrize("name,key,traditional", [("ed25519", ed_key(), False), ("rsa-pkcs8", rsa_key(), False),
                                                  ("rsa-traditional", rsa_key(), True)])
def test_every_way_of_pasting_a_pem_loads(name, key, traditional):
    for label, text in variants(pem(key, traditional)).items():
        loaded = kc.load_private_key(text)
        assert kc.key_type(loaded) == kc.key_type(key), label
        verify(key, kc.sign(loaded, "hello"), "hello")


def test_bad_keys_are_refused_without_echoing_key_material():
    text = pem(ed_key())
    body = "".join(text.splitlines()[1:-1])
    broken = text.replace(body[10:14], "AAAA!")
    with pytest.raises(kc.KalshiConfigError) as info:
        kc.load_private_key(broken)
    message = str(info.value)
    assert all(body[i:i + 12] not in message for i in range(0, len(body) - 11, 6))

    locked = ed_key().private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.BestAvailableEncryption(b"pw")).decode()
    with pytest.raises(kc.KalshiConfigError, match="passphrase"):
        kc.load_private_key(locked)
    with pytest.raises(kc.KalshiConfigError, match="not a file path"):
        kc.load_private_key(r"C:\keys\kalshi.pem")
    with pytest.raises(kc.KalshiConfigError):
        kc.load_private_key("")
    with pytest.raises(kc.KalshiConfigError):
        kc.load_private_key(None)
    ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    with pytest.raises(kc.KalshiConfigError, match="unsupported"):
        kc.load_private_key(ec_pem)


def test_from_env_reads_the_key_id_the_pem_and_the_environment(monkeypatch):
    monkeypatch.setenv("KALSHI_API_KEY_ID", "abcdefgh-1234-ijkl")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()).replace("\n", "\\n"))
    monkeypatch.setenv("KALSHI_ENV", "demo")
    client = kc.KalshiClient.from_env(session=NoNetwork())
    assert (client.env, client.key_type, client.has_key) == ("demo", "ed25519", True)
    assert client.key_id_masked == "abcd...ijkl"
    shown = repr(client)
    assert "abcdefgh" not in shown and "BEGIN" not in shown and "demo" in shown
    assert kc.KalshiClient.from_env(env="prod", session=NoNetwork()).env == "prod"


def test_from_env_names_what_is_missing(monkeypatch):
    monkeypatch.delenv("KALSHI_API_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    with pytest.raises(kc.KalshiConfigError, match="KALSHI_API_KEY_ID, KALSHI_PRIVATE_KEY"):
        kc.KalshiClient.from_env()
    monkeypatch.setenv("KALSHI_API_KEY_ID", "kid")
    with pytest.raises(kc.KalshiConfigError, match="KALSHI_PRIVATE_KEY"):
        kc.KalshiClient.from_env(require_key=False)
    monkeypatch.delenv("KALSHI_API_KEY_ID")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", pem(ed_key()))
    with pytest.raises(kc.KalshiConfigError, match="KALSHI_API_KEY_ID"):
        kc.KalshiClient.from_env(require_key=False)


def test_bad_environment_name_is_refused():
    with pytest.raises(kc.KalshiConfigError, match="prod"):
        kc.KalshiClient("kid", ed_key(), env="staging")


def test_public_only_client_reads_market_data_but_cannot_sign(monkeypatch):
    ex = FakeExchange(key=ed_key())
    client = kc.KalshiClient(None, None, session=ex, clock=ex.clock, sleep=ex.sleep)
    assert (client.has_key, client.key_id_masked, client.key_type) == (False, "(not set)", None)
    assert client.get_market(TICKER)["ticker"] == TICKER
    assert client.get_orderbook(TICKER)["yes_dollars"]
    assert client.measure_clock() == 0
    sent = len(ex.log)
    with pytest.raises(kc.KalshiConfigError, match="not set"):
        client.get_balance()
    with pytest.raises(kc.KalshiConfigError):
        place(client)
    assert len(ex.log) == sent
    assert all("KALSHI-ACCESS-KEY" not in r.headers for r in ex.log)

    monkeypatch.delenv("KALSHI_API_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    assert not kc.KalshiClient.from_env(require_key=False, session=ex).has_key
    with pytest.raises(kc.KalshiConfigError):
        kc.KalshiClient("kid", None)
    with pytest.raises(kc.KalshiConfigError):
        kc.KalshiClient(None, pem(ed_key()))


# ---- hosts, request and body formatting

@pytest.mark.parametrize("env,read,write", [
    ("prod", "https://external-api-read.kalshi.com/trade-api/v2", "https://external-api.kalshi.com/trade-api/v2"),
    ("demo", "https://external-api-read.demo.kalshi.co/trade-api/v2",
     "https://external-api.demo.kalshi.co/trade-api/v2")])
def test_reads_go_to_the_read_host_and_writes_to_the_write_host(env, read, write):
    ex, client = make_exchange(env=env)       # the fake fails the test if a request uses the wrong host
    client.get_balance(2)
    oid = place(client)["order_id"]
    client.get_order(oid)
    client.cancel_order(oid, TICKER)
    urls = {(r.method, r.url) for r in ex.log}
    assert ("GET", read + "/portfolio/balance") in urls
    assert ("POST", write + "/portfolio/events/orders") in urls
    assert ("GET", read + "/portfolio/orders/" + oid) in urls
    assert ("DELETE", write + "/portfolio/events/orders/" + oid) in urls
    assert client.url_for("POST", "/x") == write + "/x" and client.url_for("GET", "/x") == read + "/x"


def test_create_order_body_matches_the_v2_schema_for_up_and_down():
    ex, client = make_exchange()
    exp = int(ex.now) + 45
    place(client, "yes", 48, "b15:%s:yes" % TICKER, expiration_ts=exp)
    place(client, "no", 48, "b15:%s:no" % TICKER, expiration_ts=exp)
    up, down = ex.creates()
    assert up.body == {"ticker": TICKER, "client_order_id": "b15:%s:yes" % TICKER, "side": "bid", "count": "1.00",
                       "price": "0.4800", "time_in_force": "good_till_canceled",
                       "self_trade_prevention_type": "taker_at_cross", "post_only": True, "exchange_index": 2,
                       "expiration_time": exp}
    assert (down.body["side"], down.body["price"]) == ("ask", "0.5200")
    assert up.data == json.dumps(up.body, separators=(",", ":"))
    assert up.headers["Content-Type"] == "application/json"
    assert ex.calls("POST", "/portfolio/orders") == [] or all(r.endpoint != "/portfolio/orders" for r in ex.writes)


@pytest.mark.parametrize("outcome,cents,side,price", [
    ("yes", 1, "bid", "0.0100"), ("no", 1, "ask", "0.9900"), ("yes", 99, "bid", "0.9900"),
    ("no", 99, "ask", "0.0100"), ("yes", 50, "bid", "0.5000"), ("no", 50, "ask", "0.5000"),
    ("yes", 7, "bid", "0.0700"), ("no", 7, "ask", "0.9300")])
def test_order_leg_quotes_the_yes_price_for_both_outcomes(outcome, cents, side, price):
    body = kc.order_body("KXBTC15M-X", outcome, cents, 1, "cid")
    assert (body["side"], body["price"]) == (side, price)
    assert kc.order_leg(outcome, cents) == (side, int(price[2:4]))


def test_order_body_options_and_validation():
    body = kc.order_body("T", "yes", 10, 3, "cid", exchange_index=0, post_only=False)
    assert body["count"] == "3.00" and body["exchange_index"] == 0 and body["post_only"] is False
    assert "expiration_time" not in body
    assert kc.order_body("T", "yes", 10, 1, "cid", expiration_ts=1766593800.9)["expiration_time"] == 1766593800
    for bad in (dict(price_cents=0), dict(price_cents=100), dict(price_cents=48.5), dict(price_cents=True),
                dict(price_cents=None), dict(count=0), dict(count=True), dict(count=1.5), dict(count="1"),
                dict(outcome="maybe"), dict(outcome="YES"), dict(ticker=""), dict(ticker=None),
                dict(client_order_id=""), dict(client_order_id="x" * 65), dict(client_order_id="a b"),
                dict(client_order_id=None)):
        args = dict(ticker="T", outcome="yes", price_cents=10, count=1, client_order_id="cid")
        args.update(bad)
        with pytest.raises(ValueError):
            kc.order_body(args["ticker"], args["outcome"], args["price_cents"], args["count"],
                          args["client_order_id"])


def test_dollars_formats_every_cent_exactly():
    assert [kc.dollars(c) for c in (1, 9, 10, 48, 99)] == ["0.0100", "0.0900", "0.1000", "0.4800", "0.9900"]
    assert all(kc.to_cents(kc.dollars(c)) == c for c in range(1, 100))
    with pytest.raises(ValueError):
        kc.to_cents("0.4750")
    assert kc.to_hundredths("1.00") == 100


# ---- the side/price mapping, proved against the exchange's documented semantics

@pytest.mark.parametrize("price", [1, 25, 48, 52, 99])
@pytest.mark.parametrize("outcome", ["yes", "no"])
def test_buying_a_contract_costs_its_own_price_and_pays_when_it_wins(outcome, price):
    ex, client = make_exchange()
    ex.set_book(TICKER, [], [])                                    # empty book: nothing can cross
    before = ex.balances[2]
    created = place(client, outcome, price)
    order = client.get_order(created["order_id"])
    assert order["outcome_side"] == outcome
    assert order["book_side"] == ("bid" if outcome == "yes" else "ask")
    assert kc.to_cents(order["yes_price_dollars"] if outcome == "yes" else order["no_price_dollars"]) == price
    assert kc.order_problem(order, TICKER, outcome, price, 1) is None
    assert before - ex.balances[2] == Decimal(price) / 100         # exactly the price of the contract bought

    ex.fill(created["order_id"])
    position = ex.positions[TICKER]
    assert position[outcome] == 1 and position["no" if outcome == "yes" else "yes"] == 0
    after_fill = ex.balances[2]
    ex.settle(TICKER, outcome)
    assert ex.balances[2] - after_fill == 1                        # the winning side pays $1

    other = FakeExchange(key=ed_key())
    other.set_book(TICKER, [], [])
    other_client = make_client(other)
    other_id = place(other_client, outcome, price)["order_id"]
    other.fill(other_id)
    paid = other.balances[2]
    other.settle(TICKER, "no" if outcome == "yes" else "yes")
    assert other.balances[2] == paid                               # the losing side pays nothing


def test_order_problem_catches_every_way_an_order_can_differ():
    ex, client = make_exchange()
    order = client.get_order(place(client, "no", 48)["order_id"])
    assert kc.order_problem(order, TICKER, "no", 48, 1) is None
    assert "outcome_side" in kc.order_problem(order, TICKER, "yes", 48, 1)
    assert "book_side" in kc.order_problem(dict(order, outcome_side="yes"), TICKER, "yes", 48, 1)
    assert "yes price" in kc.order_problem(order, TICKER, "no", 47, 1)
    assert "no price" in kc.order_problem(dict(order, no_price_dollars="0.4700"), TICKER, "no", 48, 1)
    assert "size" in kc.order_problem(order, TICKER, "no", 48, 2)
    assert "ticker" in kc.order_problem(order, "OTHER", "no", 48, 1)
    assert "unreadable" in kc.order_problem({k: v for k, v in order.items() if k != "book_side"}, TICKER, "no", 48, 1)
    assert "unreadable" in kc.order_problem(dict(order, yes_price_dollars="0.5250"), TICKER, "no", 48, 1)
    assert kc.order_problem(None, TICKER, "no", 48, 1) == "no order data"


# ---- clock skew

def test_a_slow_clock_fails_loudly_before_anything_is_signed():
    ex, client = make_exchange()
    ex.local_offset = -44.0
    assert client.measure_clock() == pytest.approx(-44.0, abs=0.01)
    with pytest.raises(kc.ClockSkewError) as info:
        client.get_balance(2)
    assert "44 s behind" in str(info.value) and "Railway" in str(info.value)
    assert info.value.skew_s == pytest.approx(-44.0, abs=0.01)
    assert all(r.endpoint == "/exchange/status" for r in ex.log), "no signed request may be sent"
    with pytest.raises(kc.ClockSkewError):
        place(client)
    assert ex.creates() == []


def test_a_fast_clock_is_reported_as_ahead():
    ex, client = make_exchange()
    ex.local_offset = 50.0
    with pytest.raises(kc.ClockSkewError, match="ahead of"):
        client.get_balance(2)


def test_a_small_skew_is_tolerated_and_measured():
    ex, client = make_exchange()
    ex.local_offset = 3.0
    assert client.get_balance(2)["dollars"] == 20
    assert client.skew_s == pytest.approx(3.0, abs=0.01)


def test_the_exchange_rejecting_the_timestamp_raises_clock_skew_without_retrying():
    ex, client = make_exchange(max_skew_s=100)         # let the local pre-check pass so Kalshi does the rejecting
    ex.local_offset = -44.0
    with pytest.raises(kc.ClockSkewError, match="header_timestamp_expired"):
        place(client)
    assert len(ex.creates()) == 1


def test_clock_is_rechecked_only_every_five_minutes():
    ex, client = make_exchange()
    client.get_order_calls = 0
    client.list_orders()
    client.list_orders()
    assert len(ex.calls("GET", "/exchange/status")) == 1
    ex.sleep(301)
    client.list_orders()
    assert len(ex.calls("GET", "/exchange/status")) == 2


def test_missing_date_header_means_the_skew_cannot_be_trusted():
    ex = FakeExchange(key=ed_key())
    client = kc.KalshiClient(KEY_ID, ed_key(), session=Mutate(ex, lambda m, u, r: r.headers.pop("Date", None)),
                             clock=ex.clock, sleep=ex.sleep)
    with pytest.raises(kc.KalshiNetworkError, match="Date"):
        client.measure_clock()
    with pytest.raises(kc.KalshiNetworkError):
        client.get_balance(2)


def test_age_header_is_added_to_a_cached_date():
    headers = CaseInsensitiveDict({"Date": "Thu, 24 Dec 2026 16:30:00 GMT", "Age": "7"})
    assert kc._server_time(headers) == T0 + 7
    assert kc._server_time(CaseInsensitiveDict({"Date": "Thu, 24 Dec 2026 16:30:00 GMT"})) == T0
    assert kc._server_time(CaseInsensitiveDict({})) is None
    assert kc._server_time(CaseInsensitiveDict({"Date": "garbage"})) is None


# ---- writes are never retried

@pytest.mark.parametrize("kind,kw", [("timeout", {}), ("timeout_after", {}),
                                     ("status", dict(status=503, code="service_unavailable")),
                                     ("status_after", dict(status=500, code="internal_error")),
                                     ("status", dict(status=408, code="request_timeout"))])
def test_a_write_with_no_clear_answer_is_unknown_and_sent_once(kind, kw):
    ex, client = make_exchange()
    ex.inject("POST", "/portfolio/events/orders", kind, times=3, **kw)
    with pytest.raises(kc.KalshiOutcomeUnknown):
        place(client, cid="cid-1")
    assert len(ex.creates()) == 1
    assert len(ex.faults) == 1 and ex.faults[0]["times"] == 2, "the next faults must not have been consumed"
    exists = kind in ("timeout_after", "status_after")
    assert client.find_order(TICKER, "cid-1") is not None if exists else client.find_order(TICKER, "cid-1") is None


def test_a_cancel_with_no_answer_is_unknown_and_sent_once():
    ex, client = make_exchange()
    oid = place(client)["order_id"]
    ex.inject("DELETE", "/portfolio/events/orders", "timeout", times=3)
    with pytest.raises(kc.KalshiOutcomeUnknown):
        client.cancel_order(oid, TICKER)
    assert len(ex.calls("DELETE")) == 1


def test_a_definite_refusal_is_an_api_error_with_kalshis_code():
    ex, client = make_exchange()
    place(client, cid="dup")
    with pytest.raises(kc.KalshiAPIError) as info:
        place(client, cid="dup")
    err = info.value
    assert (err.status, err.code, err.method) == (409, "order_already_exists", "POST")
    assert "/portfolio/events/orders" in str(err) and "409" in str(err)
    ex.balances = {0: Decimal(20), 2: Decimal(0)}
    with pytest.raises(kc.KalshiAPIError) as info:
        place(client, cid="x")
    assert (info.value.status, info.value.code) == (404, "insufficient_shard_balance")
    ex.balances = {0: Decimal(0), 2: Decimal(0)}
    with pytest.raises(kc.KalshiAPIError) as info:
        place(client, cid="y")
    assert info.value.code == "insufficient_balance"


def test_post_only_crossing_is_refused_not_filled():
    ex, client = make_exchange()
    with pytest.raises(kc.KalshiAPIError) as info:
        place(client, "yes", 49, cid="cross")                  # yes ask is 49
    assert info.value.code == "invalid_order" and info.value.details == "post only cross"
    assert ex.positions == {} and ex.orders == {}


def redirecting_client(status=307):
    def redirect(method, url, resp):
        if "/exchange/" in url:
            return                       # let the clock check through
        resp.status_code = status
        resp.headers["Location"] = "https://elsewhere.example" + url.split("/trade-api/v2", 1)[1]

    ex = FakeExchange(key=ed_key())
    return ex, kc.KalshiClient(KEY_ID, ed_key(), session=Mutate(ex, redirect), clock=ex.clock, sleep=ex.sleep)


def test_a_redirect_is_never_followed_because_it_would_replay_the_signed_request():
    # the fake exchange fails the test if any request is sent without allow_redirects=False
    ex, client = redirecting_client()
    with pytest.raises(kc.KalshiOutcomeUnknown, match="redirect"):
        place(client, cid="r")
    assert len(ex.creates()) == 1
    with pytest.raises(kc.KalshiOutcomeUnknown, match="redirect"):
        client.cancel_order("order-1", TICKER)
    with pytest.raises(kc.KalshiNetworkError, match="redirect"):
        client.get_balance(2)
    assert len(ex.calls("GET", "/portfolio/balance")) == 1, "a redirect on a read is not retried"


@pytest.mark.parametrize("call,endpoint", [
    (lambda c: c.list_orders(ticker=TICKER), "/portfolio/orders"),
    (lambda c: c.list_fills(ticker=TICKER), "/portfolio/fills"),
    (lambda c: c.list_positions(ticker=TICKER), "/portfolio/positions"),
])
def test_a_list_reply_without_its_list_is_an_error_not_an_empty_list(call, endpoint):
    body = {}

    def replace(method, url, resp):
        if url.endswith(endpoint):
            resp._content = json.dumps(body).encode()

    ex = FakeExchange(key=ed_key())
    client = kc.KalshiClient(KEY_ID, ed_key(), session=Mutate(ex, replace), clock=ex.clock, sleep=ex.sleep)
    with pytest.raises(kc.KalshiNetworkError, match="not trusted"):
        call(client)
    body.update(cursor="")
    with pytest.raises(kc.KalshiNetworkError, match="not trusted"):
        call(client)
    body.update(orders=None, fills=None, market_positions=None)       # a Go backend may send null for empty
    assert call(client) == []
    body.update(orders={}, fills="x", market_positions=1)
    with pytest.raises(kc.KalshiNetworkError, match="not trusted"):
        call(client)


@pytest.mark.parametrize("key_id,shown", [("abcdefgh-1234-ijkl", "abcd...ijkl"), ("abcd1234", "ab...34"),
                                          ("abcdefghij", "ab...ij"), ("abc", "***"), ("", "***")])
def test_a_short_key_id_is_never_shown_whole(key_id, shown):
    assert kc.mask_key_id(key_id) == shown


def test_a_2xx_that_is_not_json_is_unknown_for_a_write_and_an_error_for_a_read():
    def garble(method, url, resp):
        if resp.status_code == 201 or url.endswith("/markets/" + TICKER):
            resp._content = b"<html>ok</html>"

    ex = FakeExchange(key=ed_key())
    client = kc.KalshiClient(KEY_ID, ed_key(), session=Mutate(ex, garble), clock=ex.clock, sleep=ex.sleep)
    with pytest.raises(kc.KalshiOutcomeUnknown):
        place(client, cid="g")
    assert len(ex.orders) == 1
    with pytest.raises(kc.KalshiNetworkError):
        client.get_market(TICKER)


# ---- reads are retried

def test_reads_retry_transient_failures_with_backoff():
    ex, client = make_exchange()
    t0 = ex.now
    ex.inject("GET", "/markets", "status", status=503, code="service_unavailable", times=2)
    assert client.list_markets(status="open")[0]["ticker"] == TICKER
    assert len(ex.calls("GET", "/markets")) == 3
    assert ex.now - t0 == pytest.approx(1.5)
    ex.inject("GET", "/markets", "timeout", times=2)
    assert client.list_markets(status="open")
    ex.inject("GET", "/markets", "status", status=429, code="too_many_requests", times=1)
    assert client.list_markets(status="open")


def test_reads_give_up_after_three_attempts():
    ex, client = make_exchange()
    ex.inject("GET", "/markets", "status", status=503, code="service_unavailable", times=5)
    with pytest.raises(kc.KalshiAPIError) as info:
        client.list_markets(status="open")
    assert info.value.status == 503 and len(ex.calls("GET", "/markets")) == 3
    ex.faults.clear()
    ex.inject("GET", "/markets", "timeout", times=5)
    with pytest.raises(kc.KalshiNetworkError):
        client.list_markets(status="open")


def test_a_missing_order_is_not_retried():
    ex, client = make_exchange()
    with pytest.raises(kc.KalshiAPIError) as info:
        client.get_order("nope")
    assert info.value.status == 404 and len(ex.calls("GET", "/portfolio/orders/nope")) == 1


# ---- balance

def test_balance_returns_dollars_cents_and_the_shard_breakdown():
    ex, client = make_exchange()
    ex.balances = {0: Decimal("1.50"), 2: Decimal("20.05")}
    shard = client.get_balance(2)
    assert shard["dollars"] == Decimal("20.05") and shard["cents"] == 2005
    assert shard["breakdown"] == {0: Decimal("1.50"), 2: Decimal("20.05")}
    assert client.get_balance()["dollars"] == Decimal("21.55")
    assert ex.calls("GET", "/portfolio/balance")[0].params == {"exchange_index": 2}
    assert ex.calls("GET", "/portfolio/balance")[1].params == {}


def test_balance_falls_back_to_integer_cents():
    ex, client = make_exchange()
    ex.balance_style = "cents"
    assert client.get_balance(2)["dollars"] == Decimal("20")


def test_balance_is_cached_and_never_called_faster_than_once_a_second():
    ex, client = make_exchange()
    client.get_balance(2)
    client.get_balance(2)
    assert len(ex.calls("GET", "/portfolio/balance")) == 1
    t = ex.now
    ex.balances[2] = Decimal(19)
    assert client.get_balance(2, force=True)["dollars"] == 19           # the fake answers 429 if called too fast
    assert ex.now - t >= 1.1 - 0.001
    ex.sleep(6)
    assert client.get_balance(2)["dollars"] == 19                        # cache expired, refreshed


# ---- market data and the rest

def test_public_calls_carry_no_credentials():
    ex, client = make_exchange()
    ex.add_market(NEXT_TICKER, T0 + 900, T0 + 1800, status="initialized")
    assert [m["ticker"] for m in client.list_markets(status="open")] == [TICKER]
    assert client.get_market(TICKER)["exchange_index"] == 2
    assert client.exchange_status()["exchange_index_statuses"][1]["exchange_index"] == 2
    nxt = client.markets_closing_between(T0 + 901.7, T0 + 1800)
    assert [m["ticker"] for m in nxt] == [NEXT_TICKER] and nxt[0]["status"] == "initialized"
    assert ex.calls("GET", "/markets")[-1].params["min_close_ts"] == int(T0 + 901)
    book = client.get_orderbook(TICKER)
    assert book["yes_dollars"][-1] == ["0.4700", "150.00"]
    assert all("KALSHI-ACCESS-KEY" not in r.headers for r in ex.log)


def test_best_quotes():
    book = {"yes_dollars": [["0.4500", "300.00"], ["0.4700", "150.00"]],
            "no_dollars": [["0.5000", "120.00"], ["0.5100", "80.00"]]}
    assert kc.best_quotes(book) == (47, 49)
    assert kc.best_quotes({"orderbook_fp": book}) == (47, 49)
    assert kc.best_quotes({"yes_dollars": book["yes_dollars"], "no_dollars": []}) == (47, None)
    assert kc.best_quotes({}) == (None, None)
    assert kc.best_quotes({"yes_dollars": [["0.4750", "1.00"]], "no_dollars": [["0.5125", "1.00"]]}) == (47, 49)
    unsorted = {"yes_dollars": [["0.4700", "1.00"], ["0.4500", "1.00"]], "no_dollars": []}
    assert kc.best_quotes(unsorted)[0] == 47
    empty_level = {"yes_dollars": [["0.4800", "0.00"], ["0.4700", "5.00"]], "no_dollars": []}
    assert kc.best_quotes(empty_level)[0] == 47
    assert kc.best_quotes(None) == (None, None)


def test_order_status_fills_and_positions_round_trip():
    ex, client = make_exchange()
    created = place(client, "no", 51, cid="b15:no")
    assert created["fill_count"] == "0.00" and created["remaining_count"] == "1.00"
    assert client.find_order(TICKER, "b15:no")["order_id"] == created["order_id"]
    assert client.find_order(TICKER, "other") is None
    assert [o["status"] for o in client.list_orders(ticker=TICKER, status="resting")] == ["resting"]
    ex.fill(created["order_id"])
    assert client.get_order(created["order_id"])["status"] == "executed"
    fills = client.list_fills(ticker=TICKER, order_id=created["order_id"])
    assert [(f["outcome_side"], f["count_fp"], f["no_price_dollars"]) for f in fills] == [("no", "1.00", "0.5100")]
    assert client.list_positions(ticker=TICKER)[0]["position_fp"] == "-1.00"
    assert ex.calls("GET", "/portfolio/positions")[0].params["count_filter"] == "position"


def test_paging_follows_cursors_and_refuses_to_truncate():
    ex, client = make_exchange()
    ex.set_book(TICKER, [], [])
    ex.balances[2] = Decimal(100)
    for i in range(12):
        place(client, "yes", 10 + i, cid="c%d" % i)
    ex.page_size = 5
    assert len(client.list_orders(ticker=TICKER)) == 12
    ex.page_size = 1
    with pytest.raises(kc.KalshiError, match="truncated"):
        client.list_orders(ticker=TICKER)


def test_nothing_secret_reaches_the_logs(caplog):
    caplog.set_level(logging.DEBUG)
    ex, client = make_exchange()
    client.get_balance(2)
    oid = place(client, cid="dup")["order_id"]
    with pytest.raises(kc.KalshiAPIError):
        place(client, cid="dup")
    client.cancel_order(oid, TICKER)
    ex.inject("POST", "/portfolio/events/orders", "timeout")
    with pytest.raises(kc.KalshiOutcomeUnknown):
        place(client, cid="t")
    body = "".join(pem(ed_key()).splitlines()[1:-1])
    text = caplog.text
    assert "kalshi |" in text, "the test must actually have captured the client's log lines"
    assert body[:24] not in text and KEY_ID not in text
    for req in ex.log:
        signature = req.headers.get("KALSHI-ACCESS-SIGNATURE")
        assert signature is None or signature not in text


# ---- subaccounts

def every_call(client):
    """Balance (both forms), create, order list, order read, fills, positions and cancel: every call that could
    carry a subaccount. Returns the calls made as (method, endpoint) pairs."""
    client.get_balance(2)
    client.get_balance(force=True)
    order_id = place(client, cid="sub")["order_id"]
    client.list_orders(ticker=TICKER)
    client.get_order(order_id)
    client.list_fills(ticker=TICKER)
    client.list_positions(ticker=TICKER)
    client.cancel_order(order_id, TICKER)
    return {("GET", "/portfolio/balance"), ("POST", "/portfolio/events/orders"), ("GET", "/portfolio/orders"),
            ("GET", "/portfolio/orders/" + order_id), ("GET", "/portfolio/fills"), ("GET", "/portfolio/positions"),
            ("DELETE", "/portfolio/events/orders/" + order_id)}


def test_without_a_subaccount_no_request_names_one():
    ex, client = make_exchange()
    calls = every_call(client)
    assert calls <= {(r.method, r.endpoint) for r in ex.log}
    assert all("subaccount" not in r.params and "subaccount" not in (r.body or {}) for r in ex.log), \
        "an unset KALSHI_SUBACCOUNT must leave the field out of every request"
    assert client.subaccount is None and "subaccount=None" in repr(client)


def test_a_subaccount_is_sent_on_every_money_and_order_call_except_the_read_of_one_order():
    ex, client = make_exchange(subaccount=3)
    ex.wallet(3)[2] = Decimal(20)
    calls = every_call(client)
    (read_one,) = (c for c in calls if c[1].startswith("/portfolio/orders/"))
    named = {(r.method, r.endpoint): r for r in ex.log if "subaccount" in r.params or "subaccount" in (r.body or {})}
    assert set(named) == calls - {read_one}
    create = named[("POST", "/portfolio/events/orders")]
    assert create.body["subaccount"] == 3 and type(create.body["subaccount"]) is int
    (cancel,) = ex.calls("DELETE")
    assert cancel.params == {"market_ticker": TICKER, "subaccount": 3}
    for read in ("/portfolio/balance", "/portfolio/orders", "/portfolio/fills", "/portfolio/positions"):
        assert all(r.params["subaccount"] == 3 for r in ex.calls("GET", read) if r.endpoint == read)
    assert [r.params for r in ex.calls("GET", read_one[1])] == [{}]
    assert "subaccount=3" in repr(client)


def test_a_subaccount_keeps_money_orders_fills_and_positions_in_that_subaccount():
    ex, client = make_exchange(subaccount=3)
    ex.set_book(TICKER, [], [])
    ex.wallet(3)[2] = Decimal(5)
    assert client.get_balance(2)["dollars"] == 5, "only the named subaccount's money"
    created = place(client, "yes", 48, cid="sub3")
    assert ex.wallet(3)[2] == Decimal("4.52") and ex.balances[2] == 20, "the order is paid from subaccount 3"
    assert ex.orders[created["order_id"]]["_sub"] == 3
    ex.fill(created["order_id"])
    assert [f["subaccount_number"] for f in client.list_fills()] == [3]
    assert [p["ticker"] for p in client.list_positions()] == [TICKER]

    primary = make_client(ex)
    ex.sleep(2)
    assert primary.get_balance(2)["dollars"] == Decimal("24.52"), "without the field Kalshi adds every subaccount up"
    assert [o["order_id"] for o in primary.list_orders()] == [created["order_id"]], "and lists every order"
    assert primary.list_positions() == [], "while positions default to the primary account"
    other = make_client(ex, subaccount=4)
    ex.sleep(2)
    assert other.list_orders() == [] and other.list_fills() == [] and other.list_positions() == []
    assert other.get_balance(2)["dollars"] == 0


def test_a_cancel_must_name_the_subaccount_that_holds_the_order():
    ex, client = make_exchange(subaccount=3)
    ex.wallet(3)[2] = Decimal(5)
    oid = place(client, cid="sub3")["order_id"]
    for wrong in (make_client(ex), make_client(ex, subaccount=4)):
        with pytest.raises(kc.KalshiAPIError) as err:
            wrong.cancel_order(oid, TICKER)
        assert err.value.status == 404
    assert ex.orders[oid]["status"] == "resting"
    client.cancel_order(oid, TICKER)
    assert ex.orders[oid]["status"] == "canceled" and ex.wallet(3)[2] == 5


def test_money_in_another_subaccount_does_not_pay_for_an_order():
    ex, client = make_exchange(subaccount=3)
    with pytest.raises(kc.KalshiAPIError) as err:
        place(client)                       # subaccount 3 is empty although the primary account holds $20
    assert (err.value.status, err.value.code) == (400, "insufficient_balance")
    assert ex.orders == {} and ex.balances[2] == 20


def test_a_key_locked_to_one_subaccount_may_leave_the_field_out_or_name_its_own():
    ex, _ = make_exchange()
    ex.restricted_to = 3
    ex.wallet(3)[2] = Decimal(5)
    for subaccount in (None, 3):
        client = make_client(ex, subaccount=subaccount)
        ex.sleep(2)
        assert client.get_balance(2)["dollars"] == 5
    unnamed = make_client(ex)
    created = place(unnamed, cid="locked")
    assert ex.orders[created["order_id"]]["_sub"] == 3 and ex.wallet(3)[2] == Decimal("4.53")
    assert unnamed.cancel_order(created["order_id"], TICKER)["order_id"] == created["order_id"]
    assert ex.balances[2] == 20, "nothing touched the primary account"

    for wrong in (0, 5):
        client = make_client(ex, subaccount=wrong)
        ex.sleep(2)
        for call in (lambda: client.get_balance(2), client.list_orders, client.list_fills, client.list_positions,
                     lambda: place(client, cid="wrong"), lambda: client.cancel_order(created["order_id"], TICKER)):
            with pytest.raises(kc.KalshiAPIError) as err:
                call()
            assert (err.value.status, err.value.code) == (403, "subaccount_is_restricted_by_API_key")


@pytest.mark.parametrize("bad", [-1, 64, 100, True, False, "3", 3.0, 2.5])
def test_a_subaccount_that_is_not_a_whole_number_from_0_to_63_is_refused(bad):
    with pytest.raises(kc.KalshiConfigError, match="subaccount"):
        kc.KalshiClient(KEY_ID, ed_key(), subaccount=bad)
    with pytest.raises(ValueError, match="subaccount"):
        kc.order_body("T", "yes", 10, 1, "cid", subaccount=bad)


@pytest.mark.parametrize("good", [0, 1, 63])
def test_subaccounts_0_to_63_are_accepted_and_0_is_sent_when_named(good):
    assert kc.order_body("T", "yes", 10, 1, "cid", subaccount=good)["subaccount"] == good
    assert "subaccount" not in kc.order_body("T", "yes", 10, 1, "cid")
    assert "subaccount" not in kc.order_body("T", "yes", 10, 1, "cid", subaccount=None)
    assert kc.KalshiClient(KEY_ID, ed_key(), subaccount=good).subaccount == good
