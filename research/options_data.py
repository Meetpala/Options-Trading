"""Download NSE's official daily F&O bhavcopy files and keep the NIFTY index options + futures rows.

These are real exchange prices (daily open/high/low/close/settle, volume, OI, lot size) for every strike and
expiry, including contracts that have since expired.

Usage: python research/options_data.py [start YYYY-MM-DD] [end YYYY-MM-DD]   -> research/_nifty_opt.pkl
"""
from __future__ import annotations

import io
import os
import pickle
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "_nifty_opt.pkl")
URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d}_F_0000.csv.zip"
HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36",
       "Referer": "https://www.nseindia.com/"}
KEEP = ["TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "OpnPric", "HghPric", "LwPric", "ClsPric",
        "SttlmPric", "UndrlygPric", "OpnIntrst", "TtlTradgVol", "NewBrdLotQty"]


def fetch(d: date):
    for attempt in range(3):
        try:
            r = requests.get(URL.format(d=d.strftime("%Y%m%d")), headers=HDR, timeout=40)
            if r.status_code == 404:
                return None  # holiday
            r.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                df = pd.read_csv(z.open(z.namelist()[0]), usecols=KEEP)
            return df[(df.TckrSymb == "NIFTY") & df.FinInstrmTp.isin(["IDO", "IDF"])]
        except Exception as e:  # transient network / throttling
            err = e
            time.sleep(2 + 2 * attempt)
    print("FAILED", d, err, flush=True)
    return None


if __name__ == "__main__":
    start = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date(2024, 12, 2)
    end = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else date(2026, 12, 11)
    days = [start + timedelta(n) for n in range((end - start).days + 1)]
    days = [d for d in days if d.weekday() < 5]
    with ThreadPoolExecutor(4) as ex:
        parts = [p for p in ex.map(fetch, days) if p is not None and len(p)]
    df = pd.concat(parts, ignore_index=True)
    for c in ("TradDt", "XpryDt"):
        df[c] = pd.to_datetime(df[c])
    pickle.dump(df, open(OUT, "wb"))
    print(f"saved {len(df):,} rows, {df.TradDt.nunique()} trading days, {df.TradDt.min().date()} .. {df.TradDt.max().date()}")
