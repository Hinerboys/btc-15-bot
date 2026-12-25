from datetime import datetime, timezone
from decimal import Decimal

import pytest

import kalshi_client as kc
import risk

S = risk.Settings()


def entry(**over):
    args = dict(direction="UP", limit_price_cents=48, spot_age_s=2, quote_age_s=1, best_bid=48, best_ask=50)
    args.update(over)
    return risk.check_entry(S, **args)


# ---- settings

def test_defaults_are_paper_and_conservative():
    s = risk.Settings.from_env({})
    assert (s.live, s.kill_switch, s.env, s.exchange_index) == (False, False, "prod", 2)
    assert s.contracts == 1 and (s.min_entry_cents, s.max_entry_cents) == (40, 60)
    assert (s.max_spread_cents, s.max_spot_age_s, s.max_quote_age_s, s.order_ttl_s) == (2, 15, 5, 45)
    assert s.daily_loss_limit is None and s.max_consecutive_losses is None
    assert s.min_seconds_to_close == 60


@pytest.mark.parametrize("text,expected", [("1", True), ("0", False), ("", False), ("false", False),
                                           ("No", False), ("off", False)])
def test_live_flag_values(text, expected):
    assert risk.Settings.from_env({"LIVE": text}).live is expected


@pytest.mark.parametrize("text", ["maybe", "2", "enabled", "true", "TRUE", "YES", "on", "1 1", "11"])
def test_live_must_be_exactly_one_so_a_typo_is_an_error_not_silently_paper_or_live(text):
    with pytest.raises(ValueError, match="LIVE"):
        risk.Settings.from_env({"LIVE": text})


@pytest.mark.parametrize("text,expected", [("1", True), ("true", True), ("yes", True), ("stop", True),
                                           ("", False), ("0", False), ("false", False), ("off", False)])
def test_kill_switch_fails_closed(text, expected):
    assert risk.Settings.from_env({"KILL_SWITCH": text}).kill_switch is expected


def test_overrides():
    s = risk.Settings.from_env({
        "LIVE": "1", "KALSHI_ENV": "DEMO", "KALSHI_EXCHANGE_INDEX": "0", "CONTRACTS_PER_MARKET": "3",
        "MIN_ENTRY_CENTS": "45", "MAX_ENTRY_CENTS": "55", "MAX_SPREAD_CENTS": "1", "MAX_SPOT_AGE_S": "10",
        "MAX_QUOTE_AGE_S": "2.5", "ORDER_TTL_S": "30", "CANCEL_BEFORE_CLOSE_S": "40",
        "BALANCE_TOLERANCE_CENTS": "9", "MAX_API_ERRORS": "5", "MAX_CLOCK_SKEW_S": "20"})
    assert (s.live, s.env, s.exchange_index, s.contracts) == (True, "demo", 0, 3)
    assert (s.min_entry_cents, s.max_entry_cents, s.max_spread_cents) == (45, 55, 1)
    assert (s.max_spot_age_s, s.max_quote_age_s, s.order_ttl_s, s.cancel_before_close_s) == (10, 2.5, 30, 40)
    assert (s.balance_tolerance_cents, s.max_api_errors, s.max_clock_skew_s) == (9, 5, 20)
    assert s.min_seconds_to_close == 70


@pytest.mark.parametrize("name,value", [
    ("CONTRACTS_PER_MARKET", "0"), ("CONTRACTS_PER_MARKET", "51"), ("CONTRACTS_PER_MARKET", "1.5"),
    ("CONTRACTS_PER_MARKET", "two"), ("MIN_ENTRY_CENTS", "0"), ("MAX_ENTRY_CENTS", "100"),
    ("MAX_SPOT_AGE_S", "nan"), ("MAX_SPOT_AGE_S", "inf"), ("MAX_CLOCK_SKEW_S", "30"),
    ("ORDER_TTL_S", "1"), ("KALSHI_ENV", "staging"), ("MAX_API_ERRORS", "0"),
    ("DAILY_LOSS_LIMIT", "-3"), ("DAILY_LOSS_LIMIT", "lots"), ("MAX_CONSECUTIVE_LOSSES", "x"),
])
def test_bad_values_name_the_variable(name, value):
    with pytest.raises(ValueError, match=name):
        risk.Settings.from_env({name: value})


def test_inverted_entry_band_is_rejected():
    with pytest.raises(ValueError, match="MIN_ENTRY_CENTS"):
        risk.Settings.from_env({"MIN_ENTRY_CENTS": "70"})


