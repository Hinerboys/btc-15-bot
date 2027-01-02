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
| `BTC_ENTRY_SKIP_RISE_CENTS` | None | `0` (off) | Not set | 0–50 whole cents. At a buy mark, skip the opening entry if the side being bought rose by at least this much since the check 30 seconds earlier. Logged as `entry_skip_rise`. |

`MAX_ENTRY_CENTS_STRONG` and `STRONG_TAKER` are obsolete and still ignored.

Rise skip (`BTC_ENTRY_SKIP_RISE_CENTS`) uses the scan's own checks. It compares the price of the side being bought at the buy mark (YES ask, or 100¢ minus the YES bid for NO) with that side's price at the latest check at or before 30 seconds earlier. With the usual 5-second checks and the 60-second mark, that is the 30-second check. For example, with `10`, a YES price of 50¢ at 30 s and 60¢ at 60 s skips the entry, while 59¢ trades. A falling price never skips. If no check exists that early (a mark under 30 s plus the first check), the entry is allowed and `entry_skip_rise_missing` is logged. If another buy mark follows, it can still trade. The startup `trade setup` line shows `rise skip=off` or the cents.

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
| `BTC_LATE_ANTISPIKE_CENTS` | None | `0` (off) | Not set | Late 80 only (not Late 70 or Sniper), 0–50 whole cents. Skip a qualifying snapshot when the leader's price rose by at least this much over the prior 60 seconds. Logged as `late_antispike`. |
| `BTC_LATE_ANTISPIKE_SCOPE` | None | `snapshot` | Not set | What a Late 80 spike skips: `snapshot` skips only that snapshot and keeps watching; `market` takes no more Late 80 entries in that market (`late_antispike_market`). Sniper, Late 70 and Early are unaffected. |
| `BTC_LATE_SKIP_FLAGGED_SIDE` | None | `0` (off) | Not set | Late 80 only. At +60 s, run the Early skip filter on the side BTC is on; if it fires, Late 80 does not buy that side for the rest of the market (`late_flagged_side`) but can still buy the other side. |
| `BTC_LATE_SNIPER_ENABLED` | None | On | Not yet deployed | Evaluate one snapshot nearest the target. |
| `BTC_LATE_SNIPER_TARGET_S_TO_CLOSE` | None | `60` | Not yet deployed | Target seconds remaining. |
| `BTC_LATE_SNIPER_TOLERANCE_S` | None | `6` | Not yet deployed | Inclusive window on either side; ties select the earlier snapshot. |
| `BTC_LATE_SNIPER_MAX_STRIKE_GAP_USD` | None | `20` | Not yet deployed | Absolute spot-to-strike distance must be strictly below this amount. |
| `BTC_LATE_SNIPER_MIN_PRICE_CENTS` | None | `50` | Not yet deployed | Inclusive sniper ask floor. |
| `BTC_LATE_SNIPER_MAX_PRICE_CENTS` | None | `95` | Not yet deployed | Inclusive sniper ask ceiling and taker limit cap. |

Late 80 anti-spike compares the leader side's price at the qualifying snapshot with the same side's price in the late snapshot nearest 60 seconds earlier, within 10 seconds either way. The late snapshots are already captured every 5 seconds. For example, with `10`, a leader that went from 75¢ to 85¢ in the last minute is skipped, while 76¢ to 85¢ can trade. With `BTC_LATE_ANTISPIKE_SCOPE=snapshot` (the default), a skipped snapshot is not final: the rule keeps watching and can buy a later snapshot in its window that has not spiked. If every qualifying snapshot spiked, the verdict is `late_antispike`. With `market`, the first spiked snapshot ends Late 80 for that market: the log says `reason=late_antispike_market | ... | market skipped`, the verdict is `late_antispike_market`, and no later snapshot can buy, even at a calm 80¢. This matches the paper arm `late_leader_80_90_calm_antispike15_skipmarket`. The skip is remembered in memory for the current market only. After a restart, capture joins the current market only within its first 2 minutes, long before the Late 80 window (5:00–2:00 left), so no spike history is lost; a restart later than that takes no late entries at all in that market and resumes with the next one.

