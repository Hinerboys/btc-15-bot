# HANDOVER: Kalshi trading module

Branch `hinerboys-kalshi-trading-module`, written Dec 24, 2026 by the local session before the owner's laptop shut down.
The copy on GitHub is the only copy. This session makes no further changes after the FINAL commit; the cloud session owns the branch from here.

## State

| Commit | Content |
| - | - |
| d6f9944 | WIP checkpoint: the whole module (kalshi_client, risk, trader, check_kalshi, fake_exchange, 4 test files, README Trading section, requirements) |
| fadb795 | Review fixes #1, #2, #10, #11a, #12, #15 |
| 86c8f19 | Review fixes #3, #4, #5, #7 and the exception half of #9 |
| 82c5d8d | Review fix #11b |
| FINAL | this file and a README note |

- Tests: **400 passed, 1 skipped** on SQLite (Python 3.12.10), about 8 s.
- PostgreSQL 16.2 last ran green at d6f9944 only. It was **NOT re-run** after the partial unique index (86c8f19) and the per-operation error counters. Re-run it first.
- **No authenticated Kalshi call has ever been made** (no credentials existed). The wire format comes from docs.kalshi.com (read Dec 24, 2026) and the strict local fake (`fake_exchange.py`), which encodes what I read, so a misreading would be in both.
- Everything is paper by default. Live needs `LIVE=1` exactly (any other value besides 0 or empty is a config error), the kill switch off, and credentials in env vars.
- **Do not set `LIVE=1` on Railway yet.** Minimum before that: fix #6 and the second half of #9, re-run PostgreSQL, then run `check_kalshi.py` (read-only, then `--place-test-orders`) from Railway with the new key. #8a is recommended before live; #8b only matters if the account uses subaccounts; #13 and #14 are quality items.
- The independent review that produced the 15 findings was run against d6f9944. Open items are listed below as NOT STARTED or PARTLY DONE.

## The 15 review findings

Evidence labelled "docs" was checked against docs.kalshi.com on Dec 24, 2026. "Design" means it is an internal invariant or the owner's rule, not something the docs state.

### 1. `LIVE` must be strict: FIXED in fadb795
- Evidence: design (owner rule: live only when `LIVE=1`).
- Fix: `risk._TRUE = {"1"}`; `0`, empty and unset are paper; anything else raises `ConfigError` ("LIVE must be exactly 1 ... or 0/empty").
- Tests: the strict-`LIVE` cases in `test_risk.py`.

### 2. No redirects: FIXED in fadb795
- Evidence: docs give fixed read and write hosts and sign only method + path. A followed redirect would re-send signed headers elsewhere or turn a POST into a GET. Derived, not stated in the docs.
- Fix: `allow_redirects=False` in `KalshiClient._send`; a 3xx raises `KalshiOutcomeUnknown` for writes (never retried) and `KalshiNetworkError` for reads.
- Tests: the redirect tests in `test_kalshi_client.py`; the fake asserts `allow_redirects is False` on every request.

### 3. Database enforces one open live order: FIXED in 86c8f19
- Evidence: design (owner rule: one position per market, one market at a time).
- Fix: `CREATE UNIQUE INDEX IF NOT EXISTS trader_one_open_live ON trader_orders (mode) WHERE mode = 'live' AND reconciled_at IS NULL`. `_insert` is `INSERT ... ON CONFLICT DO NOTHING`; on a conflict `_enter_live` re-queries the ticker and returns `already_attempted` (ticker has a row) or `other_market_open`. Paper rows set `reconciled_at` at once, so they never count.
- Tests: `test_the_database_refuses_a_second_open_live_order`, `test_a_lost_insert_race_sends_nothing`.
- Not verified on PostgreSQL. SQLite needs 3.24+ for target-less `ON CONFLICT DO NOTHING`.

### 4. Kill switch re-checked right before sending: FIXED in 86c8f19
- Evidence: design.
- Fix: `blocked()` is called again after the write-ahead insert and before `create_order`; if blocked the row becomes `rejected` (`reconciled_at` set, error "blocked before sending: ...") and the result is `halted`.
- Test: `test_a_kill_switch_thrown_during_the_preflight_stops_the_send`.

