"""Stress test of the one market-condition rule that looked good in regime.py part C:
"each month hold only the strongest of NIFTY 50 / Next 50 / gold (by past return), or cash if none beats cash".

Checks: every lookback (not just the one that won), top-1 vs top-2, rebalance on different days of the month,
slower execution, double costs, two halves, calendar years, rolling 12-month and 3-year outcomes.

Usage: python research/regime_stress.py
"""
from __future__ import annotations

import os
import pickle

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CASH, FD = 0.06, 0.07
pd.set_option("display.width", 240, "display.float_format", lambda v: f"{v:,.1f}")

raw = pickle.load(open(os.path.join(HERE, "_assets.pkl"), "rb"))
px = pd.DataFrame({"NIFTY 50": raw["^NSEI"], "Next 50": raw["JUNIORBEES.NS"], "Gold": raw["GOLDBEES.NS"]}).dropna()
r = px.pct_change()
r = r.mask(r.abs() > 0.12, 0.0)
px = (1 + r.fillna(0)).cumprod()
RET = px.pct_change().fillna(0)
START = px.index[260]


def run(look_m=6, top=1, offset=0, lag=1, cost=0.0015, static=None) -> pd.Series:
    """Daily net returns. Signal every 21 trading days (shifted by `offset`), executed `lag` days later at the close."""
    days = px.index
    w = pd.Series(0.0, index=px.columns)
    pending = None
    out = np.zeros(len(days))
    for i in range(260, len(days)):
        # today's return is earned on the weights held coming into today
        out[i] = float((w * RET.iloc[i]).sum()) + (1 - w.sum()) * CASH / 252
        if pending is not None and i >= pending[0]:
            out[i] -= (pending[1] - w).abs().sum() * cost
            w, pending = pending[1], None
        if (i - offset) % 21 == 0:
            if static is not None:
                new = pd.Series(static, index=px.columns)
            else:
                p = px.iloc[i] / px.iloc[i - look_m * 21] - 1
                good = p[p > CASH * look_m / 12].nlargest(top)
                new = pd.Series(0.0, index=px.columns)
                new[good.index] = 1.0 / top
            pending = (i + lag, new)
    return pd.Series(out[260:], index=days[260:])


def stats(d: pd.Series) -> dict:
    eq = (1 + d).cumprod()
    yrs = len(d) / 252
    yearly = (1 + d).groupby(d.index.year).prod() - 1
    return {"CAGR %": (eq.iloc[-1] ** (1 / yrs) - 1) * 100, "vol %": d.std() * np.sqrt(252) * 100,
            "worst fall %": (eq / eq.cummax() - 1).min() * 100, "worst year %": yearly.min() * 100,
            "Rs 1 lakh became": eq.iloc[-1] * 1e5}


