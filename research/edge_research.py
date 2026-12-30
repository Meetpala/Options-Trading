"""Edge research on the cached 5-minute panel (run research/panel.py first).

Method (fixed before looking at results):
  * Families and their small parameter grids are declared below, up front. Every config is reported.
  * Signals use only bars that have CLOSED; entries and exits are at the OPEN of the next bar.
  * Costs are charged on every trade (round-trip, % of notional): brokerage + STT + exchange + stamp + GST + slippage.
  * In-sample (IS) = first 165 sessions. Out-of-sample (OOS) = last 82 sessions, looked at only for configs
    that pass IS.  Pass rule (IS): net mean > 0 and t-stat of daily net P&L >= 2.0 and >= 60 trades.
  * A config counts as "confirmed" only if OOS net mean > 0 with t >= 1.5 as well.

Usage: python research/edge_research.py [--cost 0.0013] [--oos]
"""
from __future__ import annotations

import argparse
import os
import pickle
from datetime import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
P = pickle.load(open(os.path.join(HERE, "_panel.pkl"), "rb"))
BAD = {"JIOFIN"}  # corrupted price history in scratch_data
keep = [k for k, s in enumerate(P["syms"]) if s not in BAD]
SYMS = [P["syms"][k] for k in keep]
O, H, L, C, V = (P[x][:, :, keep] for x in "OHLCV")
NO, NC = P["NO"], P["NC"]
D, T, S = C.shape
BARS = P["bars"]
IS_DAYS = 165


def bi(hh: int, mm: int) -> int:
    return BARS.index(time(hh, mm))


EXIT = bi(15, 10)  # flat before broker auto square-off
# previous day's last traded close, and today's first open
day_close = np.array([[pd.Series(C[d, :, k]).dropna().iloc[-1] if np.isfinite(C[d, :, k]).any() else np.nan for k in range(S)] for d in range(D)])
prev_close = np.vstack([np.full((1, S), np.nan), day_close[:-1]])
n_close = np.array([pd.Series(NC[d]).dropna().iloc[-1] for d in range(D)])
n_prev = np.concatenate([[np.nan], n_close[:-1]])
gap = O[:, 0, :] / prev_close - 1
OKDAY = np.isfinite(gap) & (np.abs(gap) < 0.08)  # drop corporate-action days and day 0
# 20-day trailing daily volatility (close-to-close), known before today's open
dret = day_close / prev_close - 1
dvol = pd.DataFrame(dret).rolling(20, min_periods=10).std().shift(1).values


def hold(t_in: int, t_out: int) -> np.ndarray:
    """Return matrix (D x S) for buying at the open of bar t_in and selling at the open of bar t_out."""
    return O[:, t_out, :] / O[:, t_in, :] - 1


def since_prev_close(t_in: int) -> np.ndarray:
    """Return from previous close to the last bar closed before t_in."""
    return C[:, t_in - 1, :] / prev_close - 1


def since_open(t_in: int) -> np.ndarray:
    return C[:, t_in - 1, :] / O[:, 0, :] - 1


def nifty_since_prev_close(t_in: int) -> np.ndarray:
    return NC[:, t_in - 1] / n_prev - 1


def top_bottom(score: np.ndarray, k: int) -> np.ndarray:
    """+1 for the k highest scores of each day, -1 for the k lowest."""
    W = np.zeros_like(score)
    for d in range(D):
        row = np.where(OKDAY[d], score[d], np.nan)
        ok = np.where(np.isfinite(row))[0]
        if len(ok) < 4 * k:
            continue
        order = ok[np.argsort(row[ok])]
        W[d, order[-k:]] = 1.0
        W[d, order[:k]] = -1.0
    return W


RESULTS: list[dict] = []
TRADES: dict[str, pd.DataFrame] = {}


def record(name: str, day_idx: np.ndarray, gross: np.ndarray, cost: float, sym_idx: np.ndarray | None = None) -> None:
    """Record one config from a flat list of trades (day index, gross return)."""
    m = np.isfinite(gross)
    day_idx, gross = day_idx[m], gross[m]
    net = gross - cost
    df = pd.DataFrame({"d": day_idx, "gross": gross, "net": net})
    if sym_idx is not None:
        df["sym"] = np.asarray(sym_idx)[m]
    TRADES[name] = df
    row = {"config": name}
    for tag, sel in (("IS", df.d < IS_DAYS), ("OOS", df.d >= IS_DAYS)):
        x = df[sel]
        daily = x.groupby("d").net.mean()
        n = len(x)
        row[f"{tag}_n"] = n
        row[f"{tag}_gross_bp"] = x.gross.mean() * 1e4 if n else np.nan
        row[f"{tag}_net_bp"] = x.net.mean() * 1e4 if n else np.nan
        row[f"{tag}_win"] = (x.net > 0).mean() * 100 if n else np.nan
        row[f"{tag}_t"] = daily.mean() / daily.std(ddof=1) * np.sqrt(len(daily)) if len(daily) > 5 and daily.std(ddof=1) > 0 else np.nan
        row[f"{tag}_days"] = len(daily)
    RESULTS.append(row)