@pytest.mark.parametrize("env", [
    {"STRONG_TAKER": "true"}, {"STRONG_TAKER": "2"}, {"MAX_ENTRY_CENTS_STRONG": "100"},
    {"MIN_ENTRY_CENTS": "66", "MAX_ENTRY_CENTS": "70"},
])
def test_invalid_strong_entry_settings_fail_closed(env):
    with pytest.raises(ValueError, match="STRONG_TAKER|MAX_ENTRY_CENTS_STRONG"):
        risk.Settings.from_env(env)


def test_strong_taker_flag_and_custom_cap():
    settings = risk.Settings.from_env({"STRONG_TAKER": "0", "MAX_ENTRY_CENTS_STRONG": "68"})
    assert not settings.strong_taker and settings.max_entry_cents_strong == 68
    settings = risk.Settings.from_env({})
    assert settings.strong_taker and settings.max_entry_cents_strong == 65


def test_only_strong_taker_can_cross_with_higher_cap():
    args = dict(direction="UP", limit_price_cents=63, spot_age_s=1, quote_age_s=1, best_bid=62, best_ask=63)
    assert risk.check_entry(S, **args) == "price_out_of_band"
    assert risk.check_entry(S, **args, strong=True) == "would_cross"
    assert risk.check_entry(S, **args, strong=True, taker=True) is None
    assert risk.check_entry(S, **dict(args, limit_price_cents=66, best_bid=65, best_ask=66),
                            strong=True, taker=True) == "price_out_of_band"


def test_loss_limits_are_off_unless_set():
    off = risk.Settings.from_env({"DAILY_LOSS_LIMIT": "off", "MAX_CONSECUTIVE_LOSSES": "0"})
    assert off.daily_loss_limit is None and off.max_consecutive_losses is None
    on = risk.Settings.from_env({"DAILY_LOSS_LIMIT": "5.50", "MAX_CONSECUTIVE_LOSSES": "3"})
    assert on.daily_loss_limit == Decimal("5.50") and on.max_consecutive_losses == 3
    assert on.describe()["daily_loss_limit"] == "5.50"


def test_settings_read_the_process_environment_by_default(monkeypatch):
    monkeypatch.setenv("CONTRACTS_PER_MARKET", "4")
    assert risk.Settings.from_env().contracts == 4


@pytest.mark.parametrize("text,expected", [(None, None), ("", None), ("   ", None), ("0", 0), ("3", 3), ("07", 7),
                                           (" 12 ", 12), ("63", 63)])
def test_the_subaccount_is_left_out_unless_a_number_is_given(text, expected):
    s = risk.Settings.from_env({} if text is None else {"KALSHI_SUBACCOUNT": text})
    assert s.subaccount == expected and s.describe()["subaccount"] == expected


@pytest.mark.parametrize("text", ["64", "100", "-1", "3.0", "+3", "1_0", "1e1", "0x3", "three", "true", "٣", "3 4"])
def test_a_subaccount_that_is_not_a_plain_number_from_0_to_63_names_the_variable(text):
    with pytest.raises(ValueError, match="KALSHI_SUBACCOUNT"):
        risk.Settings.from_env({"KALSHI_SUBACCOUNT": text})


# ---- entry guards

def test_a_clean_entry_passes():
    assert entry() is None
    assert entry(direction="up") is None


@pytest.mark.parametrize("over,reason", [
    (dict(direction="SIDEWAYS"), "bad_direction"),
    (dict(direction=None), "bad_direction"),
    (dict(limit_price_cents=0.48), "bad_price"),
    (dict(limit_price_cents=None), "bad_price"),
    (dict(limit_price_cents=True), "bad_price"),
    (dict(limit_price_cents="48"), "bad_price"),
    (dict(limit_price_cents=0), "bad_price"),
    (dict(limit_price_cents=100), "bad_price"),
    (dict(best_bid=None), "no_quote"),
    (dict(best_ask=None), "no_quote"),
    (dict(best_bid=0.48), "bad_price"),
    (dict(best_bid=50, best_ask=49), "crossed_book"),
    (dict(best_bid=49, best_ask=49), "crossed_book"),
    (dict(best_bid=47, best_ask=50), "spread_too_wide"),
    (dict(limit_price_cents=39, best_bid=39, best_ask=40), "price_out_of_band"),
    (dict(limit_price_cents=61, best_bid=61, best_ask=62), "price_out_of_band"),
    (dict(limit_price_cents=49, best_bid=48, best_ask=49), "would_cross"),
    (dict(spot_age_s=None), "spot_age_unknown"),
    (dict(spot_age_s=-1), "spot_age_unknown"),
    (dict(spot_age_s=float("nan")), "spot_age_unknown"),
    (dict(spot_age_s=True), "spot_age_unknown"),
    (dict(spot_age_s=15.1), "spot_stale"),
    (dict(quote_age_s=None), "quote_age_unknown"),
    (dict(quote_age_s=5.1), "quote_stale"),
    (dict(seconds_to_close=59), "too_close_to_close"),
])
def test_every_guard_refuses(over, reason):
    assert entry(**over) == reason


