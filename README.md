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

The ETH/SOL/XRP worker and optional shared cash allocator use a separate Railway service and start command. See [Coin worker and allocator setup](SETTINGS.md#coin-worker-and-allocator).

## Deploy log
The bot and trader CLI prefix log lines with Pacific time (`America/Los_Angeles`), including `PST` or `PDT`. This changes only the log prefix; stored timestamps and Kalshi timestamps remain in UTC.

At startup, `trade setup`, `trade late setup`, and `trade safety` summarize active settings; full settings are logged at DEBUG. Startup and each settlement batch show a `trade totals` block with all-time and per-rule wins, losses, net P&L, and filled live contracts. Trade counts, win rate, and P&L use fully reconciled results; filled contracts also include recorded live fills still awaiting a result. Historical late orders without a rule are grouped as `Late 80/sniper (pre-split)`. Per-market logs include `trade signal`, `trade skip`, and order lifecycle events. Predictions remain stored and available in `python report.py`.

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
- Each cycle lists open markets once. Settled markets are fetched in a separate thread only if the stored latest result predates the most recent 15-minute close; completed reads are applied on a later cycle. An idle startup defers that fetch to a later cycle; idle checks also wait until 20 s after the open and are retried at most once per 60 s. A pending prediction skips starting a settled fetch, and an in-flight fetch cannot block the cycle. If the latest result is missing, the scorer uses the previously stored results and grading catches up later. This can change a scorer signal when a result is delayed, but does not change the scoring or trading rules. Once the latest result is stored, late changes to older results may wait until a later refresh. Capture normally resolves by ticker (listing only as a fallback); trader housekeeping reads individual tickers. Public read hosts still rotate on failures; a 429 moves that host after available hosts for a backoff of up to 120 seconds, or longer for `Retry-After`, capped at 300 seconds. A throttled host is still tried if earlier hosts fail; if all are throttled, the earliest available is tried first. Reads never sleep for backoff, and order books are not cached. A successful fallback logs `kalshi host recovered | via=... | path=...`. When every failure on that read was a 429, the failure and recovery lines are DEBUG only, and at most once an hour an INFO line counts them (`kalshi reads | N rate-limited reads recovered on another host in the last M min`). Other failures (network, 5xx, invalid JSON) stay WARNING even when another host answers. If the read fails, its 429s are WARNING too, and exhaustion logs `kalshi market read failed | path=... | all hosts failed`.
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

**Safety model.** Opening and late entry are off by default. Without `BTC_SAFETY_LIVE=1`, enabled entry paths record paper intent without order API calls. Live entry also needs credentials, no kill switch and no halt. `Trader._enter_live` writes the order row before sending. The bot manages one live ticker at a time. On a ticker, the opening entry and the opt-in 70–80¢ rule each have their own slot; the 80–90¢ rule and sniper keep sharing the original late slot. All paths use expiring taker limit orders capped at the applicable price ceiling.

### Settings guide

Also available as [SETTINGS.md](SETTINGS.md).

Set the canonical name in Railway. An old name still works on its own and is logged once at worker startup. If both are set, their values must be identical after trimming surrounding whitespace; a conflict stops startup without logging either value. Leaving existing settings alone does not turn on late trading or change opening behavior. Current values below are from the supplied production startup settings, not live Railway reads. `Unknown` means not verified; `not yet deployed` means this setting is new.

#### Opening entry and lockout

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_ENTRY_SIGNAL` | `TRADE_SIGNAL` | `off` | `spot_vs_strike` | Opening signal: `off`, `scorer`, or `spot_vs_strike`. |
| `BTC_ENTRY_MODE` | `ENTRY_MODE` | `single` | `scan` | Prediction driven (`single`) or captured spot-vs-strike scans (`scan`). Scan needs capture and the spot-vs-strike signal. |
| `BTC_ENTRY_BUY_MARKS_S` | `BUY_MARKS_S` | `60` | `60` | Increasing scan buy marks, comma-separated seconds after open. |
| `BTC_ENTRY_MAX_SECONDS_SINCE_OPEN` | `MAX_SECONDS_SINCE_OPEN` | `180` | `180` | Reject opening decisions older than this many seconds. |
| `BTC_ENTRY_MIN_STRIKE_GAP_USD` | `SPOT_STRIKE_MIN_DISTANCE` | `15` | `35` | Minimum absolute spot-to-strike distance for the opening spot-vs-strike signal. |
| `BTC_ENTRY_MIN_PRICE_CENTS` | `MIN_ENTRY_CENTS` | `40` | `40` | Inclusive opening ask floor. |
| `BTC_ENTRY_MAX_PRICE_CENTS` | `MAX_ENTRY_CENTS` | `60` | `70` | Inclusive opening ask ceiling and taker limit cap. |
| `BTC_ENTRY_CONTRACTS` | `CONTRACTS_PER_MARKET` | `1` | `50` | Opening size: a whole contract count or a cash percentage such as `5%`. |
| `BTC_LOCKOUT_START_S` | `LOCKOUT_START_S` | `5` | `5` | First lockout check, seconds after open. |
| `BTC_LOCKOUT_END_S` | `LOCKOUT_END_S` | `60` | `60` | Last allowed lockout check, seconds after open. |
| `BTC_LOCKOUT_INTERVAL_S` | `LOCKOUT_INTERVAL_S` | `5` | `2` | Seconds between lockout checks. |
| `BTC_LOCKOUT_MAX_PRICE_CENTS` | `LOCKOUT_MAX_CENTS` | Opening price cap | `70` | An ask above this cap at a scheduled lockout check skips the opening entry. |
| `BTC_ENTRY_SKIP_RISE_CENTS` | None | `0` (off) | Not set | 0–50 cents. Skip the opening entry if the side being bought rose by at least this much since the check 30 seconds before the buy mark (`entry_skip_rise`). No earlier check: trade. |

`MAX_ENTRY_CENTS_STRONG` and `STRONG_TAKER` are obsolete and still ignored.

#### Opening skip filter

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_SKIP_MODE` | `SKIP_FILTER` | `off` | `on` | `off` bypasses, `shadow` records without blocking, `on` blocks when a rule fires. |
| `BTC_SKIP_MISSING_DATA` | `SKIP_FILTER_MISSING` | `trade` | `trade` | When any enabled rule lacks inputs, `trade` ignores that rule, `skip` blocks the entry. Shadow records what would happen. |
| `BTC_SKIP_STREAK_MIN` | `SKIP_STREAK_MIN` | `3` | `4` | Block after this many consecutive same-direction market results; `0` disables. |
| `BTC_SKIP_RANGE_HOURS` | `SKIP_RANGE_HOURS` | `3` | `3` | Trailing Coinbase candle range, rounded to minutes (max 299); `0` disables. |
| `BTC_SKIP_RANGE_PCT` | `SKIP_RANGE_PCT` | `20` | `20` | Block UP in the top or DOWN in the bottom this percent of the range; `0` disables. |
| `BTC_SKIP_TREND_USD` | `SKIP_TREND_USD` | `150` | `360` | Block when price moved more than this in the entry direction over one hour; `0` disables. |

#### Late entry

Late mode is independent of the opening signal and skip filter. `shadow` logs and persists each enabled rule's verdict in `late_entry_verdicts` without calling order entry. `on` can submit up to two late orders on the same ticker: one for the 80–90¢ rule or sniper, and one for the opt-in 70–80¢ rule. `BTC_SAFETY_LIVE=1` is still required to send orders. Use `BTC_CAPTURE_LATE_INTERVAL_S=5` for the paper-tested cadence. No new market-data polling is required; orders still use the usual live preflight.

`BTC_LATE_PRICE_BUFFER_CENTS` adds 0–10 whole cents (default `0`) to the selected ask for late orders, capped by the rule's maximum. It does not change ask eligibility or the separate opening buffer, `BTC_EXECUTION_PRICE_BUFFER_CENTS`.

The contract-size settings accept either a fixed count or a percentage of available cash, such as `5%` or `2.5%`. Percent sizing uses the configured subaccount and shard's current cash and rounds down at the buffered limit price. The usual fee-aware affordability check still applies. Paper mode keeps making no balance requests; use fixed sizes to record paper orders. See [SETTINGS.md](SETTINGS.md) for examples.

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_LATE_MODE` | None | `off` | Not yet deployed | `off` does nothing; `shadow` records only; `on` may enter. |
| `BTC_LATE_PRICE_BUFFER_CENTS` | None | `0` | Not set | Add 0–10 whole cents to the late taker limit, capped by the rule's maximum. |
| `BTC_LATE_ANTISPIKE_CENTS` | None | `0` (off) | Not set | Late 80 only, 0–50 cents. Skip a qualifying snapshot when the leader's price rose by at least this much over the prior 60 seconds (`late_antispike`); later snapshots can still trade. No snapshot near 60 s back: trade. |
| `BTC_LATE_ANTISPIKE_SCOPE` | None | `snapshot` | Not set | What a Late 80 spike skips: `snapshot` skips only that snapshot and keeps watching; `market` takes no more Late 80 entries in that market (`late_antispike_market`). Sniper, Late 70 and Early are unaffected. |
| `BTC_LATE_SKIP_FLAGGED_SIDE` | None | `0` (off) | Not set | Late 80 only. At +60 s, run the Early skip filter on the side BTC is on; if it fires, Late 80 does not buy that side for the rest of the market (`late_flagged_side`), but can buy the other side. In memory per market: a restart after +60 s means no block for that market (missing data), and a restart after +2 min means no late entries in that market. |
| `BTC_LATE_CONTRACTS` | None | `10` | `100` (supplied startup log) | Shared fallback size for enabled late rules. The balance check may reduce each order. |
| `BTC_LATE_CONTRACTS_SNIPER` | None | `BTC_LATE_CONTRACTS` | Not set | Sniper size, as a whole count or cash percentage. |
| `BTC_LATE_CONTRACTS_80` | None | `BTC_LATE_CONTRACTS` | Not yet deployed | Requested size for the 80–90¢ calm rule. |
| `BTC_LATE_CONTRACTS_70` | None | `0` unless explicitly enabled | Not yet deployed | A positive size enables the 70–80¢ rule; `0` disables it. Buys the leader at the first qualifying snapshot with 90–45 seconds left, without a calm check. |
| `BTC_LATE_LEADER70_ENABLED` | None | Off | Not yet deployed | Set to `on` to enable the 70–80¢ rule using `BTC_LATE_CONTRACTS` when `_70` is unset. An explicit `_70` size takes precedence. |
| `BTC_LATE_MIN_REST_S` | None | `5` | Not yet deployed | Minimum usable seconds before actual exchange expiry at send time. |
| `BTC_LATE_LEADER_ENABLED` | None | On | Not yet deployed | Evaluate the first qualifying leader quote in the configured window. |
| `BTC_LATE_LEADER_START_S_TO_CLOSE` | None | `300` | Not yet deployed | Inclusive start, seconds before close. |
| `BTC_LATE_LEADER_END_S_TO_CLOSE` | None | `120` | Not yet deployed | Inclusive end, seconds before close. |
| `BTC_LATE_LEADER_MIN_PRICE_CENTS` | None | `80` | Not yet deployed | Inclusive leader ask floor. |
| `BTC_LATE_LEADER_MAX_PRICE_CENTS` | None | `90` | Not yet deployed | Inclusive leader ask ceiling and taker limit cap. |
| `BTC_LATE_LEADER_RANGE_WINDOW_S` | None | `180` | Not yet deployed | Lookback in seconds for the captured BTC spot range. |
| `BTC_LATE_LEADER_MAX_RANGE_USD` | None | `53` | Not yet deployed | BTC spot range must be strictly below this amount. |
| `BTC_LATE_LEADER_RANGE_MIN_SPOTS` | None | `20` | Not yet deployed | Minimum number of captured spots in the lookback. |
| `BTC_LATE_LEADER_RANGE_MAX_START_GAP_S` | None | `10` | Not yet deployed | Maximum seconds from the lookback start to its first usable spot. |
| `BTC_LATE_SNIPER_ENABLED` | None | On | Not yet deployed | Evaluate one snapshot nearest the target. |
| `BTC_LATE_SNIPER_TARGET_S_TO_CLOSE` | None | `60` | Not yet deployed | Target seconds remaining. |
| `BTC_LATE_SNIPER_TOLERANCE_S` | None | `6` | Not yet deployed | Inclusive window on either side; ties select the earlier snapshot. |
| `BTC_LATE_SNIPER_MAX_STRIKE_GAP_USD` | None | `20` | Not yet deployed | Absolute spot-to-strike distance must be strictly below this amount. |
| `BTC_LATE_SNIPER_MIN_PRICE_CENTS` | None | `50` | Not yet deployed | Inclusive sniper ask floor. |
| `BTC_LATE_SNIPER_MAX_PRICE_CENTS` | None | `95` | Not yet deployed | Inclusive sniper ask ceiling and taker limit cap. |

Both rules pick the side favored by BTC spot versus strike. An exact tie has no leader. Incomplete range coverage is never treated as calm. A selected sniper snapshot can become too old during evaluation or live preflight; it is skipped rather than replaced. With the current `30s` cancel buffer, a sniper sent at `60s` remaining has about `30s` before expiry, even with a `45s` TTL. A late submission without enough time before expiry is skipped as `late_too_late`. The opening entry still requires the cancel buffer plus `30s`.

#### Execution and safety

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_EXECUTION_PRICE_BUFFER_CENTS` | `ENTRY_BUFFER_CENTS` | `0` | `0` | Add to the selected ask for the opening taker limit, capped by the opening price ceiling. |
| `BTC_SAFETY_LIVE` | `LIVE` | Off | `1` | Only literal `1` permits real orders; otherwise paper or a config error. |
| `BTC_SAFETY_KILL_SWITCH` | `KILL_SWITCH` | Off | Default | Blocks entries and cancels outstanding orders when enabled. |
| `BTC_SAFETY_MAX_SPREAD_CENTS` | `MAX_SPREAD_CENTS` | `2` | `2` | Maximum YES book spread for entry. |
| `BTC_SAFETY_MAX_SPOT_AGE_S` | `MAX_SPOT_AGE_S` | `15` | Default | Maximum BTC spot age, in seconds. |
| `BTC_SAFETY_MAX_QUOTE_AGE_S` | `MAX_QUOTE_AGE_S` | `5` | Default | Maximum book quote age, in seconds. |
| `BTC_SAFETY_ORDER_TTL_S` | `ORDER_TTL_S` | `45` | `45` | Maximum order lifetime, enforced by exchange expiry and cancellation. |
| `BTC_SAFETY_CANCEL_BEFORE_CLOSE_S` | `CANCEL_BEFORE_CLOSE_S` | `30` | `30` | End resting orders by this many seconds before close. |
| `BTC_SAFETY_DAILY_LOSS_LIMIT_USD` | `DAILY_LOSS_LIMIT` | Off | `400` (startup log) | Stop new entries once net realized live P&L reaches this loss in the US Eastern day, which starts at 9 PM Pacific. It is read from saved trades, so restarts and redeploys do not reset it. Logged as `trade totals \| Today \| net ... \| room ... \| limit ...` next to the `Deploy` line, at startup and after each settled trade. |
| `BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD` | None | Off | Not yet deployed | Block all new live entries until restart when the net live P&L realized since process start reaches this loss. Wins offset losses. The startup and settlement totals show deploy net P&L and the room before the limit. |
| `BTC_SAFETY_MAX_CONSECUTIVE_LOSSES` | `MAX_CONSECUTIVE_LOSSES` | Off | Default | Halt after this many sequential losing live trades until resumed. |
| `BTC_SAFETY_BALANCE_TOLERANCE_CENTS` | `BALANCE_TOLERANCE_CENTS` | `5` | Default | Account balance reconciliation tolerance, plus one cent per requested contract for rounding. |
| `BTC_SAFETY_MAX_API_ERRORS` | `MAX_API_ERRORS` | `3` | Default | Halt after this many successive unexplained failures of an operation. |
| `BTC_SAFETY_MAX_CLOCK_SKEW_S` | `MAX_CLOCK_SKEW_S` | `10` | Default | Refuse signed requests if measured skew exceeds this many seconds. |

#### Capture, exchange and integrations

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_CAPTURE_ENABLED` | `CAPTURE_ENABLED` | On | On (scan/late capture running) | Toggles background capture; predictions continue without it. |
| `BTC_CAPTURE_LATE_INTERVAL_S` | `CAPTURE_LATE_INTERVAL_S` | `0` (off) | `5` | Late capture interval in seconds (`5` to `900` when enabled). |
| `BTC_CAPTURE_KALSHI_READ_BASES` | `KALSHI_READ_BASES` | Kalshi read host, then legacy elections host | Unknown | Comma-separated public read base URLs; defaults to `https://external-api-read.kalshi.com/trade-api/v2` then `https://api.elections.kalshi.com/trade-api/v2`. |
| `BTC_KALSHI_ENV` | `KALSHI_ENV` | `prod` | Unknown | Kalshi signed API environment (`prod` or `demo`). |
| `BTC_KALSHI_EXCHANGE_INDEX` | `KALSHI_EXCHANGE_INDEX` | `2` | `2` | Exchange shard; funds and orders must use the same shard. |
| `BTC_KALSHI_SUBACCOUNT` | `KALSHI_SUBACCOUNT` | Unset | Unknown | Optional account `0` through `63` used consistently for orders, fills and balances. |
| `KALSHI_API_KEY_ID` | Unchanged | Unset | Not disclosed | API key ID with appropriate account permissions. |
| `KALSHI_PRIVATE_KEY` | Unchanged | Unset | Not disclosed | Signing key PEM; never log it or store it in the repo. |
| `DATABASE_URL` | Unchanged | Unset | Not disclosed | PostgreSQL connection for capture, orders and reporting. |
| `TEST_DATABASE_URL` | Unchanged | Unset | Unknown | Test-only PostgreSQL connection; see README for local testing. |

`prod` and `demo` credentials and balances are separate. A key restricted to one subaccount must leave the subaccount setting unset or name its own. If an unrestricted key uses a non-primary subaccount, set the subaccount explicitly: Kalshi can return a combined balance if the field is omitted even though orders go to the primary account.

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
3. Choose the signal: set `BTC_ENTRY_SIGNAL` to `scorer` or `spot_vs_strike` (with `spot_vs_strike`, also `BTC_ENTRY_MIN_STRIKE_GAP_USD` if 15 dollars is not what you want). Leave `BTC_SAFETY_LIVE` unset and redeploy. In this paper run the log shows `trade signal | ... | result=paper` (or `trade skip | reason=...` saying why not). Paper orders are stored in `trader_orders` and are not submitted to Kalshi. Check the `trade setup`, `trade late setup`, and `trade safety` startup lines.
4. Run the connection check on Railway (see "Check the Kalshi connection"): first read-only, then `--place-test-orders`. Fix every `[FAIL]` first.
5. Set `LIVE=1` and redeploy. By default the opening entry requests 1 contract at 40–60 cents, and late entry is off. The log line `trade setup | live | ...` confirms the setup. A real order still needs every guard to pass.
6. Watch the first market in the logs: `trade signal`, `trade order`, `trade fill`, `trade cancel`, `trade reconcile`. Both opening signals use `BTC_ENTRY_CONTRACTS` regardless of gap; the fee-aware balance check may reduce the resulting count.

### Stopping it
- `railway ssh -- python trader.py kill` sets a database kill flag. It is checked on every entry and every `manage()` call, which cancels what is resting. Undo with `python trader.py unkill`.
- Set `BTC_ENTRY_SIGNAL=off` and `BTC_LATE_MODE=off` to stop both entry paths, removing or updating any legacy aliases to match. The kill switch can suspend entries and cancel resting orders without changing either strategy. Orders already on Kalshi are still cancelled, refreshed and reconciled: `manage()` runs every cycle whatever `TRADE_SIGNAL` is.
- Or set `KILL_SWITCH=1` (or `LIVE=0`) in the Railway variables and redeploy. The new process refuses entries and cancels leftover resting orders on its first `manage()` call.
- Last resort: delete the API key in Kalshi. The bot can then neither send nor cancel anything, so also cancel whatever is resting in Kalshi.
- Backstop: every live order carries an expiry on Kalshi's side (`ORDER_TTL_S`, and never later than `CANCEL_BEFORE_CLOSE_S` before the close), so a dead bot cannot leave an order resting into the close.

`python trader.py status` prints the mode, settings (no secrets), kill and halt state, open orders, the last 10 orders and today's live P&L. `python trader.py halt "reason"` halts by hand and `python trader.py resume` clears a halt (and restarts the consecutive-loss count). `python trader.py manage` runs one `manage()` cycle.

### Halts (always on)
Trading stops, resting orders are cancelled and nothing new is sent until `python trader.py resume`. The reason is in the log (`trade halt | reason=...`) and in `trader.py status`.
- Credentials or permission rejected (401, 403), a key locked to a different subaccount than `KALSHI_SUBACCOUNT` names (`subaccount_restricted`), a bad configuration, not enough money (`insufficient_balance`, `insufficient_shard_balance`), or this computer's clock being more than `MAX_CLOCK_SKEW_S` off Kalshi's (`clock_skew`: signed requests would be refused, so nothing is signed).
- `MAX_API_ERRORS` unexplained errors or timeouts in a row from the same call (a success of a different call does not reset the count), or any API error it does not recognise.
- Before every live entry it asks Kalshi for the orders on that market. An order there that is not cancelled-with-nothing-filled and that this bot's database did not write (a wiped database, another process) halts trading (`unowned_orders`).
- An order whose side, price or size read back differently from what was sent (`order_mismatch`), an order status it does not know, or a cancel that will not take.
- Reconcile, after every market, checks the fills and the balance against the books. It reads every fill on the account from just before the order was created (`MAX_CLOCK_SKEW_S` plus 5 s, so 15 s by default) onward, whatever the market, and any fill that belongs to another order id halts at once (`unknown_fill`), so a manual trade or a second process is caught. Also: fills that do not add up, a balance that stays off by more than the tolerance for 2 minutes (`balance_mismatch`), or a filled market still unsettled 10 minutes after the close. The 2-minute grace period is kept per kind of mismatch (`trader_orders.mismatch_kind`): it restarts when the kind changes and clears when the check passes. With `KALSHI_SUBACCOUNT` set, only that subaccount's fills are read.
- Optional: `MAX_CONSECUTIVE_LOSSES`.

An order whose outcome is unknown (timeout, 5xx) is never sent again. `manage()` looks it up by its `client_order_id` (`b15:<ticker>:<yes|no>`, the same every time for a market and side) and resolves it.

### Calling it from bot.py
The wiring is in place; nothing in `bot.py` needs editing. Two calls reach the trader, both through `live_hook.py`:

- `bot.hand_to_trader(decision)` runs once per newly saved prediction (UP, DOWN or STAY), at open+60..80 s, after the prediction and its decision snapshot are stored, and calls `live_hook.on_decision(decision)` with the hook's dict (documented in `bot.hand_to_trader`: `ticker`, `decision`, `seconds_since_open`, the book, `spot`, `strike`, `strike_distance` = spot minus strike, the scorer's inputs and so on). `on_decision` checks, in this order: `TRADE_SIGNAL` is not `off`; `seconds_since_open` is known and at most `MAX_SECONDS_SINCE_OPEN` (else `trade skip | reason=late_decision | ticker=...`); the signal gives UP or DOWN (else `trade skip | reason=stay`, `no_strike` or `near_strike`; STAY never reaches the trader). Then it calls `trader.enter_decision` with a copy of the dict whose `decision` is the chosen direction, so the hook's own dict is never changed, and logs one line: `trade signal | ticker=... | signal=... | direction=... | contracts_requested=default | entry=taker | cap=60 | spot=... | strike=... | strike_distance=... | result=<status>`. `default` means `CONTRACTS_PER_MARKET`; the submitted size appears in the order log. Everything after that (the book, the ages, the price band, the spread, the balance, the kill switch) is the trader's and `risk.py`'s call.
- `bot.cycle` runs the predict and grade pass and then `live_hook.manage()`, which calls `trader.manage()` exactly once per cycle (every 20 s), every cycle, whatever `TRADE_SIGNAL` is, so orders already on Kalshi keep being cancelled, refreshed and reconciled after the signal is switched off. It runs even if the predict and grade pass raised. `bot.main()` calls `live_hook.startup()` once, which logs the signal, the mode (`paper`, `live`, `invalid_settings` or `trader_unavailable`), whether the Kalshi key variables are set (never their values) and the rules.

`trader` is imported lazily inside a `try`, and every `live_hook` entry point catches `Exception`, so a missing package or a bug in trading code is logged (the import error at once, then every 15 minutes) and predictions, grading and capture carry on. When there are no outstanding live orders, `manage()` makes no network call; on its first call it creates the empty `trader_*` tables. The hook runs inside the 20 s cycle, so a live entry (a handful of HTTP calls, each limited to 5 s to connect and 15 s to answer, reads retried twice) delays predictions and grading while it runs, and a Kalshi outage can delay a cycle; the expiry sent with each order still protects it.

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
Created on first use (`manage()` runs every cycle): `trader_orders` holds one row per ticker and slot, `trader_fills` holds one row per exchange fill, and `trader_state` holds the halt and kill flags. The migration preserves existing IDs and adds a `late70` slot with `b15L70:` IDs. Do not run older and newer trader workers against the same account and database during rollout. Startup totals and `status` distinguish the opening, original late, and new 70–80¢ slots.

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
