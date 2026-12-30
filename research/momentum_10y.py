"""Monthly-rebalanced momentum portfolio, 10 years of daily data, delivery (CNC) costs.

Design fixed before running (every variant is printed):
  * Signal on the last trading day of each month, using closes up to that day: total return over the past
    L months, skipping the most recent month (the standard "L-1" momentum). L in {3, 6, 12}.
  * Hold the top N stocks equal-weight for the next month. N in {10, 20}. Trades fill at the NEXT day's close
    (one full day after the signal), so there is no look-ahead.
  * Cost: 0.15% of traded value per side (STT 0.1%, stamp, exchange, GST, slippage) on actual turnover.
  * One extra variant: same as 12-1/top-10 but in cash (earning the FD rate) whenever NIFTY closes the month
    below its 200-day average.
  * Benchmarks: equal-weight of the same universe (isolates the momentum effect from the universe's own
    survivorship bias), NIFTY 50 price index, and a 7% FD.

Two universes:
  A. "today"  - 105 stocks that are large/mid caps TODAY. Biased upwards: it contains the winners by construction.
  B. "2016"   - approx. the NIFTY 50 as it stood in late 2016, including names that later collapsed
                (YESBANK, ZEEL, IDEA). No hindsight in the stock list. This is the honest test.

Usage: python research/momentum_10y.py
"""
from __future__ import annotations

import os
import pickle

import numpy as np
import pandas as pd

from gap_fade_10y import UNIVERSE

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "_adj10y.pkl")
NIFTY_2016 = """ACC ADANIPORTS AMBUJACEM ASIANPAINT AUROPHARMA AXISBANK BAJAJ-AUTO BANKBARODA BHEL BPCL BHARTIARTL
INDUSTOWER BOSCHLTD CIPLA COALINDIA DRREDDY EICHERMOT GAIL GRASIM HCLTECH HDFCBANK HEROMOTOCO HINDALCO HINDUNILVR
ICICIBANK IDEA INDUSINDBK INFY ITC KOTAKBANK LT LUPIN M&M MARUTI NTPC ONGC POWERGRID RELIANCE SBIN SUNPHARMA TCS
TATAPOWER TATASTEEL TECHM ULTRACEMCO WIPRO YESBANK ZEEL IOC VEDL UPL""".split()
FD = 0.07
COST_PER_SIDE = 0.0015


def load() -> tuple[pd.DataFrame, pd.Series]:
    if os.path.exists(CACHE):
        return pickle.load(open(CACHE, "rb"))
    import yfinance as yf
    names = sorted(set(UNIVERSE) | set(NIFTY_2016))
    raw = yf.download([s + ".NS" for s in names] + ["^NSEI"], period="10y", interval="1d", auto_adjust=True,
                      progress=False, group_by="ticker", threads=True)
    px = pd.DataFrame({s: raw[s + ".NS"]["Close"] for s in names if (s + ".NS") in raw.columns.get_level_values(0)})
    px = px.dropna(axis=1, how="all")
    nifty = raw["^NSEI"]["Close"].dropna()
    pickle.dump((px, nifty), open(CACHE, "wb"))
    return px, nifty


def clean(px: pd.DataFrame) -> pd.DataFrame:
    r = px.pct_change(fill_method=None)
    bad = r.abs() > 0.40  # unadjusted corporate actions / bad prints: neutralise that single day's return
    if bad.values.sum():
        print(f"  neutralised {int(bad.values.sum())} single-day moves > 40% (data errors / unadjusted actions): "
              + ", ".join(sorted(bad.columns[bad.any()])))
    r = r.mask(bad, 0.0)
    return (1 + r.fillna(0)).cumprod().where(px.notna())


def backtest(px: pd.DataFrame, nifty: pd.Series, L: int, N: int, trend_filter: bool = False) -> pd.DataFrame:
    """Return a monthly DataFrame: strategy net return, turnover, equal-weight universe return."""
    days = px.index
    month_end = pd.Series(days, index=days).groupby([days.year, days.month]).last().values
    pos = {d: i for i, d in enumerate(days)}
    ma200 = nifty.rolling(200).mean()
    rows, w_prev = [], pd.Series(dtype=float)
    for j in range(L + 1, len(month_end) - 1):
        sig_day, prev_me, look_me = month_end[j], month_end[j - 1], month_end[j - L]
        i_in = pos[sig_day] + 1                       # trade at next day's close
        i_out = pos[month_end[j + 1]] + 1
        if i_out >= len(days):
            break
        mom = px.loc[prev_me] / px.loc[look_me] - 1   # L-month return, skipping the latest month
        elig = mom.dropna()
        elig = elig[px.loc[sig_day, elig.index].notna()]
        if len(elig) < 3 * N:
            continue
        picks = elig.nlargest(N).index
        fwd = px.iloc[i_out] / px.iloc[i_in] - 1
        in_cash = trend_filter and nifty.reindex([sig_day]).iloc[0] < ma200.reindex([sig_day]).iloc[0]
        w_new = pd.Series(0.0 if in_cash else 1.0 / N, index=picks)
        allnames = w_prev.index.union(w_new.index)
        turnover = (w_new.reindex(allnames, fill_value=0) - w_prev.reindex(allnames, fill_value=0)).abs().sum()
        hold_days = i_out - i_in
        gross = (FD * hold_days / 252) if in_cash else fwd[picks].mean()
        rows.append({"date": days[i_out], "net": gross - turnover * COST_PER_SIDE, "gross": gross, "turnover": turnover,
                     "ew": fwd[elig.index].mean(), "nifty": nifty.reindex(days).ffill().iloc[i_out] / nifty.reindex(days).ffill().iloc[i_in] - 1,
                     "fd": FD * hold_days / 252})
        w_prev = w_new
    return pd.DataFrame(rows).set_index("date")


