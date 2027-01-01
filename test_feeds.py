"""feeds.py without a network: parsing, the stale-price fixes, Kalshi host fallback, tickers and order books."""
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import requests
from email.utils import format_datetime

import capture_config as cfg
import feeds

NOW = datetime(2026, 12, 24, 16, 0, 25, tzinfo=timezone.utc)


def utc(text):
    return feeds.parse_time(text)


class FakeResponse:
    def __init__(self, status=200, payload=None, bad_json=False):
        self.status_code, self._payload, self._bad_json = status, payload, bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("HTTP %d" % self.status_code)


class FakeSession:
    def __init__(self, script):
        self.script, self.calls = script, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        out = self.script(url, params)
        if isinstance(out, Exception):
            raise out
        return out

    @property
    def urls(self):
        return [call[0] for call in self.calls]


def install(monkeypatch, script):
    session = FakeSession(script)
    monkeypatch.setattr(feeds, "_session", lambda: session)
    return session


class Hosts:
    PRIMARY, LEGACY = "https://primary.test/v2", "https://legacy.test/v2"

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(feeds, "HOSTS", feeds.HostRotation((self.PRIMARY, self.LEGACY), 60, lambda: self.now))


@pytest.fixture
def hosts(monkeypatch):
    return Hosts(monkeypatch)


# --- parsing ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("2026-12-24T16:00:00Z", datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)),
    ("2026-12-24T16:23:46.033Z", datetime(2026, 12, 24, 16, 23, 46, 33000, tzinfo=timezone.utc)),
    ("2026-12-24T16:22:00.123456789Z", datetime(2026, 12, 24, 16, 22, 0, 123456, tzinfo=timezone.utc)),  # Coinbase
    ("2026-12-24T16:22:00.12345Z", datetime(2026, 12, 24, 16, 22, 0, 123450, tzinfo=timezone.utc)),  # Kalshi
    ("2026-12-24T11:00:00-05:00", datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)),
    ("2026-12-24T18:00:00+0200", datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)),
    ("2026-12-24 16:00:00", datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)),
])
def test_parse_time(text, expected):
    assert feeds.parse_time(text) == expected


def test_parse_time_rejects_garbage():
    with pytest.raises(ValueError):
        feeds.parse_time("yesterday")


def test_to_decimal():
    assert feeds.to_decimal("0.5500") == Decimal("0.55") and feeds.to_decimal(49375.05) == Decimal("49375.05")
    assert [feeds.to_decimal(v) for v in (None, "", "abc", "NaN", "Infinity")] == [None] * 5


def test_normalize_adds_the_settlement_fields():
    m = feeds.normalize({"ticker": "T", "open_time": "2026-12-24T16:00:00Z", "close_time": "2026-12-24T16:15:00Z",
                         "floor_strike": 49375.05, "result": "yes", "status": "finalized",
                         "expiration_value": "49688.09", "volume_fp": "4721437.31", "open_interest_fp": "1660347.46"})
    assert m["expiration_value"] == Decimal("49688.09") and m["volume"] == Decimal("4721437.31")
    assert m["open_interest"] == Decimal("1660347.46") and m["result"] == "yes" and m["target_price"] == 49375.05
    bare = feeds.normalize({"ticker": "T", "open_time": "2026-12-24T16:00:00Z", "close_time": "2026-12-24T16:15:00Z"})
    assert bare["expiration_value"] is None and bare["volume"] is None and bare["target_price"] is None


# --- Kalshi hosts -----------------------------------------------------------------------------------------------

@pytest.mark.skipif(bool(os.getenv("KALSHI_READ_BASES")), reason="read hosts are overridden in this environment")
def test_read_hosts_are_configured_in_one_place():
    assert cfg.KALSHI_READ_BASES[0] == "https://external-api-read.kalshi.com/trade-api/v2"
    assert cfg.KALSHI_READ_BASES[1] == "https://api.elections.kalshi.com/trade-api/v2"
    assert feeds.HOSTS.bases == cfg.KALSHI_READ_BASES


