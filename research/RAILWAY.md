# Run research on Railway without leaving a laptop on

## Prospective overnight paper comparison

This is a **separate, research-only worker**. It reads the live bot's existing
`public.markets` and `public.snapshots` and writes only
`research.paper_experiments` and `research.paper_observations`. It submits no
orders, makes no Kalshi requests, and does not change the live bot's
settings or tables. It needs the live bot's snapshot capture to stay enabled.
Database reads still share resources with the live service; use one replica and
stop this worker if there is contention. Its only outside request is one public,
unauthenticated Coinbase 1-minute candle request per market (the hour before
open), made outside the :14:30-:18:30-style open blackout used by the collector.

1. Create a new empty Railway service, **BTC Paper Comparison**. Before connecting
   the GitHub source, set its custom start command to `python -m research.paper`.
   If Railway cannot stage this command first, do not connect/deploy the service
   until it can: the repository's default Procfile starts the live bot.
2. Set `DATABASE_URL` to a reference to the same Postgres as the live bot. Do
   not give this service trading variables or Kalshi credentials.
3. Connect the repository on branch **research-paper-overnight**, not main,
   keep one replica, and deploy the paper service only. Set a restart-on-failure
   policy so a transient database failure is visible and the worker can restart.
   Do not redeploy or reconfigure the live bot or existing research services.
4. The `PAPER START` log shows the persisted UTC experiment start. Version 4
   uses experiment ID `delayed_gap_v4`; it starts a fresh prospective sample
   when first deployed, while earlier v1/v2/v3 results remain stored (see
   `python -m research.paper --report --experiment delayed_gap_v3`).
   Only markets opening **after the v4 start** are included, even on restart;
   existing history is never retrospectively included. After each market has
   been open three minutes the worker records one immutable observation per market and prints
   `PAPER OBSERVATION`. When the totals change, at most once an hour
   (`PAPER_SUMMARY_SECONDS`, default 3600), it logs a compact `PAPER SUMMARY`
   line plus one `PAPER <strategy>:` line per gap rule (accuracy, both Wilson
   bounds, net per contract). `--report` prints the full JSON, including
   per-UTC-day results. A market result remains pending until the live
   bot records the official settlement.
5. In the paper service shell, run `python -m research.paper --report` for the
   latest report, or stop only this service to end collection. The experiment
   and observations remain in Postgres. Restarting resumes the same experiment,
   including any newly recorded markets since the first start; it does not
   create a fresh holdout.

The frozen gap rules compare absolute spot/strike gaps strictly greater than $15,
$25, $35, $50, $62.50 and $65. Positive gaps select YES, negative gaps NO.
Mastermind is no longer evaluated.

Version 4 adds prior-hour volatility arms, using inclusive gaps like the
live bot and a 70c maximum entry (`above_cap` skip otherwise):

| Arm | Volatility bucket | Gap |
|---|---|---|
| `normal_vol_gap50_cap70` | normal | >= $50 |
| `choppy_vol_gap75_cap70` | choppy | >= $75 |

Volatility = sample stdev of the 60 one-minute Coinbase log returns in the hour
before open, times sqrt(15): the typical 15-minute move as a fraction of price.
Only candles finished by the open are used (the newest starts one minute before
it); at least 50 returns are required. Buckets: calm below 0.0014875, normal
0.0014875-0.002325, choppy above 0.002325. These are the research cut-offs of
$119 and $186 at BTC $80,000, converted to fractions so they scale with price
(about $74 and $116 at $50,000); they were not re-fitted. Each observation stores
`volatility` (fraction, dollars_15m, price, returns, bucket). If Coinbase is
unavailable the worker retries on later cycles and, one hour after open, records
the market with `missing_volatility`.

`calm_vol_gap35_min3_cap70` decides at minute 3: calm bucket, inclusive
|gap| >= $35 using spot at open+180 s, entry = the chosen side's ask at
open+180 s, at most 70c (`above_cap`). The live bot only snapshots up to
+120 s, so the paper worker reads the market state at exactly +180 s from
public one-minute history after the open blackout has ended: the Coinbase
candle finishing at +180 s (its close is the spot; it comes in the same
request as the volatility candles) and the Kalshi candlestick ending at
+180 s (its closing YES bid/ask; one public read-host request). No request
is sent inside the blackout, and requests stay at least 2 s apart. Candles
carry no displayed size, so this arm cannot require size >= 1. If either
candle is missing, the worker retries on later cycles and, one hour after
open, records `missing_capture`. Each observation stores the decision time,
spot, strike, gap, quote and their sources under `minute3`. (Observations
recorded by the first v4 deploy, commit 54fa208, used a live +180 s capture
instead; their `minute3` has `book_at_s` rather than `quote_source`.)

Scan-with-lockout arms (added to v4 after commit 571e747; earlier v4
observations do not contain them, and each arm's coverage uses only markets
recorded with it, shown as `observed=`):

