# BTC 15 Bot

Kalshi BTC 15-minute market predictor, rebuilt around the Mastermind points scorer (`scoring.py`).
Paper only unless trading is explicitly turned on (see "Trading" below). No strategies carried over from the old bot; tuning constants are starting values to re-tune on new data.

Run tests: `pip install -r requirements.txt pytest && pytest`. The trader tests use sqlite by default; set `TEST_DATABASE_URL` to a PostgreSQL URL to run `test_trader.py` against PostgreSQL instead (one schema per test, dropped afterwards).

## Run
- `pip install -r requirements.txt`, set `DATABASE_URL` (Railway Postgres), then `python bot.py`.
- Railway: new project, new Postgres, `Procfile` runs `bot.py` as a worker. The predictor needs no Kalshi keys (public read-only data); placing orders and `check_kalshi.py`'s login and balance checks do (see "Trading").
- Each Kalshi `KXBTC15M` market gets one prediction ~1 minute after it opens (UP / DOWN / STAY), graded against Kalshi's official result. STAY is not graded.

## Trading (real money: off unless you turn it on)

Files: `kalshi_client.py` (signed Kalshi REST), `risk.py` (the rules), `trader.py` (entry, cancel, reconcile, plus a small CLI), `check_kalshi.py` (connection check). `fake_exchange.py` is a strict local stand-in for Kalshi that the trading tests use. `bot.py` does not call the trader yet; the two calls are described under "Calling it from bot.py".

**Safety model.** Paper by default: with `LIVE` unset, `trader.enter()` only records the intent in the database (`mode = 'paper'`) and makes no network call. A real order needs `LIVE=1`, credentials, no kill switch and no halt, and every real order is sent from one function (`Trader._enter_live`) after its database row is written. One contract per market, one attempt per market, one market at a time, resting limit orders only (post-only, never chasing), each with its own expiry on Kalshi's side.

### The rules (environment variables)
Unset means the default shown. An invalid value is an error that names the variable (`enter()` returns `error` and sends nothing, and `check_kalshi.py` stops); it never silently falls back to a default.