@pytest.mark.parametrize("over", [
    dict(spot_age_s=15), dict(quote_age_s=5), dict(best_bid=48, best_ask=50), dict(seconds_to_close=60),
    dict(seconds_to_close=None), dict(limit_price_cents=40, best_bid=40, best_ask=41),
    dict(limit_price_cents=60, best_bid=60, best_ask=61), dict(limit_price_cents=48.0),
])
def test_limits_are_inclusive(over):
    assert entry(**over) is None


def test_down_prices_the_no_side():
    # NO bid is 100 - ask = 48; joining it rests (bid 48, ask 52 -> YES spread 4 is too wide, so use 50/52)
    assert entry(direction="DOWN", limit_price_cents=48, best_bid=50, best_ask=52) is None
    # a NO price of 50 would trade against the YES bid at 50
    assert entry(direction="DOWN", limit_price_cents=50, best_bid=50, best_ask=52) == "would_cross"
    assert entry(direction="DOWN", limit_price_cents=62, best_bid=37, best_ask=38) == "price_out_of_band"


def test_first_failing_guard_wins():
    assert entry(direction="x", spot_age_s=999) == "bad_direction"
    assert entry(best_bid=47, best_ask=50, spot_age_s=999) == "spread_too_wide"
    assert entry(spot_age_s=999, quote_age_s=999) == "spot_stale"


def test_custom_limits_apply():
    s = risk.Settings.from_env({"MAX_SPREAD_CENTS": "1", "MIN_ENTRY_CENTS": "45", "MAX_SPOT_AGE_S": "3"})
    base = dict(direction="UP", limit_price_cents=48, spot_age_s=2, quote_age_s=1, best_bid=48, best_ask=49)
    assert risk.check_entry(s, **base) is None
    assert risk.check_entry(s, **dict(base, best_ask=50)) == "spread_too_wide"
    assert risk.check_entry(s, **dict(base, limit_price_cents=44, best_bid=44, best_ask=45)) == "price_out_of_band"
    assert risk.check_entry(s, **dict(base, spot_age_s=4)) == "spot_stale"


@pytest.mark.parametrize("value,expected", [(1, 1), (99, 99), (48.0, 48), (0, None), (100, None), (0.48, None),
                                            (48.5, None), (True, None), (None, None), ("48", None),
                                            (float("nan"), None), (float("inf"), None)])
def test_as_cents(value, expected):
    assert risk.as_cents(value) == expected


# ---- mapping and ids

def test_direction_maps_to_outcome():
    assert risk.outcome_for("UP") == "yes" and risk.outcome_for("down") == "no"
    with pytest.raises(ValueError):
        risk.outcome_for("flat")


def test_passive_limit_joins_the_bid_on_the_side_being_bought():
    assert risk.passive_limit("UP", 47, 49) == 47
    assert risk.passive_limit("DOWN", 47, 49) == 51


def test_client_order_id_is_deterministic_unique_and_valid():
    a = risk.client_order_id("KXBTC15M-26DEC241145-45", "yes")
    assert a == risk.client_order_id("KXBTC15M-26DEC241145-45", "yes") == "b15:KXBTC15M-26DEC241145-45:yes"
    assert a != risk.client_order_id("KXBTC15M-26DEC241145-45", "no")
    assert a != risk.client_order_id("KXBTC15M-26DEC241200-00", "yes")
    assert kc.CLIENT_ORDER_ID_RE.fullmatch(a) and len(a) <= 64


@pytest.mark.parametrize("ticker,outcome", [("KX BTC", "yes"), ("", "yes"), ("T" * 80, "yes"),
                                            ("KXBTC15M-26DEC241145-45", "maybe")])
def test_client_order_id_refuses_what_kalshi_would_refuse(ticker, outcome):
    with pytest.raises(ValueError):
        risk.client_order_id(ticker, outcome)


def test_order_expiry_is_ttl_but_never_later_than_the_cancel_buffer_before_close():
    assert risk.order_expiry(1000, 5000, S) == 1045
    assert risk.order_expiry(1000, 1060, S) == 1030          # close - 30 s wins
    assert risk.order_expiry(1000.9, 5000, S) == 1045        # whole seconds