| Arm | Gap | Cap |
|---|---|---|
| `scan_lockout_gap35_cap65` / `single60_gap35_cap65` | >= $35 | 65c |
| `scan_lockout_gap50_cap65` / `single60_gap50_cap65` | >= $50 | 65c |
| `scan_lockout_gap50_cap70` / `single60_gap50_cap70` | >= $50 | 70c |
| `scan_lockout_gap35_cap70` / `single60_gap35_cap70` | >= $35 | 70c |

The same four settings also run as early-lockout arms that buy only at 60 s:
`early5_lockout_*` (checks every 5 s from 5 s to 60 s) and `early15_lockout_*`
(checks at 15, 30, 45 and 60 s), for example `early5_lockout_gap50_cap70`.

Every 5 s from +5 s to +120 s the worker checks the gap (spot - strike) and the
price of the side BTC is on: YES ask if spot > strike, otherwise 1 - YES bid.
A `scan_lockout_*` arm is locked out for good (`locked_out`) at the first check
priced above its cap, even if the price later drops. Otherwise it buys at the
first of the 30/60/90/120 s marks with |gap| >= G and 40c <= price <= cap
(`no_trigger` if none). An `early*_lockout_*` arm locks out the same way on its
own checks up to 60 s and buys only at the 60 s mark. A `single60_*` arm makes
only the 60 s check, without lockout. None of these arms requires displayed
size (each stores `size_gate: false`; the few observations recorded by commit
508a8e8 lack that field and also required displayed size >= 1). Checks come from the live bot's ~1/s
`public.snapshots` rows (kind `open`), read from the database after the open
blackout, so no request is added: each check uses the latest row at or before
that second, at most 5 s old, with a valid book, a spot and `strike_known`;
otherwise the check is missing (`scan_checks_missing` lists them;
`missing_snapshots` if all are missing; `missing_snapshot` if no buy mark
could be checked). Each scan arm stores `lockout`
(second, price, gap), `trigger` (the buying mark with its snapshot second,
spot, strike, gap, side, price and size) and `missing_checks`; each single-60
arm stores its `check`.

`early5_lockout_gap35_cap75` is the same early lockout arm with 75c lockout and
entry cap (the live settings at the time it was added). Each of
`early5_lockout_gap35_cap65` and `..._cap75` also runs as a `_skipf` copy that
does not buy (`skip_filter`) when any of these fires for the entry side at 60 s:

- `streak3_same_side`: the 3 markets that opened 15, 30 and 45 minutes earlier
  all settled the same way as the entry side (from `public.markets`).