def stats(r: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    yrs = len(r) / 12
    dd = (eq / eq.cummax() - 1).min()
    return {"CAGR%": (eq.iloc[-1] ** (1 / yrs) - 1) * 100, "vol%": r.std() * np.sqrt(12) * 100,
            "maxDD%": dd * 100, "worst_mo%": r.min() * 100, "x": eq.iloc[-1]}


def report(label: str, px: pd.DataFrame, nifty: pd.Series) -> None:
    print(f"\n=== Universe {label}: {px.shape[1]} stocks ===")
    px = clean(px)
    out, keep = [], {}
    for L in (3, 6, 12):
        for N in (10, 20):
            if px.shape[1] < 3 * N:
                continue
            bt = backtest(px, nifty, L, N)
            keep[(L, N)] = bt
            ex = bt.net - bt.ew
            s = stats(bt.net)
            out.append({"variant": f"{L}-1 mom, top {N}", **s, "turnover/yr%": bt.turnover.mean() * 12 * 50,
                        "excess_vs_EW%/yr": ex.mean() * 1200, "t(excess)": ex.mean() / ex.std(ddof=1) * np.sqrt(len(ex)),
                        "months": len(bt)})
    base = keep[(12, 10)]
    bt = backtest(px, nifty, 12, 10, trend_filter=True)
    ex = bt.net - bt.ew
    out.append({"variant": "12-1 top 10 + NIFTY 200d filter", **stats(bt.net), "turnover/yr%": bt.turnover.mean() * 12 * 50,
                "excess_vs_EW%/yr": ex.mean() * 1200, "t(excess)": ex.mean() / ex.std(ddof=1) * np.sqrt(len(ex)), "months": len(bt)})
    for nm, col in (("equal-weight universe (no skill)", "ew"), ("NIFTY 50 price index", "nifty"), ("FD at 7%", "fd")):
        out.append({"variant": nm, **stats(base[col]), "months": len(base)})
    pd.set_option("display.width", 220, "display.float_format", lambda v: f"{v:7.1f}")
    print(pd.DataFrame(out).to_string(index=False))
    yr = pd.DataFrame({"mom 12-1 top10": (1 + base.net).groupby(base.index.year).prod() - 1,
                       "EW universe": (1 + base.ew).groupby(base.index.year).prod() - 1,
                       "NIFTY": (1 + base.nifty).groupby(base.index.year).prod() - 1}) * 100
    print("\nCalendar years, % return (12-1 top 10, net of costs):")
    print(yr.round(1).to_string())
    h = len(base) // 2
    for nm, part in (("first half", base.iloc[:h]), ("second half", base.iloc[h:])):
        ex = part.net - part.ew
        print(f"  {nm}: momentum {stats(part.net)['CAGR%']:.1f}%/yr vs EW {stats(part.ew)['CAGR%']:.1f}%/yr vs NIFTY {stats(part.nifty)['CAGR%']:.1f}%/yr"
              f"  (excess t={ex.mean()/ex.std(ddof=1)*np.sqrt(len(ex)):+.2f})")


if __name__ == "__main__":
    px, nifty = load()
    print(f"data: {px.index.min().date()} .. {px.index.max().date()}, {px.shape[1]} stocks downloaded")
    report("A (today's large/mid caps - biased upward)", px[[c for c in px.columns if c in set(UNIVERSE)]], nifty)
    report("B (NIFTY 50 as of late 2016, incl. later losers - honest)", px[[c for c in px.columns if c in set(NIFTY_2016)]], nifty)


def trend_filter_on_index(nifty: pd.Series) -> None:
    """Hold NIFTY while its month-end close is above its N-day average, otherwise sit in the FD. Decision at
    month-end close, executed at the next day's close; 0.15% per side when switching."""
    print("\n=== Trend filter on the NIFTY 50 itself (price index, dividends excluded) ===")
    days = nifty.index
    me = pd.Series(days, index=days).groupby([days.year, days.month]).last().values
    pos = {d: i for i, d in enumerate(days)}
    out = []
    for n in (None, 100, 150, 200, 250):
        ma = nifty.rolling(n).mean() if n else None
        rets, prev_in, switches = [], True, 0
        for j in range(13, len(me) - 1):
            i_in, i_out = pos[me[j]] + 1, pos[me[j + 1]] + 1
            if i_out >= len(days):
                break
            invested = True if n is None else bool(nifty.loc[me[j]] > ma.loc[me[j]])
            r = nifty.iloc[i_out] / nifty.iloc[i_in] - 1 if invested else FD * (i_out - i_in) / 252
            if invested != prev_in:
                r -= COST_PER_SIDE
                switches += 1
            rets.append(r)
            prev_in = invested
        s = stats(pd.Series(rets))
        out.append({"rule": "buy and hold" if n is None else f"in market only above {n}-day average", **s, "switches": switches})
    print(pd.DataFrame(out).to_string(index=False))


if __name__ == "__main__":
    trend_filter_on_index(load()[1])