def test_hosts_can_be_overridden_by_environment(monkeypatch):
    monkeypatch.setenv("KALSHI_READ_BASES", " https://a.test/v2/ , https://b.test/v2 ")
    assert cfg._bases("KALSHI_READ_BASES", ("x",)) == ("https://a.test/v2", "https://b.test/v2")
    monkeypatch.delenv("KALSHI_READ_BASES")
    assert cfg._bases("KALSHI_READ_BASES", ("x",)) == ("x",)


def test_kalshi_reads_the_primary_host_first(monkeypatch, hosts):
    s = install(monkeypatch, lambda url, params: FakeResponse(200, {"markets": []}))
    assert feeds.kalshi_get("/markets", {"limit": 5}) == {"markets": []}
    assert s.urls == [hosts.PRIMARY + "/markets"] and s.calls[0][1] == {"limit": 5}


@pytest.mark.parametrize("failure", [
    requests.ConnectionError("down"), requests.Timeout("slow"), FakeResponse(500), FakeResponse(503),
    FakeResponse(429), FakeResponse(403), FakeResponse(200, bad_json=True)])
def test_kalshi_falls_back_to_the_legacy_host_and_remembers_for_a_minute(monkeypatch, hosts, failure):
    primary = {"answer": failure}
    ok = {"markets": [1]}
    s = install(monkeypatch, lambda url, params: primary["answer"] if "primary" in url else FakeResponse(200, ok))
    assert feeds.kalshi_get("/markets") == ok
    assert s.urls == [hosts.PRIMARY + "/markets", hosts.LEGACY + "/markets"]
    s.calls.clear()
    assert feeds.kalshi_get("/markets") == ok  # the failed host is tried last while it cools off
    assert s.urls == [hosts.LEGACY + "/markets"]
    hosts.now += 61
    primary["answer"] = FakeResponse(200, {"markets": [2]})
    s.calls.clear()
    assert feeds.kalshi_get("/markets") == {"markets": [2]}  # back to the preferred host
    assert s.urls == [hosts.PRIMARY + "/markets"]


@pytest.mark.parametrize("failure", [FakeResponse(429), FakeResponse(503),
                                     FakeResponse(200, bad_json=True), requests.Timeout("slow")])
def test_kalshi_logs_recovery_once_after_failure(monkeypatch, hosts, caplog, failure):
    caplog.set_level(logging.DEBUG, logger="btc15.feeds")
    monkeypatch.setattr(feeds, "RATE_NOTES", feeds._RateNotes(lambda: hosts.now))
    install(monkeypatch, lambda url, params: failure if "primary" in url else FakeResponse(200, {"ok": True}))
    assert feeds.kalshi_get("/markets") == {"ok": True}
    recovered = [r for r in caplog.records if "kalshi host recovered" in r.getMessage()]
    assert len(recovered) == 1
    assert recovered[0].getMessage() == "kalshi host recovered | via=legacy.test | path=/markets"
    rate_limited = getattr(failure, "status_code", None) == 429
    failed = [r for r in caplog.records if "kalshi host failed | primary.test" in r.getMessage()]
    assert len(failed) == 1
    # a 429 another host answered is routine (DEBUG only); other failures stay visible even when recovered
    assert (failed[0].levelno, recovered[0].levelno) == (
        (logging.DEBUG, logging.DEBUG) if rate_limited else (logging.WARNING, logging.INFO))
    assert feeds.RATE_NOTES.count == (1 if rate_limited else 0)


def test_a_recovered_read_keeps_real_failures_visible_but_hides_its_429(monkeypatch, hosts, caplog):
    caplog.set_level(logging.DEBUG, logger="btc15.feeds")
    monkeypatch.setattr(feeds, "RATE_NOTES", feeds._RateNotes(lambda: hosts.now))
    monkeypatch.setattr(feeds, "HOSTS", feeds.HostRotation(
        ("https://a.test/v2", "https://b.test/v2", "https://c.test/v2"), 60, lambda: hosts.now))
    answers = {"a.test": FakeResponse(429), "b.test": FakeResponse(503), "c.test": FakeResponse(200, {"ok": 1})}
    install(monkeypatch, lambda url, params: answers[url.split("/")[2]])
    assert feeds.kalshi_get("/markets") == {"ok": 1}
    lines = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert lines == [("WARNING", "kalshi host failed | b.test | HTTP 503 | /markets"),
                     ("DEBUG", "kalshi host failed | a.test | HTTP 429 | /markets"),
                     ("DEBUG", "kalshi host recovered | via=c.test | path=/markets")]
    assert feeds.RATE_NOTES.count == 1


