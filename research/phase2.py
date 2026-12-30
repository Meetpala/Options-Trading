"""Phase 2: follow-ups suggested by the in-sample table, still IN-SAMPLE ONLY unless --oos is passed.

  K. Gap fade (the one place gross edge exceeded costs in phase 1): dose-response by gap size, market-relative
     gap, exit time, long vs short side.
  N. NIFTY index intraday effects (tradable via index futures / ETF): morning -> afternoon momentum, gap fade.
  S. Multi-day swing effects on daily closes (delivery costs): 5-day reversal, 20-day momentum, overnight hold.
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

import edge_research as E
from edge_research import D, S, O, C, NO, NC, OKDAY, EXIT, IS_DAYS, bi, gap, hold, dret, day_close, prev_close, n_prev, top_bottom

rows = []


def stat(name, d_idx, gross, cost, oos):
    m = np.isfinite(gross)
    df = pd.DataFrame({"d": np.asarray(d_idx)[m], "g": np.asarray(gross)[m]})
    df["n"] = df.g - cost
    r = {"config": name}
    for tag, sel in (("IS", df.d < IS_DAYS),) + ((("OOS", df.d >= IS_DAYS),) if oos else ()):
        x = df[sel]
        dly = x.groupby("d").n.mean()
        r[f"{tag}_n"] = len(x)
        r[f"{tag}_days"] = len(dly)
        r[f"{tag}_gross_bp"] = x.g.mean() * 1e4 if len(x) else np.nan
        r[f"{tag}_net_bp"] = x.n.mean() * 1e4 if len(x) else np.nan
        r[f"{tag}_win"] = (x.n > 0).mean() * 100 if len(x) else np.nan
        r[f"{tag}_t"] = dly.mean() / dly.std(ddof=1) * np.sqrt(len(dly)) if len(dly) > 5 else np.nan
    rows.append(r)


def w_stat(name, W, R, cost, oos):
    W = np.where(OKDAY, W, 0.0)
    d, k = np.nonzero(W)
    stat(name, d, W[d, k] * R[d, k], cost, oos)


def main(cost, oos):
    t0 = bi(9, 20)
    n_gap = NO[:, 0] / n_prev - 1
    rel_gap = gap - n_gap[:, None]
    # K. gap fade
    for lo, hi in ((0.01, 0.015), (0.015, 0.02), (0.02, 0.03), (0.03, 0.08), (0.02, 0.08)):
        band = (np.abs(gap) >= lo) & (np.abs(gap) < hi)
        for hh, mm in ((10, 15), (12, 0), (15, 10)):
            w_stat(f"K fade gap {lo*100:g}-{hi*100:g}% 0920->{hh:02d}{mm:02d}", -np.sign(gap) * band, hold(t0, bi(hh, mm)), cost, oos)
    band = (np.abs(gap) >= 0.02)
    w_stat("K fade gap>=2% UP gaps only (short) ->1510", np.where(band & (gap > 0), -1.0, 0.0), hold(t0, EXIT), cost, oos)
    w_stat("K fade gap>=2% DOWN gaps only (long) ->1510", np.where(band & (gap < 0), 1.0, 0.0), hold(t0, EXIT), cost, oos)
    band = (np.abs(rel_gap) >= 0.02)
    w_stat("K fade market-relative gap>=2% ->1510", -np.sign(rel_gap) * band, hold(t0, EXIT), cost, oos)
    w_stat("K fade gap>=2% entry 0930 ->1510", -np.sign(gap) * (np.abs(gap) >= 0.02), hold(bi(9, 30), EXIT), cost, oos)

    # N. NIFTY index (one instrument; futures cost ~3bp round trip, ETF ~13bp)
    days = np.arange(D)
    ncost = 0.0003
    for hh, mm in ((9, 45), (10, 15)):
        t = bi(hh, mm)
        mv = NC[:, t - 1] / n_prev - 1
        stat(f"N nifty mom {hh:02d}{mm:02d}->1510 [3bp]", days, np.sign(mv) * (NO[:, EXIT] / NO[:, t] - 1), ncost, oos)
        stat(f"N nifty first-move -> last 30m (1440->1510) [3bp]", days, np.sign(mv) * (NO[:, EXIT] / NO[:, bi(14, 40)] - 1), ncost, oos)
    for g in (0.003, 0.006):
        m = np.abs(n_gap) >= g
        stat(f"N nifty gap>={g*100:g}% fade 0920->1510 [3bp]", days[m], (-np.sign(n_gap) * (NO[:, EXIT] / NO[:, t0] - 1))[m], ncost, oos)
    mv = NC[:, bi(14, 0) - 1] / n_prev - 1
    stat("N nifty late-mom 1400->1510 [3bp]", days, np.sign(mv) * (NO[:, EXIT] / NO[:, bi(14, 0)] - 1), ncost, oos)

    # S. swing on daily closes, long-only, delivery cost ~25bp round trip; entered at 15:10, exited at 15:10 h days later
    px = O[:, EXIT, :]
    dcost = 0.0025
    for look, hd, kind in ((5, 5, "reversal"), (5, 5, "momentum"), (20, 5, "momentum"), (20, 10, "momentum"), (1, 1, "reversal")):
        past = px / np.vstack([np.full((look, S), np.nan), px[:-look]]) - 1
        fwd = np.vstack([px[hd:], np.full((hd, S), np.nan)]) / px - 1
        TB = top_bottom(past, 5)
        W = np.where(TB < 0, 1.0, 0.0) if kind == "reversal" else np.where(TB > 0, 1.0, 0.0)
        mkt = np.nanmean(fwd, axis=1, keepdims=True)  # equal-weight universe return over the same window
        step = np.zeros(D, dtype=bool); step[::hd] = True  # non-overlapping holding periods
        W = W * step[:, None]
        w_stat(f"S {kind} {look}d->hold {hd}d long5 [25bp]", W, fwd, dcost, oos)
        w_stat(f"S {kind} {look}d->hold {hd}d long5 EXCESS vs universe [25bp]", W, fwd - mkt, dcost, oos)
    on = np.vstack([O[1:, bi(9, 20), :], np.full((1, S), np.nan)]) / px - 1
    w_stat("S overnight 1510->next 0920, all stocks [25bp]", np.ones((D, S)), on, dcost, oos)
    w_stat("S overnight, today's top5 gainers [25bp]", np.where(top_bottom(px / prev_close - 1, 5) > 0, 1.0, 0.0), on, dcost, oos)

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 250, "display.max_rows", 200, "display.float_format", lambda v: f"{v:8.1f}")
    print(f"stock intraday round-trip cost = {cost*1e4:.0f} bp")
    print(df.to_string(index=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=0.0013)
    ap.add_argument("--oos", action="store_true")
    a = ap.parse_args()
    main(a.cost, a.oos)