Late 80 flagged side (`BTC_LATE_SKIP_FLAGGED_SIDE=1`, default off) reuses the Early skip filter once per market at +60 s, whether or not Early trades. It takes the captured snapshot nearest +60 s (within 3 seconds, ties to the earlier one), finds the side BTC is on against the strike, and checks the live skip-filter parts for that side with the live settings (`BTC_SKIP_STREAK_MIN`, `BTC_SKIP_RANGE_HOURS`/`BTC_SKIP_RANGE_PCT`, `BTC_SKIP_TREND_USD`), even when `BTC_SKIP_MODE` is off. If any part fires, Late 80 buys nothing on that side for the rest of the market; it can still buy the other side. Sniper, Late 70 and Early are unaffected. Missing inputs never block (the same as `BTC_SKIP_MISSING_DATA=trade`), and neither does a market with no snapshot near +60 s or BTC exactly on the strike. The +60 s result is logged as `late flag gate | ... | reason=late_flagged_side` (or `late_flag_clear` / `late_flag_missing`) and saved in `late_entry_verdicts` under rule `leader_flag`; the first blocked Late 80 snapshot logs `late flagged side | ... | skipped`, and if that was why Late 80 did not buy, its verdict is `late_flagged_side`. A spike is checked first, so with `BTC_LATE_ANTISPIKE_SCOPE=market` a spike on the flagged side still ends Late 80 for the market. The result is kept in memory for the current market only. After a restart within the first 2 minutes the gate is still decided if capture was running at +60 s; otherwise it counts as missing data and does not block. A restart after that takes no late entries in that market at all. If no snapshot exists near 60 seconds earlier, the entry is allowed and `late_antispike_missing` is logged. The startup `trade late setup` line shows `Late 80 antispike=off` or the cents and scope, for example `Late 80 antispike=15 (market)`.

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
| `BTC_SAFETY_DAILY_LOSS_LIMIT_USD` | `DAILY_LOSS_LIMIT` | Off | `400` (startup log) | Stop new entries once net realized live P&L reaches this loss in the US Eastern day, which starts at 9 PM Pacific. It is read from saved trades, so restarts and redeploys do not reset it. Logged as `trade totals \| Today \| net ... \| room ... \| limit ...` next to the `Deploy` line, at startup and after each settled trade. |
| `BTC_SAFETY_DEPLOY_LOSS_LIMIT_USD` | None | Off | Not yet deployed | Block all new live entries until restart when net P&L from live trades reconciled since process start reaches this loss. Use a positive dollar amount (e.g. `200`), or `off`. Wins offset losses: $400 won and $200 lost leaves +$200 and $400 of room before a $200 loss limit. Existing orders continue to be managed. |
| `BTC_SAFETY_MAX_CONSECUTIVE_LOSSES` | `MAX_CONSECUTIVE_LOSSES` | Off | Default | Halt after this many sequential losing live trades until resumed. |
| `BTC_SAFETY_BALANCE_TOLERANCE_CENTS` | `BALANCE_TOLERANCE_CENTS` | `5` | Default | Account balance reconciliation tolerance, plus one cent per requested contract for rounding. |
| `BTC_SAFETY_MAX_API_ERRORS` | `MAX_API_ERRORS` | `3` | Default | Halt after this many successive unexplained failures of an operation. |
| `BTC_SAFETY_MAX_CLOCK_SKEW_S` | `MAX_CLOCK_SKEW_S` | `10` | Default | Refuse signed requests if measured skew exceeds this many seconds. |

Example of the two loss lines together:

```
trade totals | Today | net -$35.20 | room $364.80 | limit $400.00 | since Dec 31 9:00 PM PST
trade totals | Deploy | net +$12.00 | room $212.00 | limit $200.00
```

`Today` counts every live trade settled since the last 9 PM Pacific, across all deploys; `Deploy` counts only trades settled since this process started. Both are net: wins offset losses. `python trader.py status` also shows `pnl_today_live`, `pnl_today_since` and `daily_loss_limit`.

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
## Coin worker and allocator

### Railway setup (paper first)

Create a separate Railway service named `crypto-15-bot`, sourced from the reviewed feature branch with automatic deploys disabled until approved. Use the repo root, one replica, no public domain, and set the **Start Command** to `python coin_bot.py` (overrides the BTC `Procfile`). Python 3.12 and `requirements.txt` are shared. Leave the collector and `btc-15-bot` services unchanged for this paper stage.

