# BTC 15 Bot

Kalshi BTC 15-minute market predictor, rebuilt around the Mastermind points scorer (`scoring.py`).
Paper only. No strategies carried over from the old bot; tuning constants are starting values to re-tune on new data.

Run tests: `pip install pytest && pytest`

## Run
- `pip install -r requirements.txt`, set `DATABASE_URL` (Railway Postgres), then `python bot.py`.
- Railway: new project, new Postgres, `Procfile` runs `bot.py` as a worker. No Kalshi keys needed (public read-only data).
- Each Kalshi `KXBTC15M` market gets one prediction ~1 minute after it opens (UP / DOWN / STAY), graded against Kalshi's official result. STAY is not graded.