# ---- optional loss limits

def test_et_day_start_follows_eastern_time_including_dst():
    winter = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)          # 22:00 ET on the 23rd
    assert risk.et_day_start(winter) == datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)
    assert risk.et_day_start(datetime(2026, 12, 24, 16, 30, tzinfo=timezone.utc)) == \
        datetime(2026, 12, 24, 5, 0, tzinfo=timezone.utc)
    summer = datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc)
    assert risk.et_day_start(summer) == datetime(2026, 7, 4, 4, 0, tzinfo=timezone.utc)


def test_daily_loss_limit_is_off_without_a_limit():
    assert risk.daily_loss_hit(None, Decimal("-1000")) is False
    assert risk.daily_loss_hit(Decimal("5"), Decimal("-4.99")) is False
    assert risk.daily_loss_hit(Decimal("5"), Decimal("-5")) is True
    assert risk.daily_loss_hit(Decimal("5"), Decimal("3")) is False


def test_consecutive_losses_counts_the_current_losing_run():
    D = Decimal
    assert risk.consecutive_losses([]) == 0
    assert risk.consecutive_losses([D("-0.5"), D("-0.5"), D("0.5"), D("-0.5")]) == 2
    assert risk.consecutive_losses([D("0"), D("-1")]) == 0
    assert risk.consecutive_losses([D("-1")] * 4) == 4


def test_balance_tolerance_scales_with_contracts():
    assert risk.balance_matches(Decimal("20.00"), Decimal("20.06"), S, 1) is True       # 5c + 1c
    assert risk.balance_matches(Decimal("20.00"), Decimal("19.94"), S, 1) is True
    assert risk.balance_matches(Decimal("20.00"), Decimal("20.07"), S, 1) is False
    assert risk.balance_matches(Decimal("20.00"), Decimal("19.90"), S, 1) is False
    assert risk.balance_matches(Decimal("20.00"), Decimal("20.08"), S, 3) is True


# ---- error policy

def api(status, code, message="m", details=None):
    return kc.KalshiAPIError(status, code, message, details, "POST", "/x")


@pytest.mark.parametrize("exc,expected", [
    (kc.ClockSkewError(44.0), ("halt", "clock_skew")),
    (kc.KalshiOutcomeUnknown("x"), ("unknown", "outcome_unknown")),
    (kc.KalshiNetworkError("x"), ("count", "network_error")),
    (kc.KalshiConfigError("x"), ("halt", "config_error")),
    (api(401, "authentication_error"), ("halt", "auth_failed")),
    (api(403, "permission_denied"), ("halt", "auth_failed")),
    (api(403, "insufficient_scope:orders"), ("halt", "auth_failed")),
    (api(403, "subaccount_is_restricted_by_API_key"), ("halt", "subaccount_restricted")),
    (api(403, "Subaccount_Is_Restricted_By_Api_Key"), ("halt", "subaccount_restricted")),
    (api(404, "insufficient_shard_balance"), ("halt", "insufficient_funds")),
    (api(400, "insufficient_balance"), ("halt", "insufficient_funds")),
    (api(429, "too_many_requests"), ("skip", "rate_limited")),
    (api(409, "market_inactive"), ("skip", "market_inactive")),
    (api(409, "trading_is_paused"), ("skip", "trading_is_paused")),
    (api(409, "exchange_is_paused"), ("skip", "exchange_is_paused")),
    (api(409, "order_already_exists"), ("unknown", "order_already_exists")),
    (api(409, "order_in_progress"), ("unknown", "order_in_progress")),
    (api(400, "invalid_order", "post only order would cross the book"), ("skip", "post_only_would_cross")),
    (api(400, "invalid_order", "invalid order", "post only cross"), ("skip", "post_only_would_cross")),
    (api(400, "invalid_order", "invalid order", "POST_ONLY_CROSS"), ("skip", "post_only_would_cross")),
    (api(400, "invalid_order", "invalid order", "bad expiration"), ("halt", "unexpected_invalid_order")),
    (api(400, "invalid_order", "something else"), ("halt", "unexpected_invalid_order")),
    (api(404, "market_not_found"), ("count", "market_not_found")),
    (api(503, "service_unavailable"), ("count", "server_error")),
    (api(500, None), ("count", "server_error")),
    (api(404, "not_found"), ("halt", "unexpected_not_found")),
    (api(418, None), ("halt", "unexpected_418")),
    (ValueError("x"), ("halt", "unexpected_ValueError")),
])
def test_classify_error(exc, expected):
    assert risk.classify_error(exc) == expected