def test_rate_limits_on_a_read_that_fails_are_warnings(monkeypatch, hosts, caplog):
    caplog.set_level(logging.INFO, logger="btc15.feeds")
    install(monkeypatch, lambda url, params: FakeResponse(429))
    with pytest.raises(feeds.FeedError):
        feeds.kalshi_get("/markets")
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warned == ["kalshi host failed | primary.test | HTTP 429 | /markets",
                      "kalshi host failed | legacy.test | HTTP 429 | /markets",
                      "kalshi market read failed | path=/markets | all hosts failed"]


def test_rate_limit_before_a_final_answer_is_still_shown(monkeypatch, hosts, caplog):
    caplog.set_level(logging.INFO, logger="btc15.feeds")
    install(monkeypatch, lambda url, params: FakeResponse(429) if "primary" in url else FakeResponse(404))
    with pytest.raises(feeds.NotFound):
        feeds.kalshi_get("/markets/T")
    assert "kalshi host failed | primary.test | HTTP 429 | /markets/T" in caplog.text


def test_recovered_rate_limits_are_summarized_at_most_hourly(monkeypatch, hosts, caplog):
    caplog.set_level(logging.INFO, logger="btc15.feeds")
    monkeypatch.setattr(feeds, "RATE_NOTES", feeds._RateNotes(lambda: hosts.now))
    install(monkeypatch, lambda url, params: FakeResponse(429) if "primary" in url else FakeResponse(200, {}))
    for _ in range(30):                                    # one every 2 minutes, as seen live
        feeds.kalshi_get("/markets")
        hosts.now += 120
    feeds.kalshi_get("/markets")
    summaries = [r.getMessage() for r in caplog.records if r.getMessage().startswith("kalshi reads |")]
    assert summaries == ["kalshi reads | 31 rate-limited reads recovered on another host in the last 60 min"]
    assert "kalshi host failed" not in caplog.text and "kalshi host recovered" not in caplog.text


def test_all_market_hosts_failed_is_explicit(monkeypatch, hosts, caplog):
    install(monkeypatch, lambda url, params: FakeResponse(429))
    with pytest.raises(feeds.FeedError):
        feeds.kalshi_get("/markets")
    assert "kalshi market read failed | path=/markets | all hosts failed" in caplog.text


def test_kalshi_404_is_final(monkeypatch, hosts):
    s = install(monkeypatch, lambda url, params: FakeResponse(404))
    with pytest.raises(feeds.NotFound):
        feeds.kalshi_get("/markets/NOPE")
    assert len(s.calls) == 1


def test_kalshi_unavailable_names_every_host_that_failed(monkeypatch, hosts):
    install(monkeypatch, lambda url, params: FakeResponse(502) if "primary" in url else requests.ConnectionError("x"))
    with pytest.raises(feeds.FeedError) as err:
        feeds.kalshi_get("/markets")
    assert err.value.code == "kalshi_unavailable"
    assert "primary.test HTTP 502" in err.value.detail and "legacy.test ConnectionError" in err.value.detail


def test_kalshi_non_object_json_is_a_format_error(monkeypatch, hosts):
    install(monkeypatch, lambda url, params: FakeResponse(200, ["not", "an", "object"]))
    with pytest.raises(feeds.FeedError) as err:
        feeds.kalshi_get("/markets")
    assert err.value.code == "kalshi_format"


@pytest.mark.parametrize("header", ["180", "bad", None])
def test_rate_limited_host_follows_fallback_and_is_still_tried(monkeypatch, hosts, header):
    response = FakeResponse(429)
    response.headers = {} if header is None else {"Retry-After": header}
    s = install(monkeypatch, lambda url, params: response if "primary" in url else FakeResponse(503))
    with pytest.raises(feeds.FeedError):
        feeds.kalshi_get("/markets")
    s.calls.clear()
    with pytest.raises(feeds.FeedError):
        feeds.kalshi_get("/markets/T/orderbook")
    assert s.urls == [hosts.LEGACY + "/markets/T/orderbook", hosts.PRIMARY + "/markets/T/orderbook"]
    hosts.now += 61
    assert feeds.HOSTS.order() == [hosts.LEGACY, hosts.PRIMARY]