| Variable on `crypto-15-bot` | Paper setup / default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (use the actual shared Postgres service name) | The same database **and search path** used by BTC for coordination. The coin worker uses separate `coin_trader_orders`, `coin_trader_fills`, and `coin_trader_state` tables. |
| `COIN_LIVE` | `0` | `1` explicitly permits real coin orders. |
| `COIN_KILL_SWITCH` | `0` | `1` stops new coin orders while continuing to manage existing ones. |
| `COIN_KALSHI_ENV` | `prod` | Use a separate, nonproduction database if testing on `demo`. The allocator requires `prod`. |
| `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY` | Unset for fresh paper DB; required for live/allocator/management of any existing live orders | Use Railway secrets; the allocator needs an unrestricted key authorized to transfer between subaccounts. |
| `COIN_ETH_ENABLED`, `COIN_SOL_ENABLED`, `COIN_XRP_ENABLED` | `1`, `1`, `1` | Per-coin switches. Turning a signal off does not stop its order management. |
| `COIN_ETH_CONTRACTS`, `COIN_SOL_CONTRACTS`, `COIN_XRP_CONTRACTS` | `1` each | Positive whole count, or a percentage such as `1%` of available Subaccount 1 cash at entry. Percentage sizing requires live balance. |
| `COIN_DAILY_LOSS_LIMIT_USD`, `COIN_DEPLOY_LOSS_LIMIT_USD` | `5`, `5` | Shared realized P&L stops across all coin rules; Eastern calendar day and process lifetime, respectively. Both accept `off`. |
| `COIN_MAX_SPREAD_CENTS` | `2` | Maximum entry spread, in cents. |
| `ALLOCATOR_ENABLED` | `0` | Explicit `1` allows same-shard transfers independently of `COIN_LIVE`. |
| `ALLOCATOR_TARGETS` | `0:100,1:0` | Percent of combined Exchange 2 cash held by BTC (0) and coins (1). Do not set `0:90,1:10` without approval. |
| `ALLOCATOR_MAX_TRANSFER_CENTS`, `ALLOCATOR_MAX_DAILY_CENTS` | `1000`, `2500` | Gross transfer caps per move and per Eastern day, including uncertain attempts. |

For each `<COIN>` (`ETH`, `SOL`, or `XRP`), `COIN_<COIN>_EARLY`, `COIN_<COIN>_LATE80`, `COIN_<COIN>_LATE80_CALM`, `COIN_<COIN>_LATE70`, and `COIN_<COIN>_SNIPER` are `0`/`1` switches. Defaults follow the replay below: ETH has only `EARLY` on (gap $1.1428); SOL and XRP have only `LATE80` on, with `LATE80_CALM=0` (no range filter). Optional distance overrides in dollars are `COIN_<COIN>_EARLY_GAP_USD`, `COIN_<COIN>_CALM_RANGE_USD`, and `COIN_<COIN>_SNIPER_GAP_USD`. Early uses the 1:00 scan, 40–69¢ and 70¢ lockout, without BTC-specific historical skip filters. Pacific logs show startup settings, signal verdicts, and per-coin/per-rule live totals. The separate collector remains the source of historical snapshots.

### Rule replay (collector data, Dec 28 04:30 – Jan 1 00:45 UTC)

`RESEARCH_DB_URL=<read-only URL> python coin_replay.py` reproduces this table. The replay uses one contract, the ceiling ask plus the taker fee `ceil(7·p·(1−p))`¢, and the live 2¢ spread guard. Halves split each coin's 361 settled markets by close time. BTC distances are scaled by coin volatility: the 1x early gap, $35 on BTC, is about half of each coin's median 15-minute move (ETH $2.31, SOL $0.098, XRP $0.0012). The calm range ($53 on BTC) and sniper gap ($20 on BTC) use the same ratio. Net is in cents per contract; each half shows n / net.

