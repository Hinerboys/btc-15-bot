# Offline BTC 15-minute research

This directory is isolated from the real-money bot. No production imports, trading
requests, credentials, root dependency changes, or deployment configuration.
Python 3.12 standard library for offline work; Railway uses the already-existing
root `psycopg2-binary` dependency for durable Postgres storage. Run from the repo root.

```sh
python -m research.backfill
python -m research.run --offline
python -m unittest discover -s research -p 'test_*.py'
```

On Railway the single start command is `python -m research.run` (or the
`research.run_all` alias): public backfill -> features -> nested walk-forward ->
report/charts -> Postgres artifacts -> exit 0. It evaluates decision offsets 0, 45, 70,
120, 180 and 300 seconds after open separately (`research.partial` does the same). See [RAILWAY.md](RAILWAY.md) for setup and export.
For an offline smoke test, never reusing a real database:

```sh
python -m research.run --demo --data research/data/demo \
  --train-days 7 --trials 16 --min-trades 10
```

Demo reports and charts are prominently marked synthetic. The demo refuses
to overwrite real history or write to Postgres. Real historical findings require
public endpoint access and cannot be inferred from these fixtures.

An independent Railway service can use `python -m research.partial` to test
already-captured live snapshots immediately and analyze consistent snapshots of
incrementally backfilled history while collection continues. It makes no market
requests and places no orders. See the partial-research section of
[RAILWAY.md](RAILWAY.md) for deployment, minimum data and caveats.

For a prospective overnight comparison, a separate service can run
`python -m research.paper`. The current version records frozen $15, $25, $35,
$50, $62.50 and $65 gap rules. Mastermind is no longer evaluated in either the
paper or historical research. It uses existing live snapshots, without orders
or extra API requests. Each version starts
counting only markets opened after that experiment begins and retains earlier
results in the research schema. See the paper-worker section of
[RAILWAY.md](RAILWAY.md) for setup, reporting, and important fill and signal
limitations.

In historical reports, `spot_threshold_1`, `_1.4`, `_2`, `_2.5` and `_2.6` mean
strict spot gaps greater than $25, $35, $50, $62.50 and $65, respectively: `spot_strike` is
`(Coinbase spot - current market strike) / 25`. Positive values select YES,
negative values NO, and equality at a threshold is STAY. The paper
`gap_15` rule is the separate $15 baseline; `gap_25`, `gap_35`, `gap_50`,
`gap_62_50` and `gap_65` map to `spot_threshold_1`, `_1.4`, `_2`, `_2.5` and
`_2.6` respectively.

With the default 2-second publication latency, the offset-0 feature uses the
last completed Coinbase candle ending 60 seconds before market open; offset 70
uses the candle ending 60 seconds after open; +45s still uses the candle ending at
open, +120s the one ending at +60s, +180s the one ending at +120s and +300s the one
ending at +240s. All offsets use the same market's strike
and the same positive-YES / negative-NO sign. Thus the offset comparison changes
the information available, rather than shifting the market or flipping sides.
Each offset takes only a Kalshi quote candle that ended before the decision and at
most 90 seconds earlier. The collector requests quote candles for the first 300
seconds after open. Markets saved by older versions only covered 180 seconds, so the
collector re-requests each market once with the wider window (~35,500 public requests,
roughly 27-30 hours at the 2-second pacing plus market-open blackouts; resumable via
the Postgres HTTP cache). Until a market is re-collected, +300s counts it as having
no quote rather than borrowing a stale or later price.

Quote EV is conditional on quote-covered trades. Reports expose quoted win
rate, mean price, gross EV, fee, and min/max price to make that calculation
auditable; do not infer quote profitability from the EV cell alone.

`research/data/` is gitignored: SQLite history, URL-keyed raw public response
cache, feature CSV, and evaluation JSON. Rerunning resumes completed pages and
Coinbase chunks; failed network calls are not cached. Use `--refresh-markets`
to collect new settlements; `--retry-missing-quotes` retries previously absent
opening candles. Market history includes both rolling and archive APIs. HTTP
404/410 archive/quote omissions are logged explicitly; other failures stop
the collector. The collector does not claim completeness beyond what APIs serve.
Request pacing defaults to two seconds, with bounded backoff on rate limits.
Both APIs pause from 30 seconds before each quarter-hour until 210 seconds after,
protecting the live bot's entry/capture window. Environment variables in
RAILWAY.md configure the same safety gate on both backfill entry points.
If the provided read host fails, `--kalshi-base
https://api.elections.kalshi.com/trade-api/v2` uses the official public alternative.

Start with no opening quote requests using `--skip-quotes` if a large archive
would otherwise require many calls. Then rerun without it to enrich prices.
Coinbase is fetched in <=299-minute windows, including a 24-hour warmup.
No data is invented when API access fails. Gaps are checked again by the feature
builder; missing windows are excluded rather than filled from future prices.

See [REPORT.md](REPORT.md) for the evidence and its limitations. No candidate
weights should be used with real money based on training or synthetic results.