- `range_3h_extreme`: spot (the 60 s snapshot's) is in the top 20% (YES) or
  bottom 20% (NO) of the range of Coinbase 1-minute candle lows/highs that
  finished in the 3 hours before the decision, with spot included.
- `move_1h_with_entry`: spot minus the close of the candle finishing one hour
  before the decision exceeds $150 (YES), or is below -$150 (NO).

Each `_skipf` arm stores `skip_filter` (rules `fired`, rules `unavailable`,
streak, range low/high/position and 1-hour move). `fade_streak3` buys the
opposite side at 60 s when those 3 previous results all match, at the 60 s
snapshot's ask for that side (YES ask or 1 - YES bid), only between 5c and 95c,
with no gap or lockout condition; it stores the streak and the 60 s check.
Every observation stores `prior_results`. The worker waits (up to the one-hour
deadline) for all 3 previous results to be settled before recording. The
3-hour candles come in the same single Coinbase request as before, after the
blackout; no Kalshi request is added.

Late-entry arms (`research/late.py`) use the live bot's late snapshots
(`CAPTURE_LATE_INTERVAL_S`, about every 5 s to close; deployed 2026-12-29 03:30
UTC). After a market settles, the worker evaluates them once from
`public.snapshots` and records them in `research.paper_late_observations`
(experiment `delayed_gap_v4`). It reads only the database, with no requests.
Every settled market since 03:30 UTC that has late rows is backfilled. Entry =
the chosen side's ask (YES ask, or 1 - YES bid), taker fee, one per market per
arm. Leader = the side spot is on versus strike. 3-min range = max - min
snapshot spot over the prior 180 s, needing >= 20 spots, the oldest within 10 s
of the window start (else `missing_range`; never assumed calm).

| Arm | Rule |
|---|---|
| `late_leader_80_90` | first snapshot with 300-120 s left where the leader ask is 80-90c |
| `late_leader_80_90_calm` | first such snapshot where also the 3-min range < $53 |
| `late_leader_70_80_calm` | same with leader ask 70-80c |
| `late_leader_80_90_early` | first snapshot with 300-240 s left where the leader ask is 80-90c |
| `late_leader_80_90_early_calm` | same, and the 3-min range < $53 |
| `late_leader_70_80_early` | first snapshot with 300-240 s left where the leader ask is 70-80c |
| `late_leader_70_80_early_calm` | same, and the 3-min range < $53 |
| `late_leader_70_80_last90` | first snapshot with 90-45 s left where the leader ask is 70-80c |
| `late_trailer_30_45_3min` | snapshot nearest 180 s left (+-6 s): trailing side if ask 30-45c |
| `late_sniper_gap20_60s` | snapshot nearest 60 s left (+-6 s): leader if abs(gap) < $20 and ask 50-95c |

Price bounds are inclusive. Skip reasons include `missing_snapshot(s)`,
`missing_quote` (that side of the book was empty), `missing_strike`,
`no_trigger`, `out_of_range`, `gap_too_wide`. The worker logs
`PAPER LATE COVERAGE` (settled markets since 03:30 UTC, those with late rows,
recorded) and one `PAPER late_*` line per arm with the summary. To backfill and
print them on demand: `python -m research.late` (add `--json` for details).
Arms added later are filled into already-recorded markets from the same stored
snapshots (arms already recorded are never changed), logged as
`PAPER LATE ARMS ADDED`.

Four more skip-filter arms sit on `early5_lockout_gap35_cap70` (70c lockout
5–60 s, buy at 60 s, 40–70c), each with the 3h/20% range rule and a 1-hour
trend limit of $360 (strictly more, in the entry direction):

| Arm | Streak | Extra |
|---|---|---|
| `early5_lockout_gap35_cap70_skip_streak4` (baseline) | 4 | none |
| `early5_lockout_gap35_cap70_skip_streak3` | 3 | none |
| `early5_lockout_gap35_cap70_streak3_no55_60` | 3 | skip entry >= 55c and < 60c (`entry_55_60`) |
| `early5_lockout_gap35_cap70_streak3_gap50` | 3 | gap >= $50 (base `early5_lockout_gap50_cap70`) |

Streak 4 uses the markets that opened 15–60 minutes earlier
(`prior_results_4`); the rule fired is named `streak4_same_side`.

Gap strategies use a captured Coinbase spot and strike from seconds 55–60 and
a book snapshot from seconds 70–75 after open. **This spot is an approximation,
not the completed one-minute candle used in the historical research**, so
results are not an exact replication. Missing or stale observations are
recorded as skips; the worker waits three minutes for snapshot writes, and does
not later rewrite a missing observation. Markets never recorded in
`public.markets` are absent from the denominator.

For each signal, the simulated entry is the displayed YES ask or 1 minus the
YES bid for NO, only when at least one contract is displayed. The worker reads
the snapshot after the fact and cannot know whether an order would have filled
at that price; no actual or guaranteed fill is claimed. Net results use the
one-contract taker fee, and exclude slippage. `signal_accuracy` includes all
settled signals, even without quotes; `accuracy` and P&L include settled
simulated entries only. Coverage is the share of observed markets with signals.
The quote snapshot must occur after the signal timestamp; otherwise the trade
is recorded as `quote_precedes_signal`.
`skip_reasons` and the observed market count expose
missing inputs; `accuracy_wilson95` assumes independent markets and can
overstate confidence. Daily figures may be very small. No regime classification
is produced because the snapshots do not contain the necessary historical
features. Reviewing the same growing sample repeatedly is exploratory; reserve
later untouched data for a final check.

### Approved shadow comparisons and auto mode (shadow only)

The same paper worker runs the four approved side-by-side comparisons and the shadow-only auto mode
(`research/shadow.py`). Nothing here submits orders or changes the live bot.

| Comparison | Baseline (frozen label) | Challenger(s) |
|---|---|---|
| Early | `early_frozen_20261231_cap70`: live settings read from Railway on 2026-12-31 ($35, buy at +60s, 40-70c, lockout checks every 5s from +5s to +60s at 70c, skip filter on with missing data = trade, 3h range 20%, streak 4, 1h trend $360) | `early_frozen_20261231_cap69` (same, 69c entry cap, lockout still 70c); reference `early5_lockout_gap35_cap70` (no skip filter, paper sampling) |
| Late 70 | `late_leader_70_80_last90` (70-80c, 1:30-0:45 left, as live through 2026-12-31) | `late_leader_70_80_early_calm` (calm 70-80c, 5:00-4:00 left) |
| Late 80 | `late_leader_80_90_calm` (calm, 5:00-2:00 left) | `late_leader_80_90_early_calm` (calm, 5:00-4:00 left) |
| Sniper | none (compared with not trading) | `late_sniper_gap20_60s` |
| Early big gap | `early_frozen_20261231_cap69` | `early_gap60_under65_trend360`: \|gap\| >= $60 at +60s, 40c to under 65c, 70c lockout every 5s from +5s, skip only when the 1-hour move (spot at +60s minus the Coinbase 1-minute close one hour earlier) exceeds $360 in the entry direction; a missing move trades. Prospective from 2027-01-01 05:30 UTC (21:30 PST Dec 31); earlier markets are replay only. |
| Early skip-rise | `early_frozen_20261231_cap69` | `early_frozen_20261231_cap69_skiprise5`: the frozen 69c baseline, skipped when the entry side's price at the +60s buy is >= 5c above its price at the latest observed check at or before +30s (as live BTC_ENTRY_SKIP_RISE_CENTS=5, 3f342d8; none = trades). |
| Early 75c lockout | `early_frozen_20261231_cap69` | `early_frozen_20261231_cap69_lock75`: the frozen 69c baseline with the lockout raised to 75c (every 5s from +5s); entry cap stays 69c. No 75c-lockout / 70c-cap variant is tracked. |
| Late 80 anti-spike | `late_leader_80_90_calm` | `late_leader_80_90_calm_antispike15`: the calm 80-90c 5:00-2:00 rule, mirroring live 3f342d8 (BTC_LATE_ANTISPIKE_CENTS=15): a snapshot is not bought when the leader's price rose >= 15c since the late snapshot nearest 60s earlier (within 10s), checked before the calm range; only that snapshot is skipped, so a later one in the window can still buy. No earlier snapshot (or no quote there) = buys. |
| Late 80 anti-spike, skip market | `late_leader_80_90_calm` and `late_leader_80_90_calm_antispike15` | `late_leader_80_90_calm_antispike15_skipmarket`: the same 15c / 60s (+/-10s) anti-spike check, but the first spiked snapshot ends the market (reason `late_antispike_market`): no Late 80 entry for the rest of it. Approved 2027-01-01 after live KXBTC15M-27JAN011330-30 skipped 87/84/83c spikes, bought 80c 15s later and lost. Prospective from 2027-01-02 00:15 UTC (16:15 PST Jan 1). |
| Late 80 / Sniper Early-gate same side | `late_leader_80_90_calm` / `late_sniper_gap20_60s` | `late_leader_80_90_calm_earlygate_sameside` / `late_sniper_gap20_60s_earlygate_sameside`: the base rule, but the entry is skipped (`early_filter_same_side`) when the live Early skip filter (streak 4, 3h range 20%, 1h $360, missing data = trade), evaluated at +60s for the side BTC is on at +60s whether or not Early buys (observation `gate60`), fired for the same side the Late entry buys. No early observation = `missing_gate` (unknown). Older markets get `gate60` backfilled from Coinbase candles (40 per loop) and their `missing_gate` arms re-evaluated (`regated`). Prospective from 2027-01-02 00:30 UTC (16:30 PST Jan 1). |
| Sniper 24h trend guard | `late_sniper_gap20_60s` | `late_sniper_gap20_60s_trend24_guard`: the Sniper, but skipped (`trend24_with_side`) when the side it buys agrees with a strong 24h BTC trend at 1:00 left (trend study): change = Coinbase 1-minute close at the candle finishing at 1:00 left / close 1440 minutes earlier - 1; strong = abs(change) > (sample std of the prior 7 days of 1-minute log returns, at least 3 days) x sqrt(1440); with = YES when change > 0, NO otherwise. Candles: `research.paper_btc_minutes`, seeded once from `research.candle_history`, then public Coinbase 1-minute candles (up to 20 paced requests per loop, outside the open blackout). Not yet synced = `missing_trend` (unknown), re-evaluated (`retrended`) once synced. Prospective from 2027-01-02 03:45 UTC (19:45 PST Jan 1). |
| Sniper 48h-extreme guard | `late_sniper_gap20_60s` / `late_sniper_gap20_60s_trend24_guard` | `late_sniper_gap20_60s_extreme48_guard` (standalone) and `late_sniper_gap20_60s_trend24_extreme48_guard` (stacked on the 24h guard: skipped if either fires): skip (`toward_48h_extreme`) when the Sniper buys toward a nearby 48h extreme - pos = (close - 48h low) / (48h high - 48h low) over the 2880 Coinbase 1-minute candles ending with the one finished at 1:00 left (1-minute highs/lows; flat = .5); YES with pos >= 0.8 or NO with pos <= 0.2 (batch trend study). `research.paper_btc_minutes` now keeps high/low; older rows are repaired (candle_history in the database, Coinbase rows re-fetched within the 20-request budget); unrepaired or unsynced = `missing_trend` (unknown), re-evaluated (`retrended`). Prospective from 2027-01-02 04:30 UTC (20:30 PST Jan 1). |
| Late 80 not the +60s side | `late_leader_80_90_calm` | `late_leader_80_90_calm_notside60`: the calm Late 80 rule, but skipped (`same_side_as_60s`) when it buys the side BTC was on vs the strike at +60s (snapshot nearest +60s within 3s, as gate_study.py). No snapshot there or spot = strike: `missing_side60` (unknown). Post hoc from live fills. Prospective from 2027-01-02 04:15 UTC (20:15 PST Jan 1). |
| Late 80 4h trend guard | `late_leader_80_90_calm` | `late_leader_80_90_calm_trend4h_guard`: the calm Late 80 rule, but skipped (`trend4h_with_side`) when its side agrees with a strong 4h BTC trend judged at the last 1-minute candle finished by the buy snapshot: strong = abs(4h change) > 7-day 1-minute log-return std x sqrt(240) (trend study). Same minute table and `missing_trend` / `retrended` handling as the Sniper guard. Prospective from 2027-01-02 04:15 UTC (20:15 PST Jan 1). |
| Early 0:45-2:00 window | `early_frozen_20261231_cap69` | `early_frozen_20261231_cap69_marks45to120`: the frozen 69c baseline, but buy at the first of +45/+60/+75/+90/+105/+120s that qualifies; the 70c lockout is checked every 5s from +5s up to the buy mark. The skip filter is judged at that buy mark (1-hour move and 3-hour range relative to it; backfilled markets reuse a sibling's +60s 1-hour close). A skip at the buy mark ends the market. |

The four arms above were approved 2027-01-01. Skip-rise and 75c lockout are prospective from 2027-01-01 15:15 UTC (07:15 PST);
anti-spike (matched to live's 10s tolerance) from 15:45 UTC (07:45 PST); the window arm from 16:15 UTC (08:15 PST). The window arm was
first recorded as `early_frozen_20261231_cap69_window45_120`, which lost its +120s check because the early snapshot query
stopped at 120s (now < 122s); those rows are ignored. Earlier markets are backfilled/replayed
for information only and never count toward review or auto. Anti-spike replay rows written before 07:14 PST used a 6s tolerance.

The two `early_frozen_*` arms replay `live_hook.Scan`: each check uses the first snapshot at or after it within
2s, and a missing or invalid check stops the market. They are recorded for every new market. Observations
recorded before they existed are backfilled from stored snapshots and flagged `backfilled: true`. The skip
filter reuses another arm's stored 3-hour range and 1-hour move, or fetches the same public Coinbase candles
as `collect()` outside the open blackout.

Every arm result is one of three kinds:
- **prospective:** the market opened after the arm was defined (`ARMS[...]["since"]` in `shadow.py`) and the
  result was not backfilled.
- **replay:** backfilled or retroactively evaluated.
- **unknown:** not recorded, or missing snapshots, quotes, range, checks or skip-filter inputs.

Only prospective results count toward verdicts and auto-mode learning. Unknown markets are excluded from win
rates and from paired comparisons. Paired scores use only markets where both arms are known (and, for the
prospective score, prospective). Each summary logs one `SHADOW` line per arm with both the prospective and the
replay-inclusive figures. Verdicts stay `collecting` until 100 prospective entries on 14 PST dates; an arm is
then `eligible for human review` only when both halves are positive and the day-bootstrap 95% lower bounds of
its net and of its paired difference are above zero. A verdict never changes live settings.

Auto mode learns one rule table per PST day from prospective trades in markets that closed before that day.
Each settled market is recorded with the table for its own PST day, including the market that closes at
midnight; a missing table is learned then with the same cutoff and flagged `table_before_open: false`. Arms
start disabled. An arm is enabled only with 30 prospective entries on 7 dates and a positive shrunk mean and
lower 95% bound. Cells (4-hour PST block x prior-hour volatility bucket) may only switch an arm off. Order
slots are `early`, `late_main` (Late 80 or sniper, one slot as live) and `late70`, but each strategy has its
own size. When nothing qualifies, the log says `AUTO SHADOW <slot>: ZERO selections ...` and names the closest
arm. Auto mode writes only `research.auto_rule_tables` and `research.auto_shadow_decisions`.

| Variable | Default | Meaning |
|---|---|---|
| `AUTO_MODE` | `shadow` | `shadow` records decisions; `off` disables them. There is no live value. |
| `AUTO_CONTRACTS` | `early=1,late80=1,late70=1,sniper=1` | Contracts per strategy, the only user control in auto mode. |

`python -m research.shadow [--json]` prints the comparisons and the walk-forward auto replay read-only.

## Add a third service for partial research

The **partial researcher** is separate from both the live trading worker and the
backfill worker. It reads settled markets and existing open snapshots from
`public.markets`/`public.snapshots` in a read-only transaction, and copies
committed rows from the `research` schema into a repeatable-read local snapshot.
It writes only research results/artifacts, makes **no market API requests**,
and cannot place trades. It can begin using existing captures while the backfill
worker continues; it does not wait for the full archive.
The read-only `SELECT` queries take normal PostgreSQL access-share table locks,
but no row locks or explicit table locks; they do not modify production tables.

1. In the same Railway project, add an **empty service**, name it **BTC Partial
   Research**, and set its custom start command to `python -m research.partial`.
   Set the command **before** connecting its GitHub source so it cannot launch
   the repository's live-bot Procfile command. If Railway won't let you set the
   command before the first deployment, do not connect/deploy this service until
   Railway permits staging its configuration safely.
2. Set `DATABASE_URL` using the reference picker to the existing shared
   Postgres service, as for the backfill service. Do **not** copy trading keys
   or credentials to this new service.
3. Configure the variables below and keep one replica. Connect
   `Hinerboys/btc-15-bot` with branch **hinerboys-ideal-succotash** and deploy.
   Never select `main` for this research service. Open the new service's deployment logs.
4. The logs show `CAPTURED PAPER TEST COMPLETE` with a run ID when the newest
   30% of existing settled markets has at least 10 markets and valid snapshots.
   If there are insufficient captured rows, they show a `waiting` warning
   instead of presenting a false result. The researcher checks again every 6 hours.
5. To see the latest saved report, use the existing export steps below. Run
   `python -m research.export --run-id RUN_ID --print-report` in the
   **BTC Partial Research** shell to select the captured run ID from its logs.
   The Postgres `research.runs` and `research.strategy_results` tables also
   contain the results.

| Variable | Default | Meaning |
|---|---:|---|
| `DATABASE_URL` | required | Reference to existing shared Postgres |
| `PARTIAL_INTERVAL_SECONDS` | `21600` | Recheck every 6 hours; minimum 300 |
| `PARTIAL_TRAIN_DAYS` | `3` | Earlier training days before backfill walk-forward |
| `PARTIAL_TEST_DAYS` | `1` | Later unseen test days per fold |
| `PARTIAL_MIN_TRADES` | `10` | Minimum trades in both internal training and validation |
| `PARTIAL_MIN_HOLDOUT` | `10` | Minimum captured holdout / complete backfill OOS markets |
| `PARTIAL_TRIALS` | `64` | Random weight sets per fold |
| `PARTIAL_ONCE` | `0` | Set to `1` to run a single check and exit |

These permissive partial defaults enable an early **exploratory paper test**;
they are not evidence of profitable trading or 75% accuracy. The captured
test compares fixed spot/strike thresholds on the newest 30% of settled
markets, with missing/stale snapshots counted as STAY. The snapshot can be
up to 180 seconds after open, and quote prices do not guarantee fills. The
3-day walk-forward test separately requires full prior 24-hour Coinbase candle
windows plus at least 10 usable unseen markets. With less data it waits;
repeatedly examining the same growing holdout creates selection bias.

After the captured test, watch `FEATURES START`, `FEATURES WINDOWS READY`,
and `FEATURES COMPLETE`. The longer search logs `WALK-FORWARD START` and a
`WALK-FORWARD PROGRESS` line at 25/50/75/100% of folds. Per-fold, per-regime,
per-1,000-market and weight-search detail is logged at DEBUG only, so a full
six-offset run stays well under Railway's 5,000-line log export. Empty test folds
skip weight searching but still count missing markets in coverage. There is no
reliable total-runtime countdown; elapsed times show which phase is working.
After the full check finishes, the sleep log includes the next check's UTC time.
The interval is **six hours after completion**, not a fixed wall-clock schedule.
If the service reboots before those logs, inspect Railway memory/exit details;
these progress messages alone cannot diagnose a platform restart.

**Important:** The backfill service must also run the updated research branch
for results to appear incrementally. Earlier versions publish normalized history
only after a full backfill. Redeploy **only the separate backfill research
service** on the updated branch after its current request/checkpoint if needed;
it resumes from local state or its durable HTTP cache. Do not modify or redeploy
the live trading service. Database snapshot reads and periodic analysis use some
shared Postgres/CPU resources; monitor live performance and stop the partial
service if contention occurs. As the backfill grows, new results may replace
previously reported preliminary findings.

To stop only this analyzer, stop the **BTC Partial Research** deployment.
The backfill continues independently and stored results remain in Postgres.

## Keep the live worker safe

Create a **separate service**. Do not edit the existing live service, its branch,
start command, variables, replicas, or restart policy. No main pushes, no PR.
This branch is `hinerboys-ideal-succotash`. All committed changes are under
`research/`; the live bot does not import them.

The research worker only makes unauthenticated public GET requests and uses
fully qualified `research.*` PostgreSQL tables. It creates no public-table
migrations and does not select from production tables. It still shares CPU,
database capacity and possibly API rate limits with the live worker: run **one**
research replica, watch live 429s, and stop research if they increase. The blackout
reduces competition; it cannot guarantee that shared-platform rate limits disappear.

## Click-by-click setup

1. Open the existing Railway project containing the bot and Postgres.
2. Choose **New** -> **GitHub Repo**, and select `Hinerboys/btc-15-bot`.
   If Railway starts an automatic deployment, cancel that new service's deployment
   immediately while configuring it. Do not change or cancel the existing worker.
3. Rename the new service **BTC Research**. Under **Settings** -> **Source**,
   choose branch **hinerboys-ideal-succotash**, not `main`.
   Keep the root directory at the repository root, not `/research`.
4. Under **Settings** -> **Deploy**, set **Custom Start Command** to:
   `python -m research.run`. This overrides the root Procfile for this service only.
   Keep **one replica**. No public domain or healthcheck is needed.
5. Under **Variables**, add `DATABASE_URL` as a **reference** to the existing
   Postgres service's `DATABASE_URL` using Railway's variable-reference picker.
   The reference commonly looks like `${{Postgres.DATABASE_URL}}`, but choose
   the actual service name in your project. Do not copy the password into code,
   logs, a screenshot, or a chat.
6. Add the variables below. Do **not** copy the live worker's trading variables
   or Kalshi credentials into this service.
7. Set **Restart Policy** to **On Failure**, with a small finite retry count
   (for example three). Do not use Always for a one-shot job: normal completion
   exits 0. An API/database failure exits nonzero; completed public responses
   remain cached in Postgres and are replayed on restart.
8. Check the source branch and start command again, then **Deploy** this new service.
   Open **Deployments** -> the active deployment -> **Logs**.
9. Wait for six **RESEARCH COMPLETE** messages, one per decision offset:
   `offset=0s`, `45s`, `70s`, `120s`, `180s` and `300s`. Each includes history span, market count,
   result headline and a run ID, followed by each strategy's coverage, accuracy
   and fee-adjusted EV. The one-shot process then exits successfully; this is expected.

Railway labels can vary slightly. Before the new service is configured, its default
start command could be the live bot's Procfile command. Do not supply trading
credentials, and cancel any automatic initial deployment until the override is set.

| Variable | Value | Meaning |
|---|---|---|
| `DATABASE_URL` | Existing Postgres reference | Durable research-only schema |
| `RESEARCH_MIN_REQUEST_SECONDS` | `2` | At most one public HTTP start per two seconds |
| `RESEARCH_PAUSE_BEFORE_SECONDS` | `30` | Stop from :14:30 / :29:30 / :44:30 / :59:30 |
| `RESEARCH_PAUSE_AFTER_SECONDS` | `210` | Resume at :03:30 / :18:30 / :33:30 / :48:30 |
| `RESEARCH_REFRESH_DAILY` | `0` | One-shot initially; `1` sleeps 24h and refreshes |
| `RESEARCH_TRIALS` | `512` | Random weight sets, plus three simple priors |
| `RESEARCH_TRAIN_DAYS` | `30` | First 30 days precede all OOS test folds |
| `RESEARCH_TEST_DAYS` | `7` | Subsequent weekly OOS folds |
| `RESEARCH_MIN_TRADES` | `40` | Minimum trades in both internal train and validation |
| `RESEARCH_CONTRACTS` | `1` | Order size for exact taker-fee rounding |
| `RESEARCH_CHARTS` | `1` | Dependency-free SVG charts; `0` disables them |
| `RESEARCH_SKIP_QUOTES` | `0` | `1` skips slow per-market quote enrichment |

The pause applies to **both Kalshi and Coinbase**, before every real HTTP attempt
including retries. It uses UTC epoch modulo 900, so it is unaffected by timezones
or daylight saving. Cache reads and offline analysis need no pause. Increase
the request delay to `5` or `10` if live rate limits worsen; never decrease it
below `0.5`. Blackout values must be nonnegative and total less than 900 seconds.
Retry-After (seconds or HTTP date) is honored together with bounded exponential
backoff. Permanent errors fail visibly, apart from explicitly logged unavailable
historical/quote endpoints (404/410).

## Read and retrieve the results

The service writes these separate tables:

| Table | Contents |
|---|---|
| `research.http_cache` | Public response URL, fetch timestamp, JSON |
| `research.market_history` | Settled market metadata including targets |
| `research.candle_history` | Coinbase minute candles |
| `research.opening_quotes` | Historical opening quote candles |
| `research.features` | Causal feature rows keyed by run ID and ticker |
| `research.runs` | Full configuration, input digest, folds, results and warnings |
| `research.strategy_results` | Coverage, accuracy, intervals and fee-adjusted EV |
| `research.regime_results` | Same measures split by regime |
| `research.artifacts` | REPORT.md, SVG bytes and full evaluation JSON |

These are idempotent upserts: identical features and configuration yield the
same run ID. A daily refresh yields new IDs when the data changes. Each HTTP
response is persisted immediately; normalized market pages, Coinbase chunks,
and quote batches are published incrementally; results/artifacts are committed
together per completed analysis. A partial analyzer reads a repeatable snapshot,
so concurrently committed chunks appear in its next run rather than mid-test.

Open **Postgres** -> **Data**, select schema **research**, then `runs` or
`strategy_results` to inspect values. To read the most recent Markdown without
downloading anything, use Railway's SQL query view if available:

```sql
SELECT a.run_id, convert_from(a.content, 'UTF8') AS report
FROM research.artifacts a
JOIN research.runs r USING (run_id)
WHERE a.name = 'REPORT.md'
ORDER BY r.updated_at DESC, a.run_id
LIMIT 1;
```

If a SQL query view is not available, the logs remain the plain-English summary.
Use Railway's service shell/SSH for **BTC Research**, if available, to run:

```sh
python -m research.export --print-report
python -m research.export --run-id RUN_ID --out research/data/export
```

The first exports the latest completed run and prints its full report. Both
opening and +70-second run IDs are in logs; choose explicitly to retrieve the
opening report. Exported charts are SVG files. The DB artifacts survive service
restarts; the export directory on the service is ephemeral. No web server,
public unauthenticated dashboard, or laptop running continuously is required.

## One-off studies from the service console

Both commands are read-only: they copy the saved history from Postgres into a temporary
file, make no Kalshi/Coinbase requests and place no orders. Run them in the **Console** of
**BTC Research Strategy Tests** (it already has `DATABASE_URL`). Each takes about a minute
and prints a Markdown report of roughly 150 lines.

- `python -m research.quote_ev` - quoted-entry EV after taker fees for the $15 baseline and
  the $35/$50/$65 gaps, with 60c/70c/no entry caps, at +45/70/180/300s, plus quote coverage.
- `python -m research.reversal` - compares follow, fade and stay-out after streaks and large
  BTC/strike moves (several explicit definitions) against the plain spot-vs-strike baseline,
  with confidence intervals and a multiple-testing check. Add `--offset 70 --offset 180` for
  other decision times, `--gap 50` for another baseline gap. It also summarizes the live
  bot's actual settled trades (read-only) when that table exists.

**Quote price fix:** Kalshi now sends quote closes as decimal-dollar strings ("0.4000"); older
collectors divided them by 100 again, so stored prices looked like 0.4c. Prices are now
re-derived from each stored raw candle when history is snapshotted, when features are
built and when the collector starts, so no data is downloaded again.

## Restart, refresh, stop

For a manually requested fresh run, use the start command
`python -m research.run --refresh` on **BTC Research only**, then redeploy.
For continuous research, set `RESEARCH_REFRESH_DAILY=1` and redeploy this service.
After successful analysis it sleeps 24 hours before fetching new settlements.
It never places orders. Do not run multiple simultaneous refresh jobs.

To stop, select **BTC Research** -> current deployment -> **Stop/Remove deployment**
(wording may vary). Disable any research cron/auto-deploy you configured.
Stopping or removing this service does not remove Postgres research artifacts.
Never stop/delete the live worker or the shared Postgres service.

## Dependencies, runtime and disk

No dependencies are added. Railpack should read the root `requirements.txt`;
its existing `psycopg2-binary` supplies the PostgreSQL driver. All other research
code, SVG charts and tests use Python's standard library. No matplotlib,
numpy, pandas, package installation command or research requirements file is needed.

Measured offline smoke test on this host: **14 synthetic days / 1,344 markets,
both offsets, 16 trials: 4.9 seconds and 2.2 MiB local files**. This measures code
execution, not real API throughput or research quality.

For 90 days (8,640 markets), expect about 435 Coinbase chunks and up to 8,640
quote calls, plus market pagination. With 2 seconds between requests and the
4-minute blackout each 15 minutes, theoretical request-only time is about
**7 hours with quotes**, or **20 minutes without quotes**, before HTTP latency,
429s, retries and DB writes. Budget **6-12+ hours for full enrichment** and
additional minutes to tens of minutes for 512-trial analysis on a small Railway
worker. These are estimates, not measurements against real endpoints.
If Kalshi serves more history, runtime scales with months and quotes.

**Five-minute quote window.** The collector requests Kalshi quote candles for the
first 300 seconds after open. Markets collected by older versions only stored 180
seconds, so each is re-requested once with the wider window: about 35,500 public
requests for a year of markets, roughly **27-30 hours** at the 2-second pacing plus
blackouts. Logs show `QUOTES START`, `QUOTES PROGRESS` every 500 markets and
`QUOTES COMPLETE`. Restarts resume from the Postgres HTTP cache; keep
`RESEARCH_SKIP_QUOTES=0` and `RESEARCH_REFRESH_DAILY=0` so the analysis runs once
after collection. Redeploy later for a fresh analysis. Until a market is
re-collected, its +300s decision counts as having no quote.

Allow roughly **0.2-1 GB local scratch and similar DB headroom** initially;
actual raw JSON sizes and retained daily feature/result versions determine size.
There is no automatic retention/deletion policy. A Railway volume is optional
for local scratch: durable raw responses are in Postgres, so lost SQLite state
is reconstructed by replaying cached responses. Replaying still consumes DB/CPU
but does not redownload completed Coinbase chunks or quote responses.

If there are <=30 days, no complete 24-hour candle windows, or insufficient
timestamped settled training labels, the system must not claim a predictive edge.
Insufficient total span fails visibly; insufficient weighted/regime support
produces STAY for those models. Review data omissions before reducing safeguards.