| Coin | Rule | n | Win % | Net ¢ | 1st half | 2nd half |
|---|---|---|---|---|---|---|
| ETH | Early 1:00, gap 0.5x ($0.57) | 148 | 62.8 | +0.10 | 67 / −5.04 | 81 / +4.36 |
| ETH | **Early 1:00, gap 1x ($1.14)** | 63 | 73.0 | **+7.41** | 26 / +7.27 | 37 / +7.51 |
| ETH | Early 1:00, gap 1.5x ($1.71) | 25 | 76.0 | +9.08 | 10 / +2.60 | 15 / +13.40 |
| ETH | Early 1:00, gap 2x ($2.29) | 8 | 87.5 | +21.50 | 2 / −19.50 | 6 / +35.17 |
| ETH | Late 80, non-calm | 151 | 85.4 | −1.40 | 78 / −4.92 | 73 / +2.37 |
| ETH | Late 80, calm (<$1.73) | 97 | 86.6 | −0.22 | 51 / −2.59 | 46 / +2.41 |
| ETH | Late 70 | 34 | 70.6 | −6.71 | 24 / −6.54 | 10 / −7.10 |
| ETH | Sniper, gap <$0.65 | 36 | 80.6 | −3.17 | 25 / −4.52 | 11 / −0.09 |
| ETH | Sniper, gap <$1.31 | 45 | 80.0 | −4.71 | 30 / −5.13 | 15 / −3.87 |
| SOL | Early 1:00, gap 0.5x ($0.024) | 162 | 61.7 | −1.06 | 72 / −5.26 | 90 / +2.31 |
| SOL | Early 1:00, gap 1x ($0.048) | 68 | 67.6 | +2.94 | 24 / +9.21 | 44 / −0.48 |
| SOL | Early 1:00, gap 1.5x ($0.072) | 16 | 68.8 | +3.31 | 4 / +32.00 | 12 / −6.25 |
| SOL | Early 1:00, gap 2x ($0.096) | 6 | 66.7 | +0.00 | 1 / +30.00 | 5 / −6.00 |
| SOL | **Late 80, non-calm** | 176 | 89.8 | **+3.56** | 83 / +3.04 | 93 / +4.02 |
| SOL | Late 80, calm (<$0.073) | 114 | 90.4 | +4.01 | 55 / +0.91 | 59 / +6.90 |
| SOL | Late 70 | 21 | 81.0 | +2.29 | 13 / +6.08 | 8 / −3.88 |
| SOL | Sniper, gap <$0.028 | 34 | 88.2 | +7.26 | 24 / +7.04 | 10 / +7.80 |
| SOL | Sniper, gap <$0.055 | 41 | 85.4 | +2.29 | 28 / +3.46 | 13 / −0.23 |
| XRP | Early 1:00, gap 0.5x ($0.0003) | 166 | 61.4 | −0.78 | 88 / +3.10 | 78 / −5.17 |
| XRP | Early 1:00, gap 1x ($0.0006) | 71 | 66.2 | +0.83 | 44 / +5.32 | 27 / −6.48 |
| XRP | Early 1:00, gap 1.5x ($0.0009) | 17 | 70.6 | +3.88 | 8 / −4.25 | 9 / +11.11 |
| XRP | Early 1:00, gap 2x ($0.0012) | 4 | 100.0 | +33.00 | 0 / – | 4 / +33.00 |
| XRP | **Late 80, non-calm** | 177 | 90.4 | **+4.22** | 94 / +4.47 | 83 / +3.94 |
| XRP | Late 80, calm (<$0.00091) | 119 | 89.9 | +3.50 | 66 / +4.71 | 53 / +1.98 |
| XRP | Late 70 | 15 | 93.3 | +14.20 | 7 / +21.29 | 8 / +8.00 |
| XRP | Sniper, gap <$0.00034 | 22 | 77.3 | −6.32 | 12 / −12.25 | 10 / +0.80 |
| XRP | Sniper, gap <$0.00069 | 26 | 80.8 | −3.88 | 14 / −9.43 | 12 / +2.58 |

Enabled by default (bold): **ETH Early 1:00 at 1x**, **SOL Late 80 non-calm**, and **XRP Late 80 non-calm**. Each has at least 63 trades and a positive net in both halves. Left off:
- ETH Late 80, Late 70, and sniper: negative overall.
- SOL and XRP early: one half is negative at 1x, and wider gaps have too few trades.
- SOL sniper (+7.26¢): only 10 trades in the second half, it drops to +3.10¢ without the spread guard, and it turns negative at 2x.
- XRP Late 70 (+14.20¢): only 15 trades.
- Late 80 calm: similar to non-calm but with fewer trades.

