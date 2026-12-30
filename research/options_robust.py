"""Stress tests for the one option result that looked positive: selling the ATM NIFTY straddle intraday.

  1. Entry realism: the backtest sells at each leg's first print of the day. How much worse can the real fill
     be before the profit is gone?
  2. Stability: half-year blocks, and by days-to-expiry.
  3. Defined-risk version that needs far less capital: intraday iron fly (short straddle + long wings).
  4. Tail: the worst days.

Usage: python research/options_robust.py
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from options_backtest import CHAIN, DAYS, EXPIRIES, LOT, SPOT, atm_by_parity, leg_cost, nearest, px, strikes


def day_trade(d, haircut=0.0, stop=None, wing=None, only_dte=None):
    """One day's short ATM straddle (optionally with wings / per-leg stop). Returns (net Rs, dte) or None."""
    exp = min(e for e in EXPIRIES if e >= d)
    if exp not in CHAIN[d].index.get_level_values(0):
        return None
    dte = int(np.busday_count(np.datetime64(d, "D"), np.datetime64(exp, "D")))
    if only_dte is not None and dte not in only_dte:
        return None
    atm = atm_by_parity(d, exp, "OpnPric")
    if not np.isfinite(atm):
        return None
    lot = int(LOT[d])
    net = 0.0
    for typ in ("CE", "PE"):
        o, c, h = (px(d, exp, atm, typ, col) for col in ("OpnPric", "ClsPric", "HghPric"))
        if not all(np.isfinite(v) for v in (o, c, h)):
            return None
        o_fill = o * (1 - haircut)                      # sold lower than the first print
        exit_px = o * (1 + stop) if (stop and h >= o * (1 + stop)) else c
        net += (o_fill - exit_px) * lot - leg_cost(o_fill, lot, True) - leg_cost(exit_px, lot, False)
    if wing:
        ks = strikes(d, exp)
        for typ, k in (("CE", nearest(ks, atm + wing)), ("PE", nearest(ks, atm - wing))):
            o, c = px(d, exp, k, typ, "OpnPric"), px(d, exp, k, typ, "ClsPric")
            if not (np.isfinite(o) and np.isfinite(c)):
                return None
            o_fill = o * (1 + haircut)                  # bought higher than the first print
            net += (c - o_fill) * lot - leg_cost(o_fill, lot, False) - leg_cost(c, lot, True)
    return net, dte


def series(**kw) -> pd.DataFrame:
    rows = [(d, *r) for d in DAYS if (r := day_trade(d, **kw)) is not None]
    return pd.DataFrame(rows, columns=["d", "net", "dte"]).set_index("d")


def line(label, df, capital):
    yrs = (df.index[-1] - df.index[0]).days / 365.25
    eq = df.net.cumsum()
    dd = (eq - eq.cummax()).min()
    t = df.net.mean() / df.net.std(ddof=1) * np.sqrt(len(df))
    print(f"{label:52s} n={len(df):4d} win={100*(df.net>0).mean():5.1f}% avg=Rs{df.net.mean():8,.0f} worst=Rs{df.net.min():9,.0f} "
          f"per yr=Rs{df.net.sum()/yrs:10,.0f} ({df.net.sum()/yrs/capital*100:+6.1f}%/yr on Rs{capital:,.0f}) maxDD={dd/capital*100:6.1f}% t={t:+.2f}")


if __name__ == "__main__":
    lot, spot = int(LOT.iloc[-1]), float(SPOT.iloc[-1])
    cap_naked = 1.3 * 0.16 * spot * lot
    print("1. ENTRY REALISM - short ATM straddle open->close, 30% stop per leg, fills worse than the first print by:")
    for hc in (0.0, 0.01, 0.02, 0.03, 0.05):
        line(f"   {hc*100:.0f}% worse entry", series(haircut=hc, stop=0.30), cap_naked)

    print("\n2. STABILITY - same strategy at a 2% worse entry, half-year blocks:")
    base = series(haircut=0.02, stop=0.30)
    for (y, h), g in base.groupby([base.index.year, (base.index.month > 6).astype(int) + 1]):
        print(f"   {y} H{h}: n={len(g):3d}  net Rs{g.net.sum():10,.0f}  win {100*(g.net>0).mean():4.1f}%  worst day Rs{g.net.min():9,.0f}")
    m = base.net.groupby([base.index.year, base.index.month]).sum()
    print(f"   months profitable: {(m>0).sum()} of {len(m)};  worst month Rs{m.min():,.0f};  best month Rs{m.max():,.0f}")
    print("   by trading days to expiry (0 = expiry day):")
    for dte, g in base.groupby(base.dte.clip(upper=4)):
        print(f"     DTE {dte}{'+' if dte == 4 else ' '}: n={len(g):3d} avg Rs{g.net.mean():7,.0f} win {100*(g.net>0).mean():4.1f}% t={g.net.mean()/g.net.std(ddof=1)*np.sqrt(len(g)):+.2f}")

    print("\n3. DEFINED-RISK VERSION - intraday iron fly (short ATM straddle + long wings), 2% worse entry on every leg:")
    for wing in (300, 500, 800):
        line(f"   wings +/-{wing} points", series(haircut=0.02, wing=wing), 1.25 * wing * lot)
        line(f"   wings +/-{wing}, expiry day only", series(haircut=0.02, wing=wing, only_dte={0}), 1.25 * wing * lot)

    print("\n4. TAIL - naked short straddle open->close, no stop: five worst days vs NIFTY's move that day")
    naked = series()
    spot_ret = SPOT.pct_change()
    for d, r in naked.net.nsmallest(5).items():
        print(f"   {d.date()}  Rs{r:9,.0f}   NIFTY close-to-close {spot_ret.get(d, np.nan)*100:+.2f}%")
    print(f"   largest NIFTY daily move in the sample: {spot_ret.abs().max()*100:.2f}%   (2020 had -13% in a day; 2024 election day -5.9%)")
