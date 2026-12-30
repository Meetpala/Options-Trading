"""Build a clean (date x bar x symbol) panel from the cached 5-minute CSVs in scratch_data/.

Usage:  python research/panel.py            -> writes research/_panel.pkl and prints a data-quality report
"""
from __future__ import annotations

import glob
import os
import pickle
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "scratch_data")
OUT = os.path.join(ROOT, "research", "_panel.pkl")
BARS = pd.date_range("09:15", "15:25", freq="5min").time  # 75 bars


def load_one(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["Datetime"] = pd.to_datetime(df["Datetime"], utc=True).dt.tz_convert("Asia/Kolkata")
    df = df.drop_duplicates("Datetime").set_index("Datetime").sort_index()
    df = df[(df.index.time >= BARS[0]) & (df.index.time <= BARS[-1])]
    return df


def build() -> dict:
    frames = {}
    for p in sorted(glob.glob(os.path.join(DATA, "*.csv"))):
        frames[os.path.basename(p)[:-4]] = load_one(p)
    nifty = frames.pop("NSEI")
    days = sorted(set(nifty.index.date))
    full = {s: f for s, f in frames.items() if len(set(f.index.date)) >= 0.97 * len(days)}
    syms = sorted(full)
    idx = pd.MultiIndex.from_product([days, BARS], names=["d", "t"])

    def cube(col: str, src: dict) -> np.ndarray:
        arr = np.full((len(days), len(BARS), len(src)), np.nan)
        for k, s in enumerate(sorted(src)):
            f = src[s]
            ser = pd.Series(f[col].values, index=pd.MultiIndex.from_arrays([f.index.date, f.index.time]))
            ser = ser[~ser.index.duplicated()]
            arr[:, :, k] = ser.reindex(idx).values.reshape(len(days), len(BARS))
        return arr

    panel = {
        "days": days, "bars": list(BARS), "syms": syms,
        "O": cube("Open", full), "H": cube("High", full), "L": cube("Low", full),
        "C": cube("Close", full), "V": cube("Volume", full),
        "NO": cube("Open", {"N": nifty})[:, :, 0], "NC": cube("Close", {"N": nifty})[:, :, 0],
        "dropped": sorted(set(frames) - set(full)),
    }
    return panel


def quality(p: dict) -> None:
    C, O = p["C"], p["O"]
    D, T, S = C.shape
    print(f"days={D} ({p['days'][0]} .. {p['days'][-1]})  bars/day={T}  symbols={S}")
    print("dropped (short history):", p["dropped"])
    print(f"missing bars: {np.isnan(C).mean()*100:.2f}%")
    # last valid close of each day vs next day's first open -> corporate-action / bad-tick check
    cl = np.array([[pd.Series(C[d, :, k]).dropna().iloc[-1] if np.isfinite(C[d, :, k]).any() else np.nan for k in range(S)] for d in range(D)])
    op = np.array([[pd.Series(O[d, :, k]).dropna().iloc[0] if np.isfinite(O[d, :, k]).any() else np.nan for k in range(S)] for d in range(D)])
    gap = op[1:] / cl[:-1] - 1
    bad = np.argwhere(np.abs(gap) > 0.12)
    print(f"overnight moves > 12% (likely splits/bonuses, must be excluded): {len(bad)}")
    for d, k in bad[:20]:
        print(f"   {p['days'][d+1]} {p['syms'][k]:11s} {gap[d, k]*100:+.1f}%")
    bar_ret = C[:, 1:, :] / C[:, :-1, :] - 1
    print(f"5m bar moves > 5%: {(np.abs(bar_ret) > 0.05).sum()}")
    zero_v = (p["V"] == 0).mean(axis=(0, 2))
    print("share of zero-volume bars by time (first 3, last 3):", np.round(zero_v[:3], 3), np.round(zero_v[-3:], 3))
    dret = cl[1:] / cl[:-1] - 1
    print(f"median daily abs return {np.nanmedian(np.abs(dret))*100:.2f}%  | median day range {(np.nanmedian(np.nanmax(p['H'],axis=1)/np.nanmin(p['L'],axis=1)-1))*100:.2f}%")
    p["day_close"], p["day_open"], p["bad_gap"] = cl, op, bad


if __name__ == "__main__":
    panel = build()
    quality(panel)
    with open(OUT, "wb") as fh:
        pickle.dump(panel, fh)
    print("saved", OUT)