### 5. Guards judged again after the preflight calls: FIXED in 86c8f19
- Evidence: design (owner rules: spot at most 15 s old, quote at most 5 s old, never within 30 s + margin of the close).
- Fix: `_enter` passes the caller's ages, bid and ask to `_enter_live`; after the market, orders and balance reads it adds the elapsed time to both ages and re-runs `risk.check_entry` with the time to Kalshi's `close_time`. A failing guard skips with no row written; expiry is computed from the fresh time.
- Test: `test_ages_are_judged_again_after_a_slow_preflight`.

### 6. Cancel known order ids before reading them: NOT STARTED
- Evidence (docs): cancel is `DELETE /portfolio/events/orders/{order_id}?market_ticker=...` and needs only the id we already hold. Order reads are eventually consistent, so a 404 or error on a read says nothing about whether the order exists. A 404 on cancel does not prove the order is gone. `trading_is_paused` still accepts cancels; `exchange_is_paused` rejects them.
- Problem: `_advance` reads the order first and cancels only when the read works, so a failing read delays an overdue cancel. The exchange-side `expiration_time` (set at entry) is the only backstop.
- Intended fix: in `_advance`, for `resting`/`partial` rows with an `exchange_order_id`, compute `_cancel_reason` first. If there is a reason and the status is not `cancel_requested`, call `_cancel` BEFORE reading, then `_reload` the row and skip the cancel block at the bottom for this cycle. Wrap the read so a `KalshiError` or 404 gives `order = None`. For `cancel_requested` rows read first (otherwise every normal cancel is followed by a second DELETE: cycles are about 20 s and `CANCEL_RECHECK_S` is 15); when a pending cancel's read fails, re-send it.
- Regression tests to add (in `test_trader.py`): (a) an order past its TTL with `rig.ex.inject("GET", "/portfolio/orders/order-1", "status", status=503, code="service_unavailable", times=30)`: `manage()` still sends the DELETE and the order is no longer resting. (b) the normal path sends exactly one DELETE.

### 7. Ask Kalshi what is already on the market: FIXED in 86c8f19
- Evidence (docs): a `client_order_id` is reserved only while its order is open (freed on fill, cancel or expiry), so a wiped database plus the deterministic id `b15:<ticker>:<yes|no>` does not guarantee `order_already_exists`.
- Fix: before an entry `client.list_orders(ticker=ticker)`; any order whose status is not `canceled`, or whose `fill_count_fp` is above 0 (an unparseable count counts as exposure), halts with `unowned_orders` (result `halted`). A failed read goes through `_failure()`, never "treated as empty". The fake now reserves a `client_order_id` only while the order is `resting`.
- Tests: `test_a_lost_database_cannot_double_order`, `test_an_unowned_filled_order_blocks_the_opposite_side_too`, `test_a_cancelled_unfilled_order_on_the_market_is_not_exposure`, `test_an_orders_read_that_fails_is_not_trusted_as_empty`.
- Limit: only the entry's ticker is checked.

### 8a. Fills from orders the bot did not place: NOT STARTED
- Evidence (docs): `GET /portfolio/fills` without `ticker` or `order_id` returns every fill on the account.
- Problem: reconcile compares the fills of this order, so a fill from another order in the window (manual trade, another process) is not noticed.
- Intended fix: in `_reconcile`, `client.list_fills(min_ts=int(created_at.timestamp()) - 10)` with no ticker filter; any fill whose `order_id` is not the bot's halts with `unknown_fill`. Check what `_reconcile` already does for `unknown_fill` first and extend it.
- Regression test: put a fill with another `order_id` into the fake (see `ex.fill` and the `fills` list in `fake_exchange.py`); `manage()` halts `unknown_fill`; a clean run does not.