def test_retry_after_http_date_and_repeated_throttles(monkeypatch, hosts):
    header = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=180), usegmt=True)
    feeds.HOSTS.rate_limit(hosts.PRIMARY, header)
    hosts.now += 61
    assert feeds.HOSTS.order() == [hosts.LEGACY, hosts.PRIMARY]
    hosts.now += 120
    assert feeds.HOSTS.order() == [hosts.PRIMARY, hosts.LEGACY]
    feeds.HOSTS.rate_limit(hosts.PRIMARY)
    hosts.now += 61
    assert feeds.HOSTS.order() == [hosts.LEGACY, hosts.PRIMARY]
    hosts.now += 60
    s = install(monkeypatch, lambda url, params: FakeResponse(200, {"ok": True}))
    assert feeds.kalshi_get("/markets") == {"ok": True}
    assert s.urls == [hosts.PRIMARY + "/markets"]
    feeds.HOSTS.rate_limit(hosts.PRIMARY)
    hosts.now += 61
    assert feeds.HOSTS.order() == [hosts.PRIMARY, hosts.LEGACY]


def test_all_rate_limited_hosts_are_tried_earliest_first_without_sleep(monkeypatch, hosts):
    feeds.HOSTS.rate_limit(hosts.PRIMARY, "180")
    feeds.HOSTS.rate_limit(hosts.LEGACY)
    s = install(monkeypatch, lambda url, params: FakeResponse(503) if "legacy" in url
                else FakeResponse(200, {"ok": True}))
    monkeypatch.setattr(feeds.time, "sleep", lambda *a: pytest.fail("do not delay capture"))
    assert feeds.kalshi_get("/markets/T/orderbook") == {"ok": True}
    assert s.urls == [hosts.LEGACY + "/markets/T/orderbook", hosts.PRIMARY + "/markets/T/orderbook"]
    assert feeds.HOSTS.order()[0] == hosts.PRIMARY


def test_optional_late_read_skips_throttled_hosts_without_changing_normal_reads(monkeypatch, hosts):
    feeds.HOSTS.rate_limit(hosts.PRIMARY)
    feeds.HOSTS.rate_limit(hosts.LEGACY)
    s = install(monkeypatch, lambda url, params: FakeResponse(200, {"ok": True}))
    with pytest.raises(feeds.FeedError, match="rate-limited"):
        feeds.kalshi_get("/markets/T/orderbook", skip_throttled=True)
    assert s.urls == []
    assert feeds.kalshi_get("/markets/T/orderbook") == {"ok": True}
    assert len(s.urls) == 1


def test_late_reads_do_not_retry_hosts_during_429_backoff(monkeypatch, hosts):
    s = install(monkeypatch, lambda url, params: FakeResponse(429))
    with pytest.raises(feeds.FeedError):
        feeds.kalshi_get("/markets/T/orderbook", skip_throttled=True)
    assert len(s.urls) == 2
    with pytest.raises(feeds.FeedError):
        feeds.kalshi_get("/markets/T/orderbook", skip_throttled=True)
    assert len(s.urls) == 2


@pytest.mark.parametrize("header, expected", [(None, 120), ("180", 180), ("9999", 300)])
def test_rate_limit_backoff_cap(monkeypatch, hosts, header, expected):
    for _ in range(10):
        feeds.HOSTS.rate_limit(hosts.PRIMARY, header)
    assert feeds.HOSTS._rate_until[hosts.PRIMARY] == hosts.now + expected
    hosts.now += expected - 1
    assert feeds.HOSTS.order() == [hosts.LEGACY, hosts.PRIMARY]
    hosts.now += 1
    assert feeds.HOSTS.order() == [hosts.PRIMARY, hosts.LEGACY]


def test_kalshi_market_requires_a_market_object(monkeypatch, hosts):
    install(monkeypatch, lambda url, params: FakeResponse(200, {"market": {"ticker": "T"}}))
    assert feeds.kalshi_market("T") == {"ticker": "T"}
    install(monkeypatch, lambda url, params: FakeResponse(200, {"oops": 1}))
    with pytest.raises(feeds.FeedError) as err:
        feeds.kalshi_market("T")
    assert err.value.code == "kalshi_format"


