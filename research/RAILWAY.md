# Run research on Railway without leaving a laptop on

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
9. Wait for two **RESEARCH COMPLETE** messages: one at the opening decision
   (`offset=0s`) and one at `+70s`. Each includes history span, market count,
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
response is persisted immediately; normalized history is mirrored when backfill
finishes; results/artifacts are committed together per completed analysis.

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
