# Settings guide

Set the canonical name in Railway. An old name still works on its own and is logged once at worker startup. If both are set, their values must be identical after trimming surrounding whitespace; a conflict stops startup without logging either value. Leaving existing settings alone does not turn on late trading or change opening behavior. Current values below are from the supplied production startup settings, not live Railway reads. `Unknown` means not verified; `not yet deployed` means this setting is new.

## Opening entry and lockout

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

`MAX_ENTRY_CENTS_STRONG` and `STRONG_TAKER` are obsolete and still ignored.

## Opening skip filter

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_SKIP_MODE` | `SKIP_FILTER` | `off` | `on` | `off` bypasses, `shadow` records without blocking, `on` blocks when a rule fires. |
| `BTC_SKIP_MISSING_DATA` | `SKIP_FILTER_MISSING` | `trade` | `trade` | When any enabled rule lacks inputs, `trade` ignores that rule, `skip` blocks the entry. Shadow records what would happen. |
| `BTC_SKIP_STREAK_MIN` | `SKIP_STREAK_MIN` | `3` | `4` | Block after this many consecutive same-direction market results; `0` disables. |
| `BTC_SKIP_RANGE_HOURS` | `SKIP_RANGE_HOURS` | `3` | `3` | Trailing Coinbase candle range, rounded to minutes (max 299); `0` disables. |
| `BTC_SKIP_RANGE_PCT` | `SKIP_RANGE_PCT` | `20` | `20` | Block UP in the top or DOWN in the bottom this percent of the range; `0` disables. |
| `BTC_SKIP_TREND_USD` | `SKIP_TREND_USD` | `150` | `360` | Block when price moved more than this in the entry direction over one hour; `0` disables. |

## Late entry

Late mode is independent of the opening signal and skip filter. `shadow` logs and persists each enabled rule's verdict in `late_entry_verdicts` without calling order entry. `on` can submit up to two late orders on the same ticker: one for the 80–90¢ rule or sniper, and one for the opt-in 70–80¢ rule. `BTC_SAFETY_LIVE=1` is still required to send orders. Use `BTC_CAPTURE_LATE_INTERVAL_S=5` for the paper-tested cadence. No new market-data polling is required; orders still use the usual live preflight.

The contract-size settings accept percentages greater than `0%` and up to `100%`. For example, `BTC_ENTRY_CONTRACTS=5%` with $100 available budgets $5: at a 60¢ limit after buffering, the bot requests 8 contracts, rounding down. It uses available cash on the bot's configured subaccount and exchange shard, not total portfolio value. The existing fee-aware check can reduce the count further. If the percentage buys less than one contract, the bot logs `size_below_one` and skips. Paper mode does not fetch a balance and skips percentage-sized entries; use a fixed count to record paper orders.

| Setting | Old name | Default | Known current | What it does |
|---|---|---|---|---|
| `BTC_LATE_MODE` | None | `off` | Not yet deployed | `off` does nothing; `shadow` records only; `on` may enter. |
| `BTC_LATE_PRICE_BUFFER_CENTS` | None | `0` | Not set | Add 0–10 whole cents to the observed ask for any late order, without exceeding that rule's max price. Does not affect opening orders or which asks qualify. |
| `BTC_LATE_CONTRACTS` | None | `10` | `100` (supplied startup log) | Shared fallback size for enabled late rules. Use a whole count or a percentage such as `2.5%`. |
| `BTC_LATE_CONTRACTS_SNIPER` | None | `BTC_LATE_CONTRACTS` | Not set | Sniper size. Set a whole count like `10` or a cash percentage like `2.5%`; leave unset to use the shared size. |
| `BTC_LATE_CONTRACTS_80` | None | `BTC_LATE_CONTRACTS` | Not yet deployed | Size for the 80–90¢ calm rule, as a whole count or cash percentage. |
| `BTC_LATE_CONTRACTS_70` | None | `0` unless explicitly enabled | Not yet deployed | A positive count or cash percentage enables the 70–80¢ rule; `0` disables it. Buys the leader at the first qualifying snapshot with 90–45 seconds left, without a calm check. |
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

## Execution and safety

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
| `BTC_SAFETY_DAILY_LOSS_LIMIT_USD` | `DAILY_LOSS_LIMIT` | Off | Default | Stop new entries once realized live loss reaches this amount in the US Eastern day. |
| `BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD` | None | Off | Not yet deployed | Block all new live entries until restart when net P&L from live trades reconciled since process start reaches this loss. Use a positive dollar amount (e.g. `200`), or `off`. Wins offset losses: $400 won and $200 lost leaves +$200 and $400 of room before a $200 loss limit. Existing orders continue to be managed. |
| `BTC_SAFETY_MAX_CONSECUTIVE_LOSSES` | `MAX_CONSECUTIVE_LOSSES` | Off | Default | Halt after this many sequential losing live trades until resumed. |
| `BTC_SAFETY_BALANCE_TOLERANCE_CENTS` | `BALANCE_TOLERANCE_CENTS` | `5` | Default | Account balance reconciliation tolerance, plus one cent per requested contract for rounding. |
| `BTC_SAFETY_MAX_API_ERRORS` | `MAX_API_ERRORS` | `3` | Default | Halt after this many successive unexplained failures of an operation. |
| `BTC_SAFETY_MAX_CLOCK_SKEW_S` | `MAX_CLOCK_SKEW_S` | `10` | Default | Refuse signed requests if measured skew exceeds this many seconds. |

## Capture, exchange and integrations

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