# --- tickers ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("opened, ticker", [
    ("2026-12-24T16:00:00Z", "KXBTC15M-26DEC241115-15"),  # seen live: opens 11:00 ET, closes 11:15 ET
    ("2026-12-24T16:15:00Z", "KXBTC15M-26DEC241130-30"),
    ("2026-12-24T15:30:00Z", "KXBTC15M-26DEC241045-45"),  # closes 10:45 ET
    ("2026-12-24T15:45:00Z", "KXBTC15M-26DEC241100-00"),  # a close on the hour ends in -00
    ("2026-12-25T04:45:00Z", "KXBTC15M-26DEC250000-00"),  # closes at midnight ET: the date rolls over
    ("2026-07-04T16:00:00Z", "KXBTC15M-26JUL041215-15"),  # summer time is UTC-4
])
def test_market_ticker_is_computed_from_the_open_time(opened, ticker):
    assert feeds.market_ticker(utc(opened)) == ticker


def market(opened="2026-12-24T16:00:00Z", ticker="KXBTC15M-26DEC241115-15"):
    start = utc(opened)
    return {"ticker": ticker, "open_time": opened, "close_time": (start + timedelta(minutes=15)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"), "floor_strike": 49375.05}


def test_resolve_market_checks_the_computed_ticker_and_does_not_list(monkeypatch):
    monkeypatch.setattr(feeds, "kalshi_market", lambda ticker, timeout=5.0: market())
    monkeypatch.setattr(feeds, "kalshi_markets_page", lambda *a, **k: pytest.fail("no list lookup needed"))
    assert feeds.resolve_market(utc("2026-12-24T16:00:00Z"))["ticker"] == "KXBTC15M-26DEC241115-15"


def test_resolve_market_falls_back_to_the_close_time_lookup(monkeypatch):
    seen = []

    def not_found(ticker, timeout=5.0):
        raise feeds.NotFound("kalshi_not_found", ticker)

    def page(params, timeout=5.0):
        seen.append(params)
        return [market("2026-12-24T15:45:00Z", "OTHER"), market()], None

    monkeypatch.setattr(feeds, "kalshi_market", not_found)
    monkeypatch.setattr(feeds, "kalshi_markets_page", page)
    assert feeds.resolve_market(utc("2026-12-24T16:00:00Z"))["ticker"] == "KXBTC15M-26DEC241115-15"
    close = int(utc("2026-12-24T16:15:00Z").timestamp())
    assert seen[0]["min_close_ts"] == seen[0]["max_close_ts"] == close and seen[0]["series_ticker"] == "KXBTC15M"


def test_resolve_market_never_trusts_a_ticker_that_belongs_to_another_open_time(monkeypatch):
    # The same ticker text can name two different markets when the clocks change; the open time decides.
    monkeypatch.setattr(feeds, "kalshi_market", lambda ticker, timeout=5.0: market("2026-12-24T15:00:00Z", ticker))
    monkeypatch.setattr(feeds, "kalshi_markets_page", lambda params, timeout=5.0: ([market()], None))
    assert feeds.resolve_market(utc("2026-12-24T16:00:00Z"))["open_time"] == "2026-12-24T16:00:00Z"


def test_resolve_market_is_none_when_nothing_opens_then(monkeypatch):
    def not_found(ticker, timeout=5.0):
        raise feeds.NotFound("kalshi_not_found", ticker)

    monkeypatch.setattr(feeds, "kalshi_market", not_found)
    monkeypatch.setattr(feeds, "kalshi_markets_page", lambda params, timeout=5.0: ([], None))
    assert feeds.resolve_market(utc("2026-12-24T16:00:00Z")) is None


def test_resolve_market_survives_a_ticker_computation_failure(monkeypatch):
    def broken(open_time):
        raise RuntimeError("no tz database")

    monkeypatch.setattr(feeds, "market_ticker", broken)
    monkeypatch.setattr(feeds, "kalshi_market", lambda *a, **k: pytest.fail("no ticker to look up"))
    monkeypatch.setattr(feeds, "kalshi_markets_page", lambda params, timeout=5.0: ([market()], None))
    assert feeds.resolve_market(utc("2026-12-24T16:00:00Z"))["ticker"] == "KXBTC15M-26DEC241115-15"


def test_resolve_market_lets_outages_propagate_so_callers_retry(monkeypatch):
    def down(ticker, timeout=5.0):
        raise feeds.FeedError("kalshi_unavailable", "both hosts")

    monkeypatch.setattr(feeds, "kalshi_market", down)
    with pytest.raises(feeds.FeedError):
        feeds.resolve_market(utc("2026-12-24T16:00:00Z"))


# --- settled markets --------------------------------------------------------------------------------------------

def closes(*times):
    return [{"ticker": "T" + t, "close_time": t} for t in times]


PAGES = {None: (closes("2026-12-24T16:15:00Z", "2026-12-24T16:00:00Z"), "c1"),
         "c1": (closes("2026-12-24T15:45:00Z", "2026-12-24T15:30:00Z"), "c2"),
         "c2": (closes("2026-12-24T15:15:00Z", "2026-12-24T15:00:00Z"), None)}


def paged(monkeypatch):
    seen = []

    def fake(params, timeout=15):
        seen.append(params.get("cursor"))
        return PAGES[params.get("cursor")]

    monkeypatch.setattr(feeds, "kalshi_markets_page", fake)
    return seen


def test_settled_markets_pages_back_to_what_is_already_stored(monkeypatch):
    seen = paged(monkeypatch)
    got = feeds.settled_markets(since=utc("2026-12-24T15:40:00Z"))  # page 2 reaches 15:30, which is older
    assert seen == [None, "c1"] and len(got) == 4


def test_settled_markets_reads_one_page_when_nothing_is_stored_yet(monkeypatch):
    seen = paged(monkeypatch)
    assert len(feeds.settled_markets()) == 2 and seen == [None]


def test_settled_markets_stops_when_the_history_ends(monkeypatch):
    seen = paged(monkeypatch)
    assert len(feeds.settled_markets(since=utc("2026-01-01T00:00:00Z"))) == 6 and seen == [None, "c1", "c2"]


def test_settled_markets_warns_when_the_page_cap_cuts_the_backfill_short(monkeypatch, caplog):
    paged(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="btc15.feeds"):
        got = feeds.settled_markets(since=utc("2026-01-01T00:00:00Z"), max_pages=2)
    assert len(got) == 4 and "paging stopped" in caplog.text


# --- Coinbase ---------------------------------------------------------------------------------------------------

def ticker_payload(**kw):
    payload = {"price": "49635.91", "bid": "49635.90", "ask": "49635.92", "time": "2026-12-24T16:00:24.100000000Z"}
    payload.update(kw)
    return payload


def test_fetch_spot_reads_the_rest_ticker(monkeypatch):
    s = install(monkeypatch, lambda url, params: FakeResponse(200, ticker_payload()))
    spot = feeds.fetch_spot()
    assert s.urls == ["https://api.exchange.coinbase.com/products/BTC-USD/ticker"]
    assert spot.price == Decimal("49635.91") and spot.time == datetime(2026, 12, 24, 16, 0, 24, 100000, tzinfo=timezone.utc)
    assert spot.bid == Decimal("49635.90") and spot.age_at(NOW) == pytest.approx(0.9)


@pytest.mark.parametrize("payload", [ticker_payload(price="0"), ticker_payload(price=None), {"price": "1"},
                                     ticker_payload(time="not a time"), "oops"])
def test_fetch_spot_rejects_unusable_payloads(monkeypatch, payload):
    install(monkeypatch, lambda url, params: FakeResponse(200, payload))
    with pytest.raises(feeds.FeedError) as err:
        feeds.fetch_spot()
    assert err.value.code == "spot_unavailable"


def test_fetch_spot_reports_http_errors(monkeypatch):
    install(monkeypatch, lambda url, params: FakeResponse(503))
    with pytest.raises(feeds.FeedError) as err:
        feeds.fetch_spot()
    assert err.value.code == "spot_unavailable"


def spot_at(age):
    return feeds.Spot(Decimal("50000"), NOW - timedelta(seconds=age), NOW, None, None, 10.0)


def test_staleness_guard_allows_at_most_15_seconds():
    assert feeds.check_spot(spot_at(0.5), NOW) is None
    assert feeds.check_spot(spot_at(15.0), NOW) is None
    code, detail = feeds.check_spot(spot_at(15.5), NOW)
    assert code == "spot_stale" and "15.5s" in detail
    assert feeds.check_spot(spot_at(120), NOW)[0] == "spot_stale"


def test_a_spot_stamped_in_the_future_is_a_clock_problem_not_a_fresh_price():
    assert feeds.check_spot(spot_at(-2), NOW) is None  # small skew is tolerated
    assert feeds.check_spot(spot_at(-30), NOW)[0] == "clock_skew"


def candle(start, close):
    return [int(start.timestamp()), close - 1, close + 1, close, close, 1.0]


def test_candles_are_requested_with_an_explicit_window_ending_now(monkeypatch):
    minute = NOW.replace(second=0)
    s = install(monkeypatch, lambda url, params: FakeResponse(200, [candle(minute, 50000.0),
                                                                    candle(minute - timedelta(minutes=1), 49990.0)]))
    got = feeds.minute_closes(now=NOW)
    params = s.calls[0][1]
    assert s.urls == ["https://api.exchange.coinbase.com/products/BTC-USD/candles"]
    assert params["granularity"] == 60  # without start/end Coinbase serves a cached response that is 5+ minutes old
    assert params["start"] == "2026-12-24T14:50:00Z" and params["end"] == "2026-12-24T16:01:25Z"
    assert got == {minute: 50000.0, minute - timedelta(minutes=1): 49990.0}


def test_candles_older_than_three_minutes_are_refused(monkeypatch):
    old = NOW.replace(second=0) - timedelta(minutes=6)
    install(monkeypatch, lambda url, params: FakeResponse(200, [candle(old, 50000.0)]))
    with pytest.raises(feeds.FeedError) as err:
        feeds.minute_closes(now=NOW)
    assert err.value.code == "candles_stale"


@pytest.mark.parametrize("payload", [[], {"message": "rate limited"}, [["junk"]]])
def test_empty_or_broken_candles_are_refused(monkeypatch, payload):
    install(monkeypatch, lambda url, params: FakeResponse(200, payload))
    with pytest.raises(feeds.FeedError) as err:
        feeds.minute_closes(now=NOW)
    assert err.value.code == "candles_unavailable"


def test_price_changes_use_the_spot_as_the_latest_price():
    minute = NOW.replace(second=0)
    closes_ = {minute - timedelta(minutes=n): 50000.0 - n for n in range(0, 70)}
    plain, _ = feeds.price_changes(closes_, NOW)
    live, rng = feeds.price_changes(closes_, NOW, spot=50100.0)
    assert plain == [5.0, 10.0, 15.0, 30.0, 60.0]
    assert live == [105.0, 110.0, 115.0, 130.0, 160.0] and rng is not None


# --- clock ------------------------------------------------------------------------------------------------------

def test_clock_takes_the_offset_from_the_fastest_round_trip():
    host = iter([100.0, 100.4, 200.0, 200.1, 300.0, 300.3])  # host time before and after each of three requests
    server = iter([160.30, 260.05, 360.20])
    clock = feeds.Clock(fetch_epoch=lambda timeout: next(server), time_fn=lambda: next(host))
    assert clock.sync() is True
    assert clock.offset == pytest.approx(60.0) and clock.rtt == pytest.approx(0.1)  # the 0.1 s sample, not 0.4 or 0.3


def test_clock_corrects_the_host_time_by_the_offset():
    clock = feeds.Clock(fetch_epoch=lambda timeout: 1000.0, time_fn=lambda: 956.0)
    clock.offset = 44.0
    assert clock.epoch() == 1000.0 and clock.now() == datetime.fromtimestamp(1000.0, timezone.utc)


def test_clock_resyncs_on_schedule_and_retries_sooner_after_a_failure():
    mono = {"t": 0.0}
    answers = {"fail": False}

    def fetch(timeout):
        if answers["fail"]:
            raise feeds.FeedError("clock_unavailable", "down")
        return 1000.0

    clock = feeds.Clock(fetch_epoch=fetch, time_fn=lambda: 1000.0, mono_fn=lambda: mono["t"], resync_s=300)
    assert clock.sync_if_due() is True  # first call syncs
    mono["t"] = 299
    assert clock.sync_if_due() is False
    mono["t"] = 301
    answers["fail"] = True
    assert clock.sync_if_due() is False  # due, but the endpoint is down: keeps the old offset
    mono["t"] = 320
    answers["fail"] = False
    assert clock.sync_if_due() is False  # 30 s retry pause not over yet
    mono["t"] = 332
    assert clock.sync_if_due() is True


# --- order books ------------------------------------------------------------------------------------------------

def payload(yes, no):
    return {"orderbook_fp": {"yes_dollars": yes, "no_dollars": no}}


def test_best_bid_is_the_last_level_and_the_yes_ask_is_one_minus_the_best_no_bid():
    book = feeds.parse_orderbook(payload([["0.3800", "40.00"], ["0.3900", "100.00"], ["0.4000", "5006.71"]],
                                         [["0.5700", "9.00"], ["0.5800", "1.50"], ["0.5900", "8119.74"]]), "T")
    assert (book.yes_bid, book.yes_bid_size) == (Decimal("0.4000"), Decimal("5006.71"))
    assert (book.yes_ask, book.yes_ask_size) == (Decimal("0.4100"), Decimal("8119.74"))
    assert book.spread == Decimal("0.0100")
    assert book.yes_bids[0][0] > book.yes_bids[-1][0] and book.no_bids[0][0] > book.no_bids[-1][0]  # best first


def test_levels_are_sorted_even_if_the_api_order_changes_and_empty_levels_are_dropped():
    book = feeds.parse_orderbook(payload([["0.4100", "0.00"], ["0.4000", "5.00"], ["0.3900", "7.00"]],
                                         [["0.5900", "2.00"], ["0.6000", "0.00"], ["0.6100", "3.00"]]), "T")
    assert book.yes_bid == Decimal("0.4000") and book.yes_ask == Decimal("0.3900")  # 1 - best no bid 0.61
    descending = feeds.parse_orderbook(payload([["0.4000", "1"], ["0.3900", "2"]], [["0.6000", "1"], ["0.5900", "2"]]))
    assert descending.yes_bid == Decimal("0.4000") and descending.yes_ask == Decimal("0.4000")


def test_an_empty_book_before_the_open_has_no_quote():
    book = feeds.parse_orderbook(payload([], []), "T")
    assert (book.yes_bid, book.yes_ask, book.spread, book.yes_bid_size, book.yes_ask_size) == (None,) * 5
    assert book.depth() == {"yes_bids": [], "no_bids": []}


def test_a_one_sided_book_has_a_bid_but_no_ask():
    book = feeds.parse_orderbook(payload([["0.9990", "393578.48"]], []), "T")
    assert book.yes_bid == Decimal("0.9990") and book.yes_ask is None and book.spread is None


def test_depth_keeps_the_top_five_levels_per_side_best_first():
    yes = [["0.%02d00" % p, "1.00"] for p in range(30, 38)]
    book = feeds.parse_orderbook(payload(yes, [["0.5000", "2.00"]]), "T")
    assert book.depth()["yes_bids"] == [[0.37, 1.0], [0.36, 1.0], [0.35, 1.0], [0.34, 1.0], [0.33, 1.0]]
    assert book.depth()["no_bids"] == [[0.5, 2.0]]


@pytest.mark.parametrize("bad", [{}, {"orderbook_fp": None}, [], payload([["x", "1"]], []), payload([["0.5"]], []),
                                 payload([["0.5", None]], [])])
def test_unparsable_books_are_format_errors(bad):
    with pytest.raises(feeds.FeedError) as err:
        feeds.parse_orderbook(bad, "T")
    assert err.value.code == "book_format"


def test_fetch_orderbook_stamps_the_book_with_the_middle_of_the_request(monkeypatch, hosts):
    s = install(monkeypatch, lambda url, params: FakeResponse(200, payload([["0.55", "1"]], [["0.44", "2"]])))
    book = feeds.fetch_orderbook("KXBTC15M-26DEC241130-30")
    assert s.urls == [hosts.PRIMARY + "/markets/KXBTC15M-26DEC241130-30/orderbook"]
    assert abs((book.captured_at - feeds.CLOCK.now()).total_seconds()) < 5 and book.latency_ms >= 0
    assert book.yes_ask == Decimal("0.56")
