# BTC 15 Bot

Kalshi BTC 15-minute market predictor, rebuilt around the Mastermind points scorer (`scoring.py`).
Paper only unless trading is explicitly turned on (see "Trading" below): with none of the trading variables set it places no order and writes no order row. No strategies carried over from the old bot; tuning constants are starting values to re-tune on new data.

Run tests: `pip install -r requirements.txt pytest pgserver && python -m pytest -q -rs`. Several test modules run real SQL on PostgreSQL: they use `TEST_DATABASE_URL` (any server you can create schemas on; one schema per test, dropped afterwards) or, when that is unset, a private server from the `pgserver` package. With neither, those tests are skipped, not faked, so read the `-rs` lines: a green run with skips has not tested the database. `test_trader.py` runs on sqlite unless `TEST_DATABASE_URL` is set (one test in it is skipped then), so run the whole suite on PostgreSQL before relying on it (the production database is PostgreSQL). To get a URL from `pgserver`: `python -c "import pgserver; print(pgserver.get_server(r'<an empty folder outside the repo>', cleanup_mode=None).get_uri())"`, then set `TEST_DATABASE_URL` to what it prints and run the tests again. No test uses the network or a Kalshi key.

## Run
- Python is pinned to 3.12 in `.python-version` (also read by Railway Railpack).
- `pip install -r requirements.txt`, set `DATABASE_URL` (Railway Postgres), then `python bot.py`.
- Railway: new project, new Postgres, `Procfile` runs `bot.py` as a worker. The predictor needs no Kalshi keys (public read-only data); placing orders and `check_kalshi.py`'s login and balance checks do (see "Trading").
- Each Kalshi `KXBTC15M` market gets one prediction ~1 minute after it opens (UP / DOWN / STAY), graded against Kalshi's official result. STAY is not graded.
- **Deploying a version that adds columns or tables.** The first start runs a one-time, idempotent schema upgrade (see "Data capture"). Stop the old running instance before the first deploy of this version: it can leave a session that is idle inside a transaction, and that session can delay the one-time `ALTER TABLE` by up to about 45 seconds (the upgrade retries for that long; if the old session still holds its lock after that, start-up fails with a lock error and Railway restarts the worker). Nothing is lost either way, and later deploys take no table locks.

## Deploy log
The deploy log shows live trading: `trade hook`, `trade rules` and `trade totals` at start, then per market `trade signal` (including requested contracts) or `trade skip`, and the trader's `trade paper`, `trade order`, `trade fill`, `trade cancel`, `trade reconcile`, `trade result` and `trade totals` lines. Mastermind's per-market `prediction` and cycle record are logged at DEBUG. The short INFO cycle line appears from 15 seconds before through 15 seconds after the current market becomes eligible for prediction (normally open+45 through open+75 seconds), or whenever a prediction is made, skipped or graded; otherwise it is DEBUG. Warnings, errors, capture and trade logs are unchanged. Predictions remain stored and available in `python report.py`.

## Data capture
Besides predicting, the bot records what the market looked like around each open, so entry rules can be judged on real data. It runs in its own thread (`capture.py`) with its own connection, apart from the 20 s predict and grade cycle, uses only public read-only Kalshi and Coinbase data (no key) and places no order.