### 8b. Subaccount scoping: NOT STARTED
- Evidence (docs): balance with `exchange_index` and no `subaccount` sums ALL subaccounts; `/portfolio/orders` and `/portfolio/fills` without it default to ALL; create, cancel and positions default to the primary (0). A key restricted to a subaccount must omit the field or send its locked one (403 `subaccount_is_restricted_by_API_key`).
- Problem: money in a non-primary subaccount passes the balance check while the order goes to the primary, and reads mix subaccounts so reconcile can mismatch.
- Intended fix: optional `KALSHI_SUBACCOUNT` in `risk.Settings` (0..63). Unset = omit the field everywhere (today's behaviour, safe for restricted keys). When set, `KalshiClient(subaccount=...)` sends it on balance, order list, fills and positions reads, in the create body (`order_body(..., subaccount=...)`) and in cancel params, but NOT on `get_order` by id. `trader._default_client` and `check_kalshi.py` pass it. Map the 403 above to a clear hint.
- Regression tests: wire-body tests with and without the field; the strict fake already lists `subaccount` in `FakeExchange.FIELDS`, make it scope balances and orders by subaccount.

### 9. Order accepted but handling failed: PARTLY DONE
- Evidence (docs): 201 means accepted, not resting (check `remaining_count`). A write answered with 408, 5xx or a timeout has an UNKNOWN outcome: never resubmit, read back by `client_order_id`.
- Done in 86c8f19: `_enter_live` wraps `_after_create` in try/except; any exception logs, halts `unexpected_<Type>` and returns `EntryResult("unknown", "unexpected_<Type>")`. The row stays `submitting` and `manage()` resolves it by read-back. Test: `test_a_failure_after_the_order_was_accepted_is_unknown_and_resolved_by_manage`.
- Not done: after `_verify_placed`, `_reload(row)` and derive the result from the verified status: resting, partial or filled gives `placed`; `canceled` gives `rejected` with reason `canceled_on_placement`; an `order_mismatch` problem gives `halted`. Today `_after_create` returns `placed` whenever the read-back finds no mismatch. Update the `EntryResult` docstring and the README status list.
- Regression test to add: `Mutate` the `get_order` reply to `canceled` (or cancel it in the fake between create and read-back); the result must not be `accepted` and the row must not stay `resting`.

### 10. Missing list key is not an empty list: FIXED in fadb795
- Evidence (docs): list replies are objects holding the list under a key. I could not confirm whether an empty list is `[]`, `null` or an omitted key.
- Fix: `_paged` requires the key; `null` means empty; a missing key or non-list raises `KalshiNetworkError("... not trusted as empty")`. Also covers `list_positions`.
- Tests: the list-key tests in `test_kalshi_client.py`. If real empty replies omit the key, the first `check_kalshi.py` run will fail loudly there.

### 11a. Clock skew halts: FIXED in fadb795
- Evidence (docs): the timestamp must be within 30 s of Kalshi's clock; a stale one is 401 `header_timestamp_expired`.
- Fix: `ClockSkewError` classifies as `("halt", "clock_skew")`; the trader halts at once instead of counting errors.
- Test: the slow-clock test (`rig.ex.local_offset = -44.0`) expects an immediate `halted/clock_skew`.

### 11b. Error counts per operation: FIXED in 82c5d8d
- Fix: `Trader._errors` is a dict keyed by client method name. A success clears only that operation's count; `resume()` clears all. `MAX_API_ERRORS` consecutive failures of one operation halt (`repeated_api_errors`). Every live entry now also reads `list_orders`; under the old single counter that success reset a failing balance read's count so it could never halt.
- Tests: `test_a_failing_operation_halts_even_while_other_calls_succeed`; `test_repeated_api_errors_halt_trading` now needs three failures of the same call.

### 12. Post-only cross detection: FIXED in fadb795
- Evidence (docs): a post-only order that would cross is `400 invalid_order` with `details: "post only cross"`; the message alone is just "invalid order".
- Fix: `risk._post_only_cross(exc)` lower-cases `message` and `details` (`_` and `-` become spaces) and requires both "post" and "cross"; classified `("skip", "post_only_would_cross")`. The fake returns the documented shape.
- Tests: the classify cases for the `details` variants in `test_risk.py`.

### 13. Mismatch timer per kind: NOT STARTED
- Problem: `mismatch_since` is one timestamp shared by every kind of mismatch and not cleared when a check passes, so a fills mismatch can inherit a balance mismatch's start time (early or missed `balance_mismatch` halts).
- Intended fix: add `mismatch_kind TEXT` to `trader_orders` and to `_new_row`; `_mismatch` restarts the timer when the kind changes; clear both columns when the fills or balance check passes; `_finish` resets them too.
- Gotchas: `SCHEMA` only has `CREATE TABLE IF NOT EXISTS`, so an existing table needs an idempotent `ALTER TABLE trader_orders ADD COLUMN mismatch_kind TEXT` (PostgreSQL has `IF NOT EXISTS` for it; SQLite does not, check `PRAGMA table_info`). `test_a_new_row_has_every_column_of_the_table` forces `_new_row` to match the table. Grep the tests for `mismatch_since`.
- Regression test: a balance mismatch that clears, then a fills mismatch: the 2-minute clock starts at the fills mismatch, not before; a pass clears the timer.

### 14. `check_kalshi.py` must look at fills after cancel: NOT STARTED
- Evidence (docs): an order object carries `fill_count_fp`; a bid can fill before the cancel lands.
- Problem: after cancelling a test order the check confirms the cancel but not that nothing filled, so a filled test order would go unreported and the next leg would still run.
- Intended fix: after each cancel read the order back; if `fill_count_fp` is above 0, print the position held, stop (no later legs) and exit non-zero.
- Regression test (in `test_check_kalshi.py`): fill the resting 1 cent bid in the fake before the cancel; the check reports the position and does not place the NO leg.

### 15. Key id masking: FIXED in fadb795
- Evidence: design.
- Fix: `mask_key_id` shows `n = min(4, len // 4)` characters at each end, or `***` when `n` is 0, so a short id is never mostly revealed.
- Tests: the masking tests in `test_kalshi_client.py`.

## Gotchas
- This PC's clock was about 44 s slow, so signed calls would be refused and the trader halts `clock_skew`. Run `check_kalshi.py` and the bot on Railway.
- Check commands (Railway): `railway ssh -- python check_kalshi.py` (read-only), then `... python check_kalshi.py --place-test-orders` and type `PLACE-PROD` (or `--confirm PLACE-PROD`); optional `--test-preopen`. Demo: `KALSHI_ENV=demo` and `PLACE-DEMO`. Exit codes 0, 1, 2. The railway ssh/TTY details were never tried.
- `check_kalshi.py` imports no trader, store, bot, feeds or DB driver; an AST test enforces it.
- Integration: `bot.hand_to_trader(decision)` should call `trader.enter_decision(decision)` once per prediction and `trader.manage()` about every 20 s. Prices are dollars 0-1 as Decimal and any field can be None; see README "Calling it from bot.py". Do not edit `bot.py`, `feeds.py` or `store.py` in this branch; the data-capture branch owns them.
- Balance endpoint is limited to 1 call per second; the trader reads it with `force=True` only at entry. Do not poll it.
- Reads use the read host, writes the write host (README and `kalshi_client.py`). Reads are retried inside the client (3 attempts); writes are never retried.
- Config comes from env vars only (`LIVE`, `KILL_SWITCH`, `KALSHI_ENV`, `KALSHI_EXCHANGE_INDEX`, `CONTRACTS_PER_MARKET`, `MIN_ENTRY_CENTS`, `MAX_ENTRY_CENTS`, `MAX_SPREAD_CENTS`, `MAX_SPOT_AGE_S`, `MAX_QUOTE_AGE_S`, `ORDER_TTL_S`, `CANCEL_BEFORE_CLOSE_S`, `DAILY_LOSS_LIMIT`, `MAX_CONSECUTIVE_LOSSES`, `BALANCE_TOLERANCE_CENTS`, `MAX_API_ERRORS`, `MAX_CLOCK_SKEW_S`, plus `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY`). Defaults are in `risk.Settings`; the loss limits are OFF unless set.
- Trader SQL uses `%s` placeholders; the test rig's `rig.sql()` uses `?` on both backends.
- Mutation testing (84 mutants, 82 killed, 2 equivalent) was done at d6f9944 only and not repeated after the fixes.
- Windows PowerShell shows `NativeCommandError` text on stderr for a successful `git push`; verify with `git ls-remote origin hinerboys-kalshi-trading-module`.

## Test commands

From the repo root with Python 3.12 and `pip install -r requirements.txt pytest`:

```
python -m pytest -q -p no:cacheprovider
```
- No services needed. Everything, including `test_trader.py`, runs on SQLite in a temp file. Expect 400 passed, 1 skipped (a test that cannot run on this backend).
- No network: the client takes an injected session (the fake) and an injected clock; paper mode is asserted to make no calls.

PostgreSQL (needs a reachable server where the user can create schemas; each test gets its own schema):

```
$env:TEST_DATABASE_URL = "postgresql://user:password@host:5432/dbname"
python -m pytest -q -p no:cacheprovider test_trader.py
```
- I ran it against PostgreSQL 16.2 from the `pgserver` pip package with a throwaway helper kept outside the repo. Railway's PostgreSQL version was never checked.
- Only `test_trader.py` uses the database.

## Fake exchange quirks (`fake_exchange.py`)
- It mimics `requests.Session.request` and is strict: unknown or missing body fields and wrong formats (price is a 4-decimal dollar string, count a string like `"1.00"`) fail the test. It does not look at the host (read or write). It asserts `allow_redirects is False`, so any wrapper must pass `**kw` through (`Probe` and `Mutate` do).
- Time: `ex.now` is Kalshi's clock; `ex.clock()` is `now + local_offset` and is what the client and trader use; `ex.sleep(s)` advances `now`, so back-offs cost no real time and `ex.sleep(10)` simulates a slow call. It starts at `T0 + 100`. The market `TICKER = "KXBTC15M-26DEC241145-45"` opens at `T0` and closes at `T0 + 900`; the default book has a YES ask of 49, so the 48 cent passive bid rests and a bid at 49 or more crosses.
- Failure injection: `ex.inject(method, endpoint, kind, status=, code=, message=, times=1)`. The client retries reads inside one call, so one injected 503 on a GET is absorbed; use `times=30` to make a read really fail (and `times=3` for one counted error). Writes are not retried.
- A post-only cross returns `400 invalid_order` with `details: "post only cross"`.
- A `client_order_id` is reserved only while the order is `resting` (changed in 86c8f19 to match the docs).
- The fake deducts the cost at placement (a resting 48 cent YES bid takes the balance from 20.00 to 19.52); a NO bid at 46 is sent as a YES `ask` at `0.5400` and costs 46 cents.
- A second balance call within 1 s of fake time returns `429 too_many_requests` (Kalshi's 1 call per second limit).
- Helpers: `ex.creates()`, `ex.calls(method, endpoint)`, `ex.orders`, `ex.resting()`, `ex.fill(order_id, count=None, taker=False, fee="0")`, `ex.set_book(ticker, yes, no)`, `ex.balances[exchange_index]`, `ex.log`.
- Test helpers: `Rig(tmp_path, live=True, client=True, **env)` in `test_trader.py` (with `rig.t` the trader, `rig.ex` the fake, `rig.probe.before` a hook called before each request, `rig.sql`, `rig.order()`, `rig.seed(...)`, `rig.halt_text()`), `enter(t, ...)`, `messages(caplog, event)`; `place(client, outcome, price, cid)` and `Mutate(ex, fn)` in `test_kalshi_client.py`.

## Unverified (needs the owner's key on Railway, or a real run)
- Every authenticated call and its exact reply shape (balance, orders, fills, positions, cancel).
- Whether Kalshi accepts an order on a pre-open (`initialized`) market (`--test-preopen` answers it).
- Whether a resting order's cost is held out of the reported `balance`; settlement credit timing against `finalized`.
- Whether empty list replies are `[]`, `null` or an omitted key (the client fails closed on a missing key).
- Whether sending `subaccount` explicitly is accepted (not implemented, see #8b).
- That `exchange_index: 2` and `post_only` with `self_trade_prevention_type: "taker_at_cross"` are accepted together as sent.
- PostgreSQL after the 86c8f19 schema change; Railway's PostgreSQL version.
- A late decision passed to `enter_decision` is judged only on its own timestamps.