These are candidates to revisit once more data exists.

Limits: collector snapshots are about 6 s apart for the first 2 minutes, then about 30 s apart. The calm filter therefore uses at least 6 spots in the prior 180 s, not BTC's 20. The sniper uses the snapshot nearest 60 s to close, within ±15 s. Late 80 uses the first qualifying 30 s snapshot, so live entries, which are checked every 5 s, can trigger earlier at slightly different prices. The sample covers only four days, and the replay does not model live slippage or depth.

### Before approving production trading or transfers

1. Keep `COIN_LIVE=0` and `ALLOCATOR_ENABLED=0`. Verify there are no unreconciled BTC orders before changing BTC's subaccount scope. An unset BTC subaccount can aggregate cash and fills across both wallets.
2. After separate approval, run the reviewed code on the existing `btc-15-bot` service, still using `python bot.py`. Keep its strategy, sizing and other settings; set `BTC_KALSHI_SUBACCOUNT=0` (remove or align legacy `KALSHI_SUBACCOUNT`), verify `BTC_KALSHI_EXCHANGE_INDEX=2`, and set `BTC_ALLOCATOR_COORDINATION=1`. Keep only one upgraded BTC worker running; do not overlap with or roll back to an uncoordinated worker while coins trade or the allocator is active. Verify the log `BTC allocator coordination lease acquired`. Production coin entries and new allocations require that lease. During a rolling deploy the previous replica may still hold the lease; the new worker logs `lease unavailable | attempt=N | ... | retry_in=Ns` and keeps trading BTC. A single background thread, `btc-allocator-lease`, owns the lease, so lease database work never runs inside trading or order management and never holds the trade lock. It starts once trader tables exist and retries with backoff of 5, 10, 20 and 40 seconds, then every 60 seconds. Each attempt is bounded by the database connect and statement timeouts. It never breaks or takes over a held lock, and it takes the lease once the old replica exits. While held, the lease is checked every 60 seconds from a separate connection; if its session no longer holds the lock, the worker logs `lease lost` and reacquires it the same way. If the check itself cannot reach the database, the lease is kept and checked again later. On a normal process exit the thread is stopped before the lease is released: a lease query in flight is cancelled on the database, no new one starts, and shutdown waits up to 15 seconds for a connect already under way (the connect timeout is 10 seconds). A stopping worker never takes the lease; if a connect somehow outlasts the wait, the log says `lease keeper still finishing a database connect at shutdown`. `python trader.py status` reports `allocator_lease_holders`: the number of database sessions holding the lease, read from `pg_locks` without taking it. `1` is expected while a coordinated worker runs, `0` means none holds it, and empty means unknown. Whether a particular worker holds it is shown by its own `lease acquired`, `lease unavailable` and `lease lost` logs.
3. With user approval, configure the target split and enable the allocator if needed. Verify Exchange 2 Subaccount 1 has sufficient confirmed cash before setting `COIN_LIVE=1`, and verify the intended coins are enabled with one contract each. Only Subaccount 1 / Exchange 2 is traded by the coin bot. Do not trade or move money manually in either wallet while the workers are active.

The allocator runs in the coin worker, avoiding an extra service or competing writer. It runs between 2:00 and 9:00 after the market opens, uses the shared order reservation lock, and skips if either bot has an unreconciled live order. It only reallocates cash already on Exchange 2; it does not move cash across shards. A transfer is durably journaled before one Kalshi POST. Both traders reject stale pre-transfer balance baselines and pause new live reservations until both account balances reflect the journaled changes.

If a transfer is `prepared` after a timeout, rejection, or process stop, **never resend or delete the row**. Consult Kalshi transfer history and both balances before resolving the exact journal entry. Keep both workers coordinated; a pending row intentionally blocks new live entries even when new allocations are disabled. A conclusively completed but unacknowledged move can be advanced to `submitted` after operator verification so the allocator can confirm the balances. Use `verified_not_sent` only if nonexecution is conclusively verified; if uncertain, leave the gate closed.