- **`snapshots`**: one row per poll, from 5 s before each open to 120 s after it (about once a second, every 0.25 s from 1 s before to 3 s after the open). Columns: `ticker`, `kind` (`open` for the capture loop, `decision` for the row stored with each prediction), `captured_at`, `seconds_from_open`, the top of the YES book (`yes_bid`, `yes_bid_size`, `yes_ask`, `yes_ask_size`, `spread`, five levels per side in the JSON column `depth`, `book_ms` read latency), `spot` (Coinbase BTC-USD, `spot_time`, `spot_age_s`), `strike`, `strike_known`, `strike_distance` (spot minus strike, positive means BTC is above the strike) and `error`. Prices are dollars from 0 to 1; sizes are contracts. About 13 thousand rows a day (96 markets of roughly 138 rows).
- **`skip_log`**: why a market got no prediction (`ticker`, `reason`, `detail`, `first_at`, `last_at`, `n`).
- **`model_versions`**: one row per scorer version and its parameters; `predictions.model_version` points at it.
- **New columns on `markets`**: `first_seen_at`, `strike_seen_at`, `settled_seen_at`, `expiration_value` (the settlement value, the 60 s average at the close, which is also the next market's strike).
- **New columns on `predictions`**: `model_version`, `seconds_since_open`, `spot`, `spot_time`, `spot_age_s`, `strike`, `strike_distance`, `yes_bid`, `yes_ask`, `yes_bid_size`, `yes_ask_size`, `spread`, `book_at`, `volume`, `open_interest`, `score_total`, and the inputs of the score: `d300`, `d600`, `d900`, `d1800`, `d3600` (price changes over 5, 10, 15, 30 and 60 minutes, in dollars) and `range_pct` (60-minute range, percent). Rows written before the upgrade keep NULL in every new column.
- The upgrade is additive and idempotent (`store.migrate`): it adds only what is missing, drops and rewrites nothing, and an older bot can run beside it while a deploy rolls over.
- Optional variables: `CAPTURE_ENABLED` (default on; `0`, `false`, `no` or `off` turns the capture thread off, predictions carry on) and `KALSHI_READ_BASES` (comma separated read hosts, tried in order; default `https://external-api-read.kalshi.com/trade-api/v2` then the legacy `https://api.elections.kalshi.com/trade-api/v2`).
- `CAPTURE_LATE_INTERVAL_S` is off when unset or `0`. Set it to a whole number from 5 to 900 (for example `5`) to capture the same book, spot and strike fields at that interval after the existing open/scan window, until the market closes. Late capture runs independently of the next market's pre-open capture, skips missed slots and skips rate-limited hosts until their backoff expires; missing observations are not filled in. It starts after a captured open window, not retroactively after a restart. Separate `capture` summary lines include `late rows`; extra polling increases API traffic and storage. Invalid values log an error and disable late capture without disabling the existing open capture.
- Predictions remain stored in the database; per-prediction log lines are DEBUG only. Trade hook outcomes include direction, spot, strike and distance.
- Each cycle lists open markets once. Settled markets are fetched in a separate thread only if the stored latest result predates the most recent 15-minute close; completed reads are applied on a later cycle. An idle startup defers that fetch to a later cycle; idle checks also wait until 20 s after the open and are retried at most once per 60 s. A pending prediction skips starting a settled fetch, and an in-flight fetch cannot block the cycle. If the latest result is missing, the scorer uses the previously stored results and grading catches up later. This can change a scorer signal when a result is delayed, but does not change the scoring or trading rules. Once the latest result is stored, late changes to older results may wait until a later refresh. Capture normally resolves by ticker (listing only as a fallback); trader housekeeping reads individual tickers. Public read hosts still rotate on failures; a 429 moves that host after available hosts for a backoff of up to 120 seconds, or longer for `Retry-After`, capped at 300 seconds. A throttled host is still tried if earlier hosts fail; if all are throttled, the earliest available is tried first. Reads never sleep for backoff, and order books are not cached. A successful fallback logs `kalshi host recovered | via=... | path=...`; exhaustion logs `kalshi market read failed | path=... | all hosts failed`.
- Quality check: each market's window should hold about 138 rows with few or no `error` values, and `strike_known` should turn true early in the window (when it does is exactly what this data shows): `SELECT ticker, count(*) AS rows, count(*) FILTER (WHERE error IS NOT NULL) AS errors, min(seconds_from_open), max(seconds_from_open), min(seconds_from_open) FILTER (WHERE strike_known) AS strike_after_s FROM snapshots WHERE kind = 'open' GROUP BY ticker ORDER BY ticker DESC LIMIT 10;`

## Results report

Run `python report.py` with `DATABASE_URL` set, or `python report.py --database-url sqlite:///path/to/results.db`.
It opens the existing database read-only, uses a consistent snapshot, makes no exchange calls, imports no trader code,
and does not create tables or grade predictions. Missing optional tables are named in the output.

Daily (America/Los_Angeles) and overall output includes predictions by decision, graded UP/DOWN accuracy
(STAY and ungraded calls excluded), orders by mode/status, filled order count, dollar cost/fees/net P&L and
filled live win rate (positive net P&L divided by filled live orders with known P&L). Pending P&L and unknown
cost/fee/P&L counts are explicit; known totals are not estimates of pending fills. Orders and their eventual P&L
are attributed to entry day (`created_at`), predictions to decision day. Mode/direction breakdowns show profit
for UP and DOWN separately; the historical `TRADE_SIGNAL` selector is not stored, so these cannot compare
`scorer` with `spot_vs_strike`.

Existing `skip_log` counts are prediction/capture skips, not trade skips. Repeated counts are attributed to the
first occurrence day because that table stores only first/last timestamps and an accumulated count. Trade skip
reasons are only in logs. A minimal future additive persistence option is a separate `trade_decisions` table with
ticker, decision timestamp, signal selector, direction, status and reason, written by the hook. It is deliberately
not implemented here: no new database writes or trading-schema semantics are introduced.

## Trading (real money: off unless you turn it on)

Files: `kalshi_client.py` (signed Kalshi REST), `risk.py` (the rules), `trader.py` (entry, cancel, reconcile, plus a small CLI), `live_hook.py` (the bridge from `bot.py`: which signal is traded and when), `check_kalshi.py` (connection check). `fake_exchange.py` is a strict local stand-in for Kalshi that the trading tests use. `bot.py` calls the trader only through `live_hook.py`, described under "Calling it from bot.py".

**Safety model.** Automated entries require a signal: `TRADE_SIGNAL` is off by default. With a signal and without `LIVE`, the trader only records the intent in the database (`mode = 'paper'`). A live entry needs `LIVE=1`, credentials, no kill switch and no halt. It is sent from `Trader._enter_live` after the intent is written, at most once per market and one market at a time. Entries are expiring, non-post-only limit orders at the chosen side's ask plus any configured buffer, capped at the entry maximum. Separately, [manual trade auto-sell](#manual-trade-auto-sell) is opt-in. Missing or invalid data never authorizes a live write.

### The rules (environment variables)
Unset means the default shown. An invalid value is an error that names the variable (`enter()` returns `error` and sends nothing, and `check_kalshi.py` stops; for the three variables read by `live_hook.py`, trading stays off and the error is logged); it never silently falls back to a default. With none of these set, a deploy behaves exactly like the paper predictor and places and records no order.

| Variable | Default | What it does |
|---|---|---|
| `TRADE_SIGNAL` | `off` | Which direction is traded (read by `live_hook.py`). `off`: the trader is never asked for an order. `scorer`: the bot's own UP, DOWN or STAY decision, unchanged. `spot_vs_strike`: UP when BTC is above the market's strike, DOWN when below, and no trade when the strike is unknown or BTC is within `SPOT_STRIKE_MIN_DISTANCE` of it. Case and spaces are ignored; any other value counts as `off` and is logged as an error naming `TRADE_SIGNAL`. STAY never reaches the trader. |
| `ENTRY_MODE` | `single` | `single` keeps the existing prediction-driven entry. `scan` uses capture observations and requires `TRADE_SIGNAL=spot_vs_strike` and `CAPTURE_ENABLED`; the prediction no longer triggers an order. Invalid modes disable entries. |
| `LOCKOUT_START_S`, `LOCKOUT_END_S` | `5`, `60` | In scan mode, monitor from start through end in whole seconds after open. Start must be at least 0 and less than end; end is at most 840. |
| `LOCKOUT_INTERVAL_S` | `5` | Whole seconds between lockout checks, at least 1. Checks begin at `LOCKOUT_START_S` and repeat through the last interval at or before `LOCKOUT_END_S`. |
| `LOCKOUT_MAX_CENTS` | `MAX_ENTRY_CENTS` | Whole cents from 1 to 99. In scan mode, an ask above this threshold at a scheduled lockout check skips the market. Leave unset to use the entry cap; an invalid value disables scan entries. Does not change the entry price band. |
| `BUY_MARKS_S` | `60` | Comma-separated, increasing whole seconds after open at which an entry may be attempted, each at most 840 and `MAX_SECONDS_SINCE_OPEN`. Marks need not coincide with lockout checks. An invalid schedule disables entries. |
| `SPOT_STRIKE_MIN_DISTANCE` | `15` | Dollars, a number above 0. With `spot_vs_strike`, a gap smaller than this (BTC minus strike, either sign) is not traded; exactly this much is. A value that is not a number above 0 turns trading off and is logged as an error naming the variable. |
| `MAX_SECONDS_SINCE_OPEN` | `180` | Seconds, a number above 0. A decision made later than this after the market opened (or without a known age) is skipped: `trade skip \| reason=late_decision \| ticker=...`. This stops a restart or an outage from trading a market that opened long ago. An invalid value turns trading off, logged as above. |
| `LIVE` | off | Exactly `1` places real orders. Unset, empty or `0` is paper. Anything else (including `true`, `yes`, `on`) is an error and the trader refuses to run, so a typo never trades. |
| `KILL_SWITCH` | off | Any value except empty, `0`, `false`, `no` or `off` blocks entries and cancels resting orders. |
| `KALSHI_ENV` | `prod` | `prod` or `demo`. Demo and prod keys and money are separate. |
| `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY` | unset | The API key, with read and write permission. The private key is the PEM text (real line breaks, or written as `\n`, with or without quotes). Never a file in the repo, never logged. Ed25519 and RSA keys both work. |
| `KALSHI_EXCHANGE_INDEX` | `2` | Exchange shard of `KXBTC15M` (Crypto & Commodities). The money must be on this shard; API orders do not move funds between shards. |
| `KALSHI_SUBACCOUNT` | unset | Only if the account uses subaccounts. Unset sends no `subaccount` field on any request (the primary account, or the one a restricted key is locked to). A whole number from 0 to 63 is sent on every balance, order, fill and position read, on each new order and on each cancel, so the funds check, the order, its fills and its payout are all in that one subaccount (`0` is the primary one, named explicitly). Plain digits only; anything else is an error naming the variable. Kalshi sums every subaccount when a balance read leaves the field out, so money in a non-primary subaccount can look available while the order goes to the primary. A key locked to one subaccount must leave this unset or name its own: naming another is a 403 and halts trading as `subaccount_restricted`. |
| `CONTRACTS_PER_MARKET` | `1` | Requested contracts per order for either signal, a whole number from 1 to 2,147,483,647 (the database integer limit). The former 3-contract request and 50-contract setting limit are removed. A balance too small for the requested size reduces the order to what it can cover, including the taker fee; below 1 contract it halts as `insufficient_funds`. Kalshi may impose its own limits. |
| `MIN_ENTRY_CENTS`, `MAX_ENTRY_CENTS` | `40`, `60` | Inclusive price band for every entry, in the price of the contract being bought. Legacy `MAX_ENTRY_CENTS_STRONG` and `STRONG_TAKER` variables are ignored. |
| `ENTRY_BUFFER_CENTS` | `0` | Whole cents from 0 to 99 added to an eligible observed ask, capped at `MAX_ENTRY_CENTS`, to set the taker limit. With `2`, for example, an eligible 64-cent ask uses a limit of 66 cents, or the cap if lower. This can increase the actual paid price and does not guarantee a fill. |
| `MAX_SPREAD_CENTS` | `2` | Widest YES-book spread (ask minus bid) it will trade. |
| `MAX_SPOT_AGE_S`, `MAX_QUOTE_AGE_S` | `15`, `5` | Oldest BTC price and Kalshi quote, in seconds, it will act on. An age that is not passed in is refused. |
| `ORDER_TTL_S` | `45` | Cancel an unfilled order after this long. The same expiry is sent to Kalshi, so the order dies even if this process does. |
| `CANCEL_BEFORE_CLOSE_S` | `30` | No order rests within this many seconds of the close, and no entry is made with less than this plus 30 s left. |
| `DAILY_LOSS_LIMIT` | off | Optional, in dollars. No new entries for the rest of the US Eastern day once the day's realised live P&L is at or below minus this. |
| `MAX_CONSECUTIVE_LOSSES` | off | Optional. Halts after this many losing trades in a row, until `python trader.py resume`. |
| `BALANCE_TOLERANCE_CENTS` | `5` | Reconcile: how far the balance may differ from the books (plus 1 cent per contract for rounding). |
| `MAX_API_ERRORS` | `3` | Unexplained API errors or timeouts in a row before a halt. |
| `MAX_CLOCK_SKEW_S` | `10` | Refuse to send signed requests when this machine's clock is further than this from Kalshi's (Kalshi's own limit is 30 s). |
| `DATABASE_URL` | (existing) | Postgres for the `trader_*` tables. |

There is no loss-based halt unless you set `DAILY_LOSS_LIMIT` or `MAX_CONSECUTIVE_LOSSES`. The integrity halts below are always on.

A live entry must pass every one of these, in this order. The first failure is logged as `trade skip | reason=...` and nothing is sent:
1. Direction is `UP` or `DOWN`. Every price is a whole number of cents from 1 to 99 (`0.48` is refused; pass `48`).
2. The YES book has a bid and an ask, is not crossed, and its spread is at most `MAX_SPREAD_CENTS`.
3. The ask price is inside the `MIN_ENTRY_CENTS`–`MAX_ENTRY_CENTS` band.
4. The BTC price age and the Kalshi quote age are given and fresh enough.
5. The ticker is a `KXBTC15M` market with enough time left; no kill switch or halt; no earlier attempt on this market; no other live market still open or unreconciled; the optional loss limits.
6. Checked against Kalshi just before sending: the market is `active`, on the configured shard and closes in time, and the shard balance covers the cost. The balance check reserves the limit-price cost plus `ceil(0.07 * contracts * price * (1 - price))` dollars rounded up to a cent. Actual fill fees are read during reconciliation.

Eligibility uses the observed ask, not the buffered limit. The order log reports `observed_ask_cents` and `price_cents` (the submitted limit); fills and settlement use actual exchange fill prices and fees.

For `price_out_of_band`, the skip log also shows the outcome, taker entry, checked contract price, YES bid and ask, applicable minimum and cap in cents, and whether the price was `below_min` or `above_cap`.

In `ENTRY_MODE=scan`, each scheduled lockout check and buy mark reuses the capture loop's book and spot. If the selected side's ask exceeds `LOCKOUT_MAX_CENTS` at a lockout check, `scan_lockout` skips the market permanently. At the first configured buy mark with a sufficiently large gap and a price within the `MIN_ENTRY_CENTS`–`MAX_ENTRY_CENTS` band, the bot makes one entry attempt through the existing trader and its guards. A buy mark before the first lockout check can trade without prior lockout checks; a mark after the lockout end is still subject to the normal entry band. If no mark qualifies, it logs `scan_no_qualifying_entry`. A missed or late check, missing or stale data, or a late entry attempt skips the market instead of assuming no lockout occurred. In particular, restarting after the first scheduled check or mark skips that market. No extra per-check Kalshi reads are added; capture may run longer if the lockout window or a buy mark exceeds 120 seconds.

For example, `ENTRY_MODE=scan`, `LOCKOUT_START_S=15`, `LOCKOUT_END_S=60`, `LOCKOUT_INTERVAL_S=15`, and `BUY_MARKS_S=60` check at 15, 30, 45, and 60 seconds and only attempt an entry at 60 seconds. These rules do not guarantee a profitable outcome.

The fee reserve assumes a 0.07 multiplier and the order's limit price; actual exchange fees and rounding may differ, including on partial or better-priced fills. The exchange may reject an order if its required funds exceed the estimate. Verify the current market's fee schedule before enabling live entries.

### UP and DOWN on the wire
Kalshi's order API (`POST /portfolio/events/orders`) always describes the YES leg: `bid` buys YES at `price`; `ask` sells YES at `price`, which is the same as buying NO at 1 minus `price`.

| Direction | Buys | `side` | `price` | Example, limit 48 cents |
|---|---|---|---|---|
| `UP` (BTC at or above the strike) | YES | `bid` | the limit | `bid`, `0.4800` |
| `DOWN` | NO | `ask` | 100 minus the limit | `ask`, `0.5200` |

Every order is read back from Kalshi (`outcome_side`, `book_side`, both prices, size). Any difference from what was sent halts trading and cancels the order. `check_kalshi.py --place-test-orders` proves the mapping on the real exchange with 1 cent orders before any real trade.

### Check the Kalshi connection
Run it on Railway, not on a PC: Kalshi rejects signed requests more than 30 s off its clock, and a PC clock that has drifted (this one was 44 s slow) makes the check stop with a clear message instead. The check never prints the key.

    railway ssh -- python check_kalshi.py
    railway ssh -- python check_kalshi.py --place-test-orders
    railway ssh -- python check_kalshi.py --place-test-orders --test-preopen

- Default (dry run): clock offset against Kalshi, shard status, login and balance (total and shard 2), resting orders, recent fills, positions, the open `KXBTC15M` market and its order book. It then prints, without sending, the exact requests `--place-test-orders` would make. Without a key it still runs the public checks and warns that login and balance were skipped.
- `--place-test-orders`: after you type `PLACE-PROD` (`PLACE-DEMO` with `KALSHI_ENV=demo`; or pass `--confirm PLACE-PROD` when the shell cannot take typed input), it rests a 1 cent YES bid for 1 contract, reads it back (resting, side `bid`, price `0.0100`), cancels it and confirms the cancel and that its `fill_count_fp` is 0; then the same for a 1 cent NO bid (side `ask`, price `0.9900`). At most about 2 cents is at risk. Each test order also expires by itself after 3 minutes, and cleanup runs in a `finally` block, so a crash cannot leave one resting. If a test order fills before the cancel lands (status `executed`, or `canceled` with a `fill_count_fp` above 0, or a fill count that cannot be read), the check prints `POSITION HELD` with the contracts bought, sends no further order and exits 1.
- `--test-preopen`: also tries the same 1 cent bid on the next market while it is still `initialized`, and reports whether Kalshi accepts it (not known in advance).
- Exit status: 0 everything passed, 1 something failed (read the `[FAIL]` lines; a filled test order is one of them), 2 a test order may still be resting (cancel it in Kalshi by hand).
- `KALSHI_ENV=demo` checks the demo exchange with a demo key.
- Do not run `--place-test-orders` while live trading is on.
- The first output line shows the key id, masked (`abcd...wxyz`). If it says `(not set)`, the SSH shell does not see the service's variables (not verified here); then run it locally with `railway run python check_kalshi.py` after fixing the PC clock (`w32tm /resync` as Administrator). Both `railway ssh` and `railway run` are untested here.

### Going live
Paper first, then the connection check, then real money. Every step is a Railway variable change plus a redeploy; no code change is needed.
1. In Kalshi, create a new API key with read and write permission. Keep the key id and the private key; they go only into Railway variables, never into the repo or a chat.
2. Railway, worker service, Variables: set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY` (the whole PEM, BEGIN and END lines included). Leave `LIVE` unset. If the Kalshi account uses subaccounts, see `KALSHI_SUBACCOUNT` above.
3. Choose the signal: set `TRADE_SIGNAL` to `scorer` or `spot_vs_strike` (with `spot_vs_strike`, also `SPOT_STRIKE_MIN_DISTANCE` if 15 dollars is not what you want). Leave `LIVE` unset and redeploy. This is the paper shadow run: for each market the log shows `trade signal | ... | result=paper` (or `trade skip | reason=...` saying why not), `trader_orders` gets a row with `mode = 'paper'`, and nothing is sent to Kalshi. The deploy log shows `trade hook | TRADE_SIGNAL=scorer | MAX_SECONDS_SINCE_OPEN=180 | mode=paper | kalshi_key=set` and the full list of rules (`trade rules | ...`). Watch a few markets that way and read the rows (see "What is stored and logged").
4. Run the connection check on Railway (see "Check the Kalshi connection"): first read-only, then `--place-test-orders`. Fix every `[FAIL]` first.
5. Set `LIVE=1` and redeploy. The default size is 1 contract, every entry is limited to 40–60 cents, and there is one order per market. The log line `trade hook | ... | mode=live` confirms the setup. A real order still needs every guard to pass.
6. Watch the first market in the logs: `trade signal`, `trade order`, `trade fill`, `trade cancel`, `trade reconcile`. Both signals request `CONTRACTS_PER_MARKET` contracts regardless of gap; the fee-aware balance check may reduce that count.

### Stopping it
- `railway ssh -- python trader.py kill` sets a database kill flag. It is checked on every entry and every `manage()` call, which cancels what is resting. Undo with `python trader.py unkill`.
- Set `TRADE_SIGNAL=off` and redeploy to stop automated entries; set `MANUAL_AUTO_SELL_ENABLED=0` to stop the separate manual exit worker. Bot orders already on Kalshi are still cancelled, refreshed and reconciled.
- Or set `KILL_SWITCH=1` (or `LIVE=0`) in the Railway variables and redeploy. The new process refuses entries and cancels leftover resting orders on its first `manage()` call.
- Last resort: delete the API key in Kalshi. The bot can then neither send nor cancel anything, so also cancel whatever is resting in Kalshi.
- Backstop: every live order carries an expiry on Kalshi's side (`ORDER_TTL_S`, and never later than `CANCEL_BEFORE_CLOSE_S` before the close), so a dead bot cannot leave an order resting into the close.

`python trader.py status` prints the mode, settings (no secrets), kill and halt state, open orders, the last 10 orders and today's live P&L. `python trader.py halt "reason"` halts by hand and `python trader.py resume` clears a halt (and restarts the consecutive-loss count). `python trader.py manage` runs one `manage()` cycle.

### Manual trade auto-sell

Set `MANUAL_AUTO_SELL_ENABLED=1`, `LIVE=1`, and explicitly set `KALSHI_SUBACCOUNT` (`0` for primary). `TRADE_SIGNAL=off` allows manual exits without bot entries. Leave the feature flag unset or `0` to keep the original behavior. Run this service on one live worker per account and database.

1. Place the trade yourself in Kalshi. In the deployed worker's account and database environment, run `python trader.py approve-manual <kalshi-order-id>` for each manual order that contributes fills, including manual reductions. Kalshi's documented API does not identify app or website orders, so a client ID alone is not approval. The worker logs unapproved order IDs during evaluation. Approval is not an order and does not clear a halt.
2. The worker discovers positions approximately every 30 seconds, then evaluates eligible positions approximately every 5 seconds in the exit window. It won't sell while the market has unresolved or working orders, unknown fills, mismatched holdings, or possible bot exposure. Entry and existing order management have priority; rate limits and stale or missing inputs can cause the worker to miss an exit.
3. In the final window, the held side's bid must first reach the arm threshold. After that, the bot holds only while BTC is strictly more than the configured gap beyond the strike in the held side's favor and the bid is at least the arm threshold. Otherwise it sends an immediate-or-cancel, reduce-only sell at the held side's bid. A bid below the floor at the exit trigger leaves the position to settlement; a position that never arms also settles normally.

| Variable | Default |
|---|---:|
| `MANUAL_AUTO_SELL_ARM_CENTS` | 95 |
| `MANUAL_AUTO_SELL_GAP_USD` | 100 |
| `MANUAL_AUTO_SELL_WINDOW_S` | 300 |
| `MANUAL_AUTO_SELL_FLOOR_CENTS` | 85 |

`KILL_SWITCH`, database kill/halt flags, and `LIVE=0` block new exits. An ambiguous IOC is never resubmitted: its intent survives restarts, and a fresh IOC for residual size is possible only after matching the prior terminal order and fills. Check `python trader.py status` for pending exits and use the `manual exit` log to identify the order. A read-back that never establishes the outcome leaves auto-sell paused on that ticker.

Approved manual fills are recorded separately and no longer treated as `unknown_fill`. Approval does not waive bot balance checks. Kalshi's documented balances do not identify a complete, exact sequence of cash movements between two reads; the bot does not guess an adjustment. A manual trade that changes available cash while a bot trade is reconciling can therefore still cause `balance_mismatch`. If that happens, inspect the account and logs before resuming; leaving automated entries off avoids overlapping bot balance reconciliation.

### Halts (always on)
Trading stops, resting orders are cancelled and nothing new is sent until `python trader.py resume`. The reason is in the log (`trade halt | reason=...`) and in `trader.py status`.
- Credentials or permission rejected (401, 403), a key locked to a different subaccount than `KALSHI_SUBACCOUNT` names (`subaccount_restricted`), a bad configuration, not enough money (`insufficient_balance`, `insufficient_shard_balance`), or this computer's clock being more than `MAX_CLOCK_SKEW_S` off Kalshi's (`clock_skew`: signed requests would be refused, so nothing is signed).
- `MAX_API_ERRORS` unexplained errors or timeouts in a row from the same call (a success of a different call does not reset the count), or any API error it does not recognise.
- Before every live entry it asks Kalshi for the orders on that market. An order there that is not cancelled-with-nothing-filled and that this bot's database did not write (a wiped database, another process) halts trading (`unowned_orders`).
- An order whose side, price or size read back differently from what was sent (`order_mismatch`), an order status it does not know, or a cancel that will not take.
- Reconcile, after every market, checks the fills and the balance against the books. It reads every fill on the account from just before the order was created (`MAX_CLOCK_SKEW_S` plus 5 s, so 15 s by default) onward, whatever the market. A fill belonging to another order ID halts at once (`unknown_fill`) unless the manual exit feature is enabled and verifies its ownership. Other halts include fills that do not add up, a balance that stays off by more than the tolerance for 2 minutes (`balance_mismatch`), or a filled market still unsettled 10 minutes after the close. The 2-minute grace period is kept per mismatch kind (`trader_orders.mismatch_kind`). With `KALSHI_SUBACCOUNT` set, only that subaccount's fills are read.
- Optional: `MAX_CONSECUTIVE_LOSSES`.

An order whose outcome is unknown (timeout, 5xx) is never sent again. `manage()` looks it up by its `client_order_id` (`b15:<ticker>:<yes|no>`, the same every time for a market and side) and resolves it.

### Calling it from bot.py
The wiring is in place; nothing in `bot.py` needs editing. Two calls reach the trader, both through `live_hook.py`:

- `bot.hand_to_trader(decision)` runs once per newly saved prediction (UP, DOWN or STAY), at open+60..80 s, after the prediction and its decision snapshot are stored, and calls `live_hook.on_decision(decision)` with the hook's dict (documented in `bot.hand_to_trader`: `ticker`, `decision`, `seconds_since_open`, the book, `spot`, `strike`, `strike_distance` = spot minus strike, the scorer's inputs and so on). `on_decision` checks, in this order: `TRADE_SIGNAL` is not `off`; `seconds_since_open` is known and at most `MAX_SECONDS_SINCE_OPEN` (else `trade skip | reason=late_decision | ticker=...`); the signal gives UP or DOWN (else `trade skip | reason=stay`, `no_strike` or `near_strike`; STAY never reaches the trader). Then it calls `trader.enter_decision` with a copy of the dict whose `decision` is the chosen direction, so the hook's own dict is never changed, and logs one line: `trade signal | ticker=... | signal=... | direction=... | contracts_requested=default | entry=taker | cap=60 | spot=... | strike=... | strike_distance=... | result=<status>`. `default` means `CONTRACTS_PER_MARKET`; the submitted size appears in the order log. Everything after that (the book, the ages, the price band, the spread, the balance, the kill switch) is the trader's and `risk.py`'s call.
- `bot.cycle` runs the predict and grade pass and then `live_hook.manage()`, which calls `trader.manage()` exactly once per cycle (every 20 s), every cycle, whatever `TRADE_SIGNAL` is, so orders already on Kalshi keep being cancelled, refreshed and reconciled after the signal is switched off. It runs even if the predict and grade pass raised. `bot.main()` calls `live_hook.startup()` once, which logs the signal, the mode (`paper`, `live`, `invalid_settings` or `trader_unavailable`), whether the Kalshi key variables are set (never their values) and the rules.

`trader` is imported lazily inside a `try`, and every `live_hook` entry point catches `Exception`, so a missing package or a bug in trading code is logged (the import error at once, then every 15 minutes) and predictions, grading and capture carry on. With `TRADE_SIGNAL` off, `manage()` makes no network call; on its first call it creates the empty `trader_*` tables. The hook runs inside the 20 s cycle, so a live entry (a handful of HTTP calls, each limited to 5 s to connect and 15 s to answer, reads retried twice) delays predictions and grading while it runs, and a Kalshi outage can delay a cycle; the expiry sent with each order still protects it.

`enter_decision` reads only these keys. Everything else in the dict (`spot`, `strike`, the sizes, `spread`, the scores) is ignored.

| Key | Meaning and unit | When it is missing or unusable (nothing is sent, the market is skipped with this reason) |
|---|---|---|
| `ticker` | market ticker, must start with `KXBTC15M-` | `wrong_series` |
| `decision` | `"UP"` buys YES, `"DOWN"` buys NO, `"STAY"` does nothing; case and spaces are ignored | `STAY`: `stay`; anything else, including `None`: `bad_direction` |
| `yes_bid`, `yes_ask` | best YES bid and ask in **dollars strictly between 0 and 1** (Decimal, float, int or text). A sub-cent price is rounded against us: the bid down, the ask up | `None` (unreadable book or an empty side): `no_quote`. A number outside 0..1 (so cents such as 47 by mistake), NaN or non-numeric text: `bad_price`. Then the usual guards: `crossed_book`, `spread_too_wide`, `price_out_of_band` |
| `book_at`, `decided_at` | when the book was read and when the decision was made, on the bot's corrected clock (aware datetime, ISO text or Unix seconds). The quote's age is `decided_at - book_at` | either one `None` or unparsable, or `book_at` after `decided_at`: `quote_age_unknown`. Older than `MAX_QUOTE_AGE_S`: `quote_stale` |
| `spot_age_s` | age of the BTC price in seconds (float, int or Decimal) | `None` or not a number: `spot_age_unknown`. Older than `MAX_SPOT_AGE_S`: `spot_stale` |
| `close_time` | market close (aware datetime, ISO text or Unix seconds); optional | `None` skips only this check. If it is given and closer than `CANCEL_BEFORE_CLOSE_S + 30` s: `too_close_to_close`. Live trading also reads Kalshi's own close time |

Every entry is a non-post-only limit order based on the chosen side's ask: `UP` uses `yes_ask`; `DOWN` uses `100 - yes_bid` cents. The optional buffer is added to that ask, up to the cap. It may fill immediately or rest until cancelled or expired. The configured band applies to the observed ask for both directions. Call it right when the decision is made, from the bot's own loop and one thread, not from a queue: the ages are measured as of `decided_at`, so a decision handed over late is still judged on its own timestamps. A skip returns at once and a paper entry makes no network call. A live entry makes a handful of HTTP calls (market, balance, order, read-back; each limited to 5 s to connect and 15 s to answer), typically about a second in total.

`enter_decision` and `enter` return an `EntryResult` and never raise. Read `result.status`: `placed` (live order accepted; the read-back shows it resting, part filled or filled), `paper` (recorded, nothing sent), `skipped` (a guard said no, see `result.reason`; safe to call again next cycle), `halted` (kill switch or halt), `rejected` (Kalshi refused the order, or cancelled it the moment it was placed with nothing filled, reason `canceled_on_placement`; the market is done), `unknown` (the order may exist, for example an accepted order the read-back could not confirm; `manage()` resolves it; do not enter again), `error` (nothing sent: database, credentials or invalid settings; `result.reason` says which). `result.accepted` is true for `placed` and `paper`.

If the caller already has whole-cent numbers it can call `trader.enter(ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask, close_time=None)` instead. Prices there are whole cents (an int or an integral float; 0.48 is refused), `best_bid` and `best_ask` are the YES book, and `limit_price_cents` is the caller-supplied reference price before the buffer (the YES price for `UP`, the NO price for `DOWN`). The log's `observed_ask_cents` field is that supplied reference; direct callers must supply the actual ask if that interpretation is desired. The ages are the caller's own. `trader.passive_limit(direction, best_bid, best_ask)` remains available as a helper for calculating a resting bid, but the bot's configured entry path does not use it.

- `manage()` cancels orders that are due (TTL, close, kill switch, halt), refreshes live orders, and reconciles finished ones. A due cancel is sent before the order is read, so a read that fails or hangs cannot delay it. It never raises and makes no network call when there are no live orders, so call it every cycle. Kalshi itself also cancels each order at the expiry it was sent with (the TTL, or `CANCEL_BEFORE_CLOSE_S` before the close if that is sooner), so a stopped bot cannot leave an order resting.
- A market gets one attempt: a rejected, cancelled or expired order is not retried.
- Paper mode doubles as a shadow run: with `LIVE` unset every `enter_decision` call writes a `trader_orders` row (`mode = 'paper'`) or logs why it skipped, and no request is made. Run it that way on Railway first and read the rows and `trade skip` lines before setting `LIVE=1`.

### What is stored and logged
Created on first use (`manage()` runs every cycle, so the first cycle after a deploy creates them, empty, even with `TRADE_SIGNAL` off): `trader_orders` (one row per market: intent, status, fills, result, cost, fees, payout, P&L, errors, the reconcile clock), `trader_fills` (one row per Kalshi fill) and `trader_state` (the halt and kill flags). An existing `trader_orders` table gains the `mismatch_kind` column on first use; the upgrade is idempotent and safe to run any number of times.

    SELECT ticker, direction, mode, status, price_cents, filled, result, pnl, error
    FROM trader_orders ORDER BY created_at DESC LIMIT 20;

Log lines read `trade <event> | key=value | ...`. The trader's events are `order`, `fill`, `cancel`, `paper`, `skip`, `reconcile`, `halt`, `resume` and `error`. `live_hook.py` adds `hook` (the start-up mode, and problems such as a bad `TRADE_SIGNAL` or trading code that cannot be imported), `rules` (every setting, once at start-up) and `signal` (one line per decision it handed to the trader, with the trader's result), and it uses `skip` for decisions it does not pass on: `reason=late_decision`, `stay`, `no_strike`, `near_strike` or `bad_decision`. Secrets are never logged; the key id is masked.

After a filled order settles and reconciles, `trade result` reports its mode, side, average fill price, filled contracts, WIN/LOSS, net P&L and fees. `trade totals` follows and is also logged at startup: it counts reconciled live filled orders and their filled contracts with known settlement, P&L and fees; WIN means the purchased side won, even if fees make net P&L nonpositive. Unfilled orders, paper orders and unreconciled orders are excluded. Reconciled filled orders missing those fields are excluded and shown as `incomplete`. If totals cannot be read, an error is logged and trading continues. Paper intents are not settled by the trader, so no paper result is invented.

The `sizes` fields on `trade totals` count reconciled live orders by actual filled contracts (not requested or submitted size). They include incomplete reconciliations with a nonzero recorded fill; `other` counts fractional fills and fills above five. The signal's originally requested size is logged but not stored, so historical requested-size counts are unavailable.

### Cautions
- Do not trade this Kalshi account by hand while the bot has an order open: reconcile reads every fill on the account, so a fill from any other order (any market) halts trading, and so does moving money in or out (the balance check).
- Supervise the first live markets. Start with `CONTRACTS_PER_MARKET=1`; there is no daily loss limit unless you set `DAILY_LOSS_LIMIT` or `MAX_CONSECUTIVE_LOSSES`.
- Not verified against the real exchange (nobody had a key when this was built; no authenticated call has ever been made): every authenticated call and its exact reply shape (balance, create, read back, list orders, fills, positions and cancel); whether Kalshi accepts an order on a market that has not opened yet (`--test-preopen` answers it); whether a resting order's cost is held out of the reported balance and how soon the settlement payout shows in it after the market is `finalized`; whether an empty list reply is `[]`, `null` or an omitted key (the client fails closed on a missing key, so the first check would fail loudly); that `exchange_index: 2` is accepted together with `post_only` and `self_trade_prevention_type: "taker_at_cross"`; that `min_ts` on `/portfolio/fills` is in Unix seconds and whether it is inclusive (the fake treats it as inclusive); whether sending `subaccount` explicitly is accepted and how a locked key's 403 code is spelled (from Kalshi's docs only); and Railway's Python and PostgreSQL versions (the tests ran on Python 3.12 and PostgreSQL 16.2). The formats come from Kalshi's docs (read Dec 24, 2026) and are tested against a strict local fake, which encodes what was read, so a misreading would be in both. The check above is how to find out, with at most about 2 cents at risk.

### For developers: the tests and the fake exchange
- `fake_exchange.py` mimics `requests.Session.request`, so the real `KalshiClient` (signing, hosts, bodies, parsing, retries) runs against it. It is strict: an unknown body field or a wrong format (a price is a dollar string such as `"0.4800"`, a count a string such as `"1.00"`) fails the test, and it asserts `allow_redirects is False`, so a wrapper session must pass `**kw` through (as `fake_exchange.Probe` and `Mutate` in `test_kalshi_client.py` do). It enforces the docs' signed-header window, the read host for reads and the write host for writes, the 1 call per second balance limit (a second balance call within 1 s of fake time is a 429), eventually consistent order reads (`new_order_404_reads`, `cancel_lag_reads`), a `client_order_id` reserved only while its order is resting, the post-only cross reply (`400 invalid_order`, `details: "post only cross"`) and subaccounts (separate wallets, orders, fills and positions; `ex.restricted_to` locks the key to one).
- Time: `ex.now` is Kalshi's clock; `ex.clock()` is `now + ex.local_offset` and is what the client and trader use; `ex.sleep(s)` advances it, so back-offs cost no real time (`ex.sleep(10)` inside a `rig.probe.before` hook simulates a slow call). It starts at `T0 + 100`; the market `TICKER` opens at `T0` and closes at `T0 + 900`, and the default YES book is bid 47 / ask 49, so a 48 cent YES bid rests and a bid of 49 or more crosses. The cost is deducted at placement (the default 20.00 balance on exchange index 2 becomes 19.52 with a resting 48 cent YES bid; a NO bid at 46 is sent as a YES `ask` at `0.5400` and costs 46 cents).
- Helpers: `ex.inject(method, endpoint, kind, status=, code=, message=, times=1)` makes a call fail (the client retries a read inside one call, so `times=1` is absorbed on a GET; use `times=30` for a read that really fails), `ex.creates()`, `ex.calls(method, endpoint)`, `ex.orders`, `ex.resting()`, `ex.fill(order_id, count=None, taker=False, fee="0")`, `ex.determine` / `ex.finalize` / `ex.settle(ticker, result)`, `ex.set_book(ticker, yes, no)`, `ex.honor_expiration`, `ex.wallet(subaccount)`, `ex.balances[exchange_index]` and `ex.log`.
- In `test_trader.py`, `Rig(tmp_path, live=True, client=True, via_default_client=False, **env)` is a `Trader` on sqlite (3.24 or newer, for `ON CONFLICT DO NOTHING`) or PostgreSQL against the fake (`rig.t` the trader, `rig.ex` the fake, `rig.probe.before` a hook called before each request, `rig.sql`, `rig.order()`, `rig.seed(...)`, `rig.halt_text()`), next to the helpers `enter(t, ...)` and `messages(caplog, event)`; `via_default_client=True` builds the client the way production does, from the environment. `test_kalshi_client.py` has `place(client, outcome, price, cid)` and `Mutate(ex, fn)`, which rewrites the fake's replies. Trader SQL uses `%s` placeholders (converted for sqlite); `rig.sql()` takes `?` on both backends.
- `check_kalshi.py` imports no trader, store, bot, feeds or database driver; a test (an AST walk) enforces it, so the check can never reach the bot's orders.
- The balance endpoint is limited to 1 call per second: the trader reads it with `force=True` only at entry and when it reconciles a settled market. Do not poll it. Reads are retried inside the client (3 attempts in all); writes never are.
- What the code assumes about Kalshi, from the trading module's author's reading of docs.kalshi.com on Dec 24, 2026 (never confirmed with a key):
  - A signed timestamp more than 30 s from Kalshi's clock is refused (401 `header_timestamp_expired`), so the client refuses to sign beyond `MAX_CLOCK_SKEW_S` and the trader halts (`clock_skew`).
  - A 201 on create means accepted, not resting. A write that ends in a timeout, 408 or 5xx has an unknown outcome: it is never resent, only looked up by its `client_order_id`.
  - Order reads are eventually consistent, so a 404 or an error on a read proves nothing about whether an order exists, and a 404 on cancel does not prove it is gone. That is why a known order id is cancelled before it is read.
  - A `client_order_id` is reserved only while its order is open, so before each entry the trader lists the orders on the market instead of relying on `order_already_exists`.
  - `GET /portfolio/fills` without a ticker or order id returns every fill on the account (what reconcile relies on). Order and fill lists without `subaccount` cover every subaccount; create, cancel and positions default to the primary one.
  - A post-only order that would cross is `400 invalid_order` with `details: "post only cross"`. Cancels are still accepted while `trading_is_paused` and rejected while `exchange_is_paused`.