if __name__ == "__main__":
    nif = run(static=[1, 0, 0])
    thirds = run(static=[1 / 3, 1 / 3, 1 / 3])
    print(f"period {nif.index[0].date()} .. {nif.index[-1].date()}  ({len(nif)/252:.1f} years, daily accounting)")
    print(f"7% FD: Rs 1 lakh -> Rs {1e5*(1+FD)**(len(nif)/252):,.0f}\n")

    print("1. EVERY LOOKBACK, strongest 1 and strongest 2 (the first run only looked at 6 months / top 1)")
    rows = []
    for top in (1, 2):
        for L in (1, 3, 6, 9, 12):
            rows.append({"rule": f"strongest {top}, {L}-month lookback", **stats(run(L, top))})
    rows += [{"rule": "static thirds, rebalanced", **stats(thirds)}, {"rule": "NIFTY 50 buy and hold", **stats(nif)}]
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n2. LUCK OF THE REBALANCE DAY: 6-month, strongest 1, started on each of 21 different days of the month")
    c = [stats(run(6, 1, offset=o)) for o in range(21)]
    cg, dd = np.array([x["CAGR %"] for x in c]), np.array([x["worst fall %"] for x in c])
    print(f"   CAGR: min {cg.min():.1f}  median {np.median(cg):.1f}  max {cg.max():.1f}     worst fall: best {dd.max():.1f}  median {np.median(dd):.1f}  worst {dd.min():.1f}")
    c2 = [stats(run(6, 2, offset=o)) for o in range(21)]
    cg2, dd2 = np.array([x["CAGR %"] for x in c2]), np.array([x["worst fall %"] for x in c2])
    print(f"   strongest 2 -> CAGR: min {cg2.min():.1f}  median {np.median(cg2):.1f}  max {cg2.max():.1f}     worst fall: best {dd2.max():.1f}  median {np.median(dd2):.1f}  worst {dd2.min():.1f}")

    # the "honest" version from here on: average of all 21 start days and of 3/6/9/12 lookbacks = no lucky choice
    ens = pd.concat([run(L, 1, offset=o) for L in (3, 6, 9, 12) for o in (0, 5, 10, 15)], axis=1).mean(axis=1)
    ens2 = pd.concat([run(L, 2, offset=o) for L in (3, 6, 9, 12) for o in (0, 5, 10, 15)], axis=1).mean(axis=1)
    print("\n3. NO-LUCK VERSION: average of 16 copies (lookbacks 3/6/9/12 x four rebalance days)")
    print(pd.DataFrame([{"rule": "strongest 1, blended", **stats(ens)}, {"rule": "strongest 2, blended", **stats(ens2)},
                        {"rule": "static thirds", **stats(thirds)}, {"rule": "NIFTY 50", **stats(nif)}]).to_string(index=False))

    print("\n4. HARSHER ASSUMPTIONS on 6-month / strongest 1")
    print(pd.DataFrame([{"case": "base (trade next day, 0.15%/side)", **stats(run(6, 1))},
                        {"case": "trade 5 days late", **stats(run(6, 1, lag=5))},
                        {"case": "costs doubled to 0.30%/side", **stats(run(6, 1, cost=0.003))},
                        {"case": "costs 0.50%/side", **stats(run(6, 1, cost=0.005))}]).to_string(index=False))

    print("\n5. TWO HALVES (CAGR % / worst fall %)")
    h = len(ens) // 2
    for nm, sl in (("first half ", slice(0, h)), ("second half", slice(h, None))):
        a, b, c_, d = (stats(x.iloc[sl]) for x in (ens, ens2, thirds, nif))
        print(f"   {nm} {ens.index[sl][0].date()}..{ens.index[sl][-1].date()}: strongest-1 {a['CAGR %']:.1f} / {a['worst fall %']:.1f}   "
              f"strongest-2 {b['CAGR %']:.1f} / {b['worst fall %']:.1f}   thirds {c_['CAGR %']:.1f} / {c_['worst fall %']:.1f}   NIFTY {d['CAGR %']:.1f} / {d['worst fall %']:.1f}")

    yr = pd.DataFrame({k: (1 + v).groupby(v.index.year).prod() - 1 for k, v in
                       (("strongest 1", ens), ("strongest 2", ens2), ("static thirds", thirds), ("NIFTY", nif))}) * 100
    print("\n6. CALENDAR YEARS, % (blended versions; last column is the year to date)")
    print(yr.round(1).T.to_string())

    print("\n7. HOW OFTEN DID IT BEAT A 7% FD?")
    for k, v in (("strongest 1 blended", ens), ("strongest 2 blended", ens2), ("static thirds", thirds), ("NIFTY 50", nif)):
        eq = (1 + v).cumprod()
        r12 = (eq / eq.shift(252) - 1).dropna()
        r36 = ((eq / eq.shift(756)) ** (1 / 3) - 1).dropna()
        print(f"   {k:22s} any 12-month window: beat FD {100*(r12>FD).mean():4.0f}% of the time, lost money {100*(r12<0).mean():4.0f}%, worst {r12.min()*100:+.0f}%   |   "
              f"any 3-year window: beat FD {100*(r36>FD).mean():4.0f}%, worst {r36.min()*100:+.1f}%/yr")
        print(f"   {'':22s} past 12 months: {(eq.iloc[-1]/eq.iloc[-253]-1)*100:+.1f}%")

    ex = ens - thirds
    m = (1 + ex).groupby([ex.index.year, ex.index.month]).prod() - 1
    print(f"\n8. Is the switching itself worth anything over just holding all three?  strongest-1 minus thirds: {m.mean()*1200:+.1f}%/yr, t = {m.mean()/m.std(ddof=1)*np.sqrt(len(m)):+.2f}")
    ex = ens2 - thirds
    m = (1 + ex).groupby([ex.index.year, ex.index.month]).prod() - 1
    print(f"   strongest-2 minus thirds: {m.mean()*1200:+.1f}%/yr, t = {m.mean()/m.std(ddof=1)*np.sqrt(len(m)):+.2f}")
    held = pd.Series({c_: 0 for c_ in px.columns})
    print(f"   data check: annualised return of each asset over the period: " + ", ".join(f"{c_} {stats(RET[c_].loc[START:])['CAGR %']:.1f}%" for c_ in px.columns))
