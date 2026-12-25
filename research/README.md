# Offline BTC 15-minute research

This directory is isolated from the real-money bot. No production imports, trading
requests, credentials, root dependency changes, or deployment configuration.
Python 3.12 standard library only. Run from the repository root.

```sh
python -m research.backfill
python -m research.features --offset 0
python -m research.evaluate
python -m unittest discover -s research -p 'test_*.py'
```

`research/data/` is gitignored: SQLite history, URL-keyed raw public response
cache, feature CSV, and evaluation JSON. Rerunning resumes completed pages and
Coinbase chunks; failed network calls are not cached. Use `--refresh-markets`
to collect new settlements; `--retry-missing-quotes` retries previously absent
opening candles. Market history includes both rolling and archive APIs. HTTP
404/410 archive/quote omissions are logged explicitly; other failures stop
the collector. The collector does not claim completeness beyond what APIs serve.
Request pacing defaults to one second, with bounded backoff on rate limits.
If the provided read host fails, `--kalshi-base
https://api.elections.kalshi.com/trade-api/v2` uses the official public alternative.

Start with no opening quote requests using `--skip-quotes` if a large archive
would otherwise require many calls. Then rerun without it to enrich prices.
Coinbase is fetched in <=299-minute windows, including a 24-hour warmup.
No data is invented when API access fails. Gaps are checked again by the feature
builder; missing windows are excluded rather than filled from future prices.

See [REPORT.md](REPORT.md) for the evidence and its limitations. No candidate
weights should be used with real money based on training or synthetic results.
