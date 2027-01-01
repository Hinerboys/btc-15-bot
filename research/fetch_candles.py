"""Download public Coinbase BTC-USD 1-minute candles (no API key) into a parquet file.

Usage: python research/fetch_candles.py OUT.parquet START_DATE END_DATE
"""
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
STEP = timedelta(minutes=300)


def fetch(start):
    end = start + STEP - timedelta(minutes=1)
    params = {"granularity": 60, "start": start.isoformat(), "end": end.isoformat()}
    for attempt in range(8):
        try:
            r = requests.get(URL, params=params, timeout=20, headers={"User-Agent": "btc-research"})
            if r.status_code == 200:
                return r.json()
        except requests.RequestException:
            pass
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("failed window starting %s" % start)


def main(out, start, end):
    start = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(end).replace(tzinfo=timezone.utc)
    windows = []
    t = start
    while t < end:
        windows.append(t)
        t += STEP
    rows = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for i, data in enumerate(pool.map(fetch, windows)):
            rows.extend(data)
            if i % 200 == 0:
                print("%d/%d windows" % (i, len(windows)), flush=True)
    df = pd.DataFrame(rows, columns=["time", "low", "high", "open", "close", "volume"])
    df = df.drop_duplicates("time").sort_values("time")
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
    df = df[(df["time"] >= start) & (df["time"] < end)]
    df.to_parquet(out, index=False)
    print("saved %d candles %s .. %s" % (len(df), df["time"].min(), df["time"].max()))


if __name__ == "__main__":
    main(*sys.argv[1:4])