def record_w(name: str, W: np.ndarray, R: np.ndarray, cost: float) -> None:
    W = np.where(OKDAY, W, 0.0)
    d, k = np.nonzero(W)
    record(name, d, W[d, k] * R[d, k], cost, sym_idx=k)


def run(cost: float) -> None:
    # ── A. Per-stock intraday momentum: morning move (vs prev close) continues to the close ──────────
    for hh, mm in ((9, 45), (10, 15), (11, 15)):
        t = bi(hh, mm)
        mv = since_prev_close(t)
        for thr in (0.0, 1.0, 2.0):  # threshold in units of the stock's own daily volatility
            W = np.sign(mv) * (np.abs(mv) >= thr * np.nan_to_num(dvol, nan=np.inf))
            record_w(f"A mom {hh:02d}{mm:02d} thr{thr:g}sd", W, hold(t, EXIT), cost)

    # ── B. Cross-sectional: long 5 strongest / short 5 weakest vs NIFTY (reversal = same with sign flipped) ──
    for hh, mm in ((9, 45), (10, 15), (11, 15), (13, 0)):
        t = bi(hh, mm)
        rel = since_prev_close(t) - nifty_since_prev_close(t)[:, None]
        W = top_bottom(rel, 5)
        R = hold(t, EXIT)
        record_w(f"B xs-mom {hh:02d}{mm:02d} long5", np.where(W > 0, 1.0, 0.0), R, cost)
        record_w(f"B xs-mom {hh:02d}{mm:02d} short5", np.where(W < 0, -1.0, 0.0), R, cost)

    # ── C. Overnight gap: continuation of gaps (negative result = fade works) ─────────────────────────
    t = bi(9, 20)
    for g in (0.005, 0.01, 0.02):
        W = np.sign(gap) * (np.abs(gap) >= g)
        for hh, mm in ((10, 15), (15, 10)):
            record_w(f"C gap>={g*100:g}% go 0920->{hh:02d}{mm:02d}", W, hold(t, bi(hh, mm)), cost)

    # ── E. Late-day momentum: the day's move so far continues into the close ──────────────────────────
    for hh, mm in ((14, 0), (14, 30)):
        t = bi(hh, mm)
        mv = since_prev_close(t)
        for thr in (0.0, 1.0):
            W = np.sign(mv) * (np.abs(mv) >= thr * np.nan_to_num(dvol, nan=np.inf))
            record_w(f"E late-mom {hh:02d}{mm:02d} thr{thr:g}sd ->1510", W, hold(t, EXIT), cost)

    # ── F. Regime + relative strength (the core idea of APEX-3, without the tight stop) ──────────────
    for hh, mm in ((10, 15), (11, 15)):
        t = bi(hh, mm)
        nmv = nifty_since_prev_close(t)
        rel = since_prev_close(t) - nmv[:, None]
        TB = top_bottom(rel, 5)
        for nthr in (0.003, 0.006):
            W = np.zeros((D, S))
            up, dn = nmv >= nthr, nmv <= -nthr
            W[up] = np.where(TB[up] > 0, 1.0, 0.0)
            W[dn] = np.where(TB[dn] < 0, -1.0, 0.0)
            record_w(f"F regime>={nthr*100:g}% RS5 {hh:02d}{mm:02d}", W, hold(t, EXIT), cost)

    # ── H. Opening-range breakout, no stop, time exit (is the tight stop what kills ORB?) ────────────
    for or_bars, label in ((3, "15m"), (6, "30m"), (12, "60m")):
        orh = np.nanmax(H[:, :or_bars, :], axis=1)
        orl = np.nanmin(L[:, :or_bars, :], axis=1)
        dd, rr, kk = [], [], []
        last_entry = bi(12, 30)
        for t in range(or_bars + 1, last_entry + 1):  # signal bar t-1 closed, enter at open of bar t
            pass
        entered = np.zeros((D, S), dtype=bool)
        for t in range(or_bars + 1, last_entry + 1):
            c = C[:, t - 1, :]
            side = np.where(c > orh, 1.0, np.where(c < orl, -1.0, 0.0))
            side = np.where(entered | ~OKDAY, 0.0, side)
            d, k = np.nonzero(side)
            entered[d, k] = True
            dd.append(d); kk.append(k)
            rr.append(side[d, k] * (O[d, EXIT, k] / O[d, t, k] - 1))
        record(f"H ORB {label} first-break, no stop ->1510", np.concatenate(dd), np.concatenate(rr), cost, np.concatenate(kk))

    # ── J. Previous-day cross-sectional effect, traded open -> close ─────────────────────────────────
    prev_ret = np.vstack([np.full((1, S), np.nan), dret[:-1]])
    W = top_bottom(prev_ret, 5)
    R = hold(bi(9, 20), EXIT)
    record_w("J prev-day winners long5 0920->1510", np.where(W > 0, 1.0, 0.0), R, cost)
    record_w("J prev-day losers long5 0920->1510", np.where(W < 0, 1.0, 0.0), R, cost)

    # ── D. VWAP stretch fade and G. volume-shock continuation (path dependent, first trigger per stock-day) ──
    tp = (H + L + C) / 3.0
    cum_v = np.nancumsum(np.nan_to_num(V), axis=1)
    vwap = np.nancumsum(np.nan_to_num(tp * V), axis=1) / np.where(cum_v > 0, cum_v, np.nan)
    vflat = V.reshape(D * T, S)
    vavg = pd.DataFrame(vflat).rolling(20, min_periods=20).mean().shift(1).values.reshape(D, T, S)
    bar_ret = C / O - 1
    for k_sd in (1.0, 1.5):
        dd, rr, kk = [], [], []
        entered = np.zeros((D, S), dtype=bool)
        for t in range(bi(10, 0), bi(14, 0)):
            dev = C[:, t - 1, :] / vwap[:, t - 1, :] - 1
            side = -np.sign(dev) * (np.abs(dev) >= k_sd * np.nan_to_num(dvol, nan=np.inf))
            side = np.where(entered | ~OKDAY, 0.0, side)
            d, k = np.nonzero(side)
            entered[d, k] = True
            t_out = min(t + 12, EXIT)  # hold one hour
            dd.append(d); kk.append(k)
            rr.append(side[d, k] * (O[d, t_out, k] / O[d, t, k] - 1))
        record(f"D VWAP fade dev>={k_sd:g}sd hold 60m", np.concatenate(dd), np.concatenate(rr), cost, np.concatenate(kk))
    for vx in (4.0, 8.0):
        for hold_bars, hl in ((6, "30m"), (None, "to 1510")):
            dd, rr, kk = [], [], []
            entered = np.zeros((D, S), dtype=bool)
            for t in range(bi(9, 35), bi(13, 30)):
                br = bar_ret[:, t - 1, :]
                shock = (V[:, t - 1, :] >= vx * vavg[:, t - 1, :]) & (np.abs(br) >= 0.004)
                side = np.where(shock & ~entered & OKDAY, np.sign(br), 0.0)
                d, k = np.nonzero(side)
                entered[d, k] = True
                t_out = EXIT if hold_bars is None else min(t + hold_bars, EXIT)
                dd.append(d); kk.append(k)
                rr.append(side[d, k] * (O[d, t_out, k] / O[d, t, k] - 1))
            record(f"G vol-shock {vx:g}x follow {hl}", np.concatenate(dd), np.concatenate(rr), cost, np.concatenate(kk))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=0.0013, help="round-trip cost as a fraction of notional")
    ap.add_argument("--oos", action="store_true", help="also print out-of-sample columns")
    a = ap.parse_args()
    run(a.cost)
    df = pd.DataFrame(RESULTS)
    df["IS_pass"] = (df.IS_net_bp > 0) & (df.IS_t >= 2.0) & (df.IS_n >= 60)
    cols = ["config", "IS_n", "IS_gross_bp", "IS_net_bp", "IS_win", "IS_t", "IS_pass"]
    if a.oos:
        cols += ["OOS_n", "OOS_gross_bp", "OOS_net_bp", "OOS_win", "OOS_t"]
    pd.set_option("display.width", 250, "display.max_rows", 200, "display.float_format", lambda v: f"{v:8.1f}")
    print(f"symbols={S} days={D} (IS {IS_DAYS} / OOS {D - IS_DAYS})  round-trip cost={a.cost*1e4:.0f} bp   configs={len(df)}")
    print(df[cols].to_string(index=False))
    pickle.dump({"results": df, "trades": TRADES, "syms": SYMS, "days": P["days"]}, open(os.path.join(HERE, "_results.pkl"), "wb"))
