# BTC 15-minute research: evidence status

**No real historical analysis has been run here. A 75% win rate is unproven.**
Kalshi and Coinbase DNS lookups fail on this execution host. Per the owner's
decision, public history will be fetched and analyzed by a separate Railway
service, not by leaving a laptop running.

Real markets obtained: **0**. Real data span: **unavailable**. Real out-of-sample
accuracy, coverage, regime performance and fee-adjusted expected value:
**unavailable**. Do not mistake the synthetic smoke tests for evidence about BTC.

## What is ready

The isolated pipeline backfills settled KXBTC15M markets from rolling and archive
endpoints, Coinbase minute candles with a 24-hour warmup, and opening quote
candles when served. Responses are cached; missing quote/archival endpoints and
network failures are visible. Railway keeps everything in the separate
`research` Postgres schema.

Each market receives a feature row using only completed candles published before
the decision cutoff: multi-window momentum, volatility, distance from recent
highs/lows, spot-minus-strike, Pacific hour/weekday, previous *timestamped*
settlements and observable early quotes. Current result and expiration value are
targets only. Missing 24-hour windows are excluded; missing previous outcomes
are neutral with an explicit history count.

The harness compares simple baselines, spot/strike gaps at $15, $25, $35, $50,
$62.50 and $65, low-to-bullish/high-to-bearish reversal, randomized weighted sums, and separate
weights for trend/chop, volatility and high/low/middle regimes. The first 30 days
precede weekly unseen folds. Each fit selects weights/thresholds using earlier
training and a later **internal** validation slice; current/future fold outcomes
never select that fold's weights.

After real data runs, each offset's generated report supplies coverage,
accuracy with Wilson intervals, day-block-bootstrap EV intervals in the JSON,
50c hypothetical and quote-covered EV, regime charts, fitted candidate weights,
input digest and full configuration. Reports/charts live in
`research.artifacts`, with a local copy in `research/data/reports/offset_0/`
and `offset_70/`. This committed status report is not automatically replaced.

## Plain answers for the owner

**Is 75% achievable on a meaningful subset?** Unknown. We require at least
100 unseen trades before even listing an observed >=75% subset, and always show
its share of *all* unseen markets. A rare favorable streak does not make a 75% bot.
Even an unadjusted lower confidence bound above 75% is not certification after
testing many strategies; adjacent BTC markets are correlated.

**Which strategy beats its price after fees?** Unknown until the Railway run.
At 50c, one contract's exact rounded taker fee is 2c, requiring more than 52%
accuracy to have positive expected value. A 100-contract order averages 1.75c
per contract (51.75% break-even). Resting makers pay no series fee, but a fill
is not guaranteed and may happen preferentially when the prediction is wrong.
50/50 opening prices alone do not supply an edge.

**What candidate should be tested, not deployed?** A simple fixed candidate gives
spot-minus-strike/25 weight +1 and every other feature weight 0; STAY while the
absolute score is <=0.6 ($15). A separate regime hypothesis follows 60-minute
momentum when trend efficiency >=0.3, otherwise bets DOWN near the top 20% of
the hour's range and UP near the bottom 20%, otherwise STAY. Both are hypotheses,
not recommendations supported by real research. No weights are wired into the bot.

## Important limitations

Coinbase is a delayed **proxy**, not BRTI. Kalshi settles against the last
60-second BRTI average; the next strike follows the prior expiration value.
Final archive strike metadata is assumed known at open, not independently proven
to have been published then. Missing settlement timestamps are excluded from
training labels and previous-result features.

At offset zero, historical first-minute quotes are not yet known. The opening
experiment must report actual quote EV as unavailable rather than inventing 50c
quotes. The separate +70-second experiment can use the first completed minute,
but is no longer an immediate opening bid. Quote-covered EV ignores markets
without valid quotes and cannot prove an executable fill, queue position or depth.

Random searches and many regime/threshold comparisons risk overfitting.
Out-of-sample comparison is exploratory: freeze a single policy before testing
the next untouched future block. The best row of an OOS table is not a live edge.
The harness does not optimize or guarantee a 75% target.

## Run and retrieve

Follow [Railway setup](RAILWAY.md). Its one-shot start command is
`python -m research.run`; no production settings need to change.
Logs provide the real history span, market count, run IDs and plain-English
headline. `python -m research.export --print-report` retrieves the latest durable
report; select a specific run ID for the opening or +70-second experiment.

For preliminary results before backfill finishes, a separate `python -m
research.partial` service can test already-captured live market snapshots and
use committed backfill chunks without fetching market data itself. Small,
repeated holdout tests are exploratory, not proof of an edge. Full deployment
and data availability still need to be verified on Railway.

## Offline validation, not live validation

The offline suite exercises interrupted pagination, response caching,
completed-chunk reuse, future-candle/result invariance, settlement/quote
availability, fee rounding, unseen-fold selection, schema-qualified SQL,
artifact export, blackout boundaries/throttling/429 retries and repeatable
end-to-end synthetic reports. SVGs also parse as valid XML.
Real HTTP data, actual Postgres DDL execution and Railway deployment remain
unverified here. Hosted review/CodeQL/secret-scanning tools are not available
in this session; a local staged-file secret-pattern scan and diff checks
supplement the offline tests.

## Charts awaiting real data

These are explicit no-data placeholders, not charts of simulated performance.
Real runs generate the same three chart types in durable artifacts.

![Accuracy versus coverage: no real data](charts/accuracy_coverage.svg)

![Strategy EV: no real data](charts/strategy_ev.svg)

![Regime EV: no real data](charts/regime_ev.svg)