| Variable | Default | What it does |
|---|---|---|
| `LIVE` | off | Exactly `1` places real orders. Unset, empty or `0` is paper. Anything else (including `true`, `yes`, `on`) is an error and the trader refuses to run, so a typo never trades. |
| `KILL_SWITCH` | off | Any value except empty, `0`, `false`, `no` or `off` blocks entries and cancels resting orders. |
| `KALSHI_ENV` | `prod` | `prod` or `demo`. Demo and prod keys and money are separate. |
| `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY` | unset | The API key, with read and write permission. The private key is the PEM text (real line breaks, or written as `\n`, with or without quotes). Never a file in the repo, never logged. Ed25519 and RSA keys both work. |
| `KALSHI_EXCHANGE_INDEX` | `2` | Exchange shard of `KXBTC15M` (Crypto & Commodities). The money must be on this shard; API orders do not move funds between shards. |
| `CONTRACTS_PER_MARKET` | `1` | 1 to 50. |
| `MIN_ENTRY_CENTS`, `MAX_ENTRY_CENTS` | `40`, `60` | Price band of the contract being bought. |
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
3. The price is inside the band and passive: it must not take liquidity (UP needs limit below the YES ask; DOWN needs 100 minus limit above the YES bid).
4. The BTC price age and the Kalshi quote age are given and fresh enough.
5. The ticker is a `KXBTC15M` market with enough time left; no kill switch or halt; no earlier attempt on this market; no other live market still open or unreconciled; the optional loss limits.
6. Checked against Kalshi just before sending: the market is `active`, on the configured shard and closes in time, and the shard balance covers the cost.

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
1. In Kalshi, create a new API key with read and write permission. Keep the key id and the private key.
2. Railway, worker service, Variables: set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY` (the whole PEM, BEGIN and END lines included). Leave `LIVE` unset. Redeploy.
3. Run the read-only check, then `--place-test-orders`. Fix every `[FAIL]` first.
4. Wire the two calls into `bot.py` (next section). With `LIVE` unset they run as paper: `trade paper` log lines and `mode = 'paper'` rows, and the trader makes no network calls. Watch a few markets that way.
5. Set `LIVE=1` and redeploy. The defaults are 1 contract, 40 to 60 cents, one order per market.
6. Watch the first market in the logs: `trade order`, `trade fill`, `trade cancel`, `trade reconcile`. Raise `CONTRACTS_PER_MARKET` only after a few clean markets.

### Stopping it
- `railway ssh -- python trader.py kill` sets a database kill flag. It is checked on every entry and every `manage()` call, which cancels what is resting. Undo with `python trader.py unkill`.
- Or set `KILL_SWITCH=1` (or `LIVE=0`) in the Railway variables and redeploy. The new process refuses entries and cancels leftover resting orders on its first `manage()` call.
- Last resort: delete the API key in Kalshi. The bot can then neither send nor cancel anything, so also cancel whatever is resting in Kalshi.
- Backstop: every live order carries an expiry on Kalshi's side (`ORDER_TTL_S`, and never later than `CANCEL_BEFORE_CLOSE_S` before the close), so a dead bot cannot leave an order resting into the close.

`python trader.py status` prints the mode, settings (no secrets), kill and halt state, open orders, the last 10 orders and today's live P&L. `python trader.py halt "reason"` halts by hand and `python trader.py resume` clears a halt (and restarts the consecutive-loss count). `python trader.py manage` runs one `manage()` cycle.

### Halts (always on)
Trading stops, resting orders are cancelled and nothing new is sent until `python trader.py resume`. The reason is in the log (`trade halt | reason=...`) and in `trader.py status`.
- Credentials or permission rejected (401, 403), a bad configuration, not enough money (`insufficient_balance`, `insufficient_shard_balance`), or this computer's clock being more than `MAX_CLOCK_SKEW_S` off Kalshi's (`clock_skew`: signed requests would be refused, so nothing is signed).
- `MAX_API_ERRORS` unexplained errors or timeouts in a row from the same call (a success of a different call does not reset the count), or any API error it does not recognise.
- Before every live entry it asks Kalshi for the orders on that market. An order there that is not cancelled-with-nothing-filled and that this bot's database did not write (a wiped database, another process) halts trading (`unowned_orders`).
- An order whose side, price or size read back differently from what was sent (`order_mismatch`), an order status it does not know, or a cancel that will not take.
- Reconcile, after every market, checks the fills and the balance against the books: fills the bot did not place (`unknown_fill`), fills that do not add up, a balance that stays off by more than the tolerance for 2 minutes (`balance_mismatch`), or a filled market still unsettled 10 minutes after the close.
- Optional: `MAX_CONSECUTIVE_LOSSES`.

An order whose outcome is unknown (timeout, 5xx) is never sent again. `manage()` looks it up by its `client_order_id` (`b15:<ticker>:<yes|no>`, the same every time for a market and side) and resolves it.

### Calling it from bot.py
`bot.hand_to_trader(decision)` (on the data-capture branch) is a no-op hook called once per newly saved prediction, at open+60..80 s, with a dict. `trader.enter_decision(decision)` takes that dict as it is, so the wiring is a thin adapter:

    import trader

    def hand_to_trader(decision):
        trader.enter_decision(decision)

    # and in the main loop, every cycle (20 s or faster), whether or not there was a signal:
    trader.manage()

`enter_decision` reads only these keys. Everything else in the dict (`spot`, `strike`, the sizes, `spread`, the scores) is ignored.

| Key | Meaning and unit | When it is missing or unusable (nothing is sent, the market is skipped with this reason) |
|---|---|---|
| `ticker` | market ticker, must start with `KXBTC15M-` | `wrong_series` |
| `decision` | `"UP"` buys YES, `"DOWN"` buys NO, `"STAY"` does nothing; case and spaces are ignored | `STAY`: `stay`; anything else, including `None`: `bad_direction` |
| `yes_bid`, `yes_ask` | best YES bid and ask in **dollars strictly between 0 and 1** (Decimal, float, int or text). A sub-cent price is rounded against us: the bid down, the ask up | `None` (unreadable book or an empty side): `no_quote`. A number outside 0..1 (so cents such as 47 by mistake), NaN or non-numeric text: `bad_price`. Then the usual guards: `crossed_book`, `spread_too_wide`, `price_out_of_band` |
| `book_at`, `decided_at` | when the book was read and when the decision was made, on the bot's corrected clock (aware datetime, ISO text or Unix seconds). The quote's age is `decided_at - book_at` | either one `None` or unparsable, or `book_at` after `decided_at`: `quote_age_unknown`. Older than `MAX_QUOTE_AGE_S`: `quote_stale` |
| `spot_age_s` | age of the BTC price in seconds (float, int or Decimal) | `None` or not a number: `spot_age_unknown`. Older than `MAX_SPOT_AGE_S`: `spot_stale` |
| `close_time` | market close (aware datetime, ISO text or Unix seconds); optional | `None` skips only this check. If it is given and closer than `CANCEL_BEFORE_CLOSE_S + 30` s: `too_close_to_close`. Live trading also reads Kalshi's own close time |

The price it rests at joins the best bid on its side and never crosses the book: `UP` buys YES at `yes_bid`; `DOWN` buys NO at `100 - yes_ask` cents, which Kalshi's order API takes as a YES `ask` at `yes_ask` (see "UP and DOWN on the wire"). Call it right when the decision is made, from the bot's own loop and one thread, not from a queue: the ages are measured as of `decided_at`, so a decision handed over late is still judged on its own timestamps. A skip returns at once and a paper entry makes no network call. A live entry makes a handful of HTTP calls (market, balance, order, read-back; each limited to 5 s to connect and 15 s to answer), typically about a second in total.

`enter_decision` and `enter` return an `EntryResult` and never raise. Read `result.status`: `placed` (live order accepted; the read-back shows it resting, part filled or filled), `paper` (recorded, nothing sent), `skipped` (a guard said no, see `result.reason`; safe to call again next cycle), `halted` (kill switch or halt), `rejected` (Kalshi refused the order, or cancelled it the moment it was placed with nothing filled, reason `canceled_on_placement`; the market is done), `unknown` (the order may exist, for example an accepted order the read-back could not confirm; `manage()` resolves it; do not enter again), `error` (nothing sent: database, credentials or invalid settings; `result.reason` says which). `result.accepted` is true for `placed` and `paper`.

If the caller already has whole-cent numbers it can call `trader.enter(ticker, direction, limit_price_cents, spot_age_s, quote_age_s, best_bid, best_ask, close_time=None)` instead. Prices there are whole cents (an int or an integral float; 0.48 is refused), `best_bid` and `best_ask` are the YES book, `limit_price_cents` is the price of the contract being bought (the YES price for `UP`, the NO price for `DOWN`), and the ages are the caller's own. `trader.passive_limit(direction, best_bid, best_ask)` gives the resting price described above; it needs both quotes, so check for `None` first.

- `manage()` cancels orders that are due (TTL, close, kill switch, halt), refreshes live orders, and reconciles finished ones. A due cancel is sent before the order is read, so a read that fails or hangs cannot delay it. It never raises and makes no network call when there are no live orders, so call it every cycle. Kalshi itself also cancels each order at the expiry it was sent with (the TTL, or `CANCEL_BEFORE_CLOSE_S` before the close if that is sooner), so a stopped bot cannot leave an order resting.
- A market gets one attempt: a rejected, cancelled or expired order is not retried.
- Paper mode doubles as a shadow run: with `LIVE` unset every `enter_decision` call writes a `trader_orders` row (`mode = 'paper'`) or logs why it skipped, and no request is made. Run it that way on Railway first and read the rows and `trade skip` lines before setting `LIVE=1`.

### What is stored and logged
Created on first use: `trader_orders` (one row per market: intent, status, fills, result, cost, fees, payout, P&L, errors), `trader_fills` (one row per Kalshi fill) and `trader_state` (the halt and kill flags).

    SELECT ticker, direction, mode, status, price_cents, filled, result, pnl, error
    FROM trader_orders ORDER BY created_at DESC LIMIT 20;

Log lines read `trade <event> | key=value | ...`, with events `order`, `fill`, `cancel`, `paper`, `skip`, `reconcile`, `halt`, `resume` and `error`. Secrets are never logged; the key id is masked.

### Cautions
- Do not trade this Kalshi account by hand while the bot has an order open: fills it did not place halt trading, and so does moving money in or out (the balance check).
- Not verified against the real exchange (nobody had a key when this was built): authenticated calls (balance, create, read back and cancel), whether Kalshi accepts an order on a market that has not opened yet, and how soon the settlement payout shows in the balance. The formats come from Kalshi's docs (read Dec 24, 2026) and are tested against a strict local fake. The check above is how to find out, with at most about 2 cents at risk.
