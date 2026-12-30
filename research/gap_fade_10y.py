"""10-year check of the one lead from edge_research.py: fading stock-specific opening gaps, intraday.

Daily bars can only approximate the tradable rule (enter 09:20, exit 15:10). On the 1-year 5-minute data the
daily open->close proxy overstated the tradable gross return by ~12bp per trade (the first five minutes are not
capturable), so that haircut is charged here on top of the 13bp round-trip cost: total 25bp per trade.

Caveats printed with the results: universe = today's large caps (survivorship bias favours buying gap-downs),
and the daily open is an auction print, not a fill.

Usage: python research/gap_fade_10y.py            (downloads once to research/_daily10y.pkl)
"""
from __future__ import annotations

import os
import pickle

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "_daily10y.pkl")
UNIVERSE = """ADANIENT ADANIPORTS APOLLOHOSP ASIANPAINT AXISBANK BAJAJ-AUTO BAJAJFINSV BAJFINANCE BEL BHARTIARTL BPCL
BRITANNIA CIPLA COALINDIA DRREDDY EICHERMOT GRASIM HCLTECH HDFCBANK HDFCLIFE HEROMOTOCO HINDALCO HINDUNILVR ICICIBANK
INDUSINDBK INFY ITC JSWSTEEL KOTAKBANK LT M&M MARUTI NESTLEIND NTPC ONGC POWERGRID RELIANCE SBILIFE SBIN SHRIRAMFIN
SUNPHARMA TATACONSUM TATAMOTORS TATASTEEL TCS TECHM TITAN TRENT ULTRACEMCO WIPRO
AMBUJACEM AUROPHARMA BANKBARODA BHEL BIOCON BOSCHLTD CANBK CHOLAFIN COLPAL DABUR DIVISLAB DLF GAIL GODREJCP HAL
HAVELLS ICICIPRULI IOC JINDALSTEL LUPIN MARICO MUTHOOTFIN PIDILITIND PNB SAIL SIEMENS SRF TATAPOWER TORNTPHARM TVSMOTOR
UPL VEDL VOLTAS ZYDUSLIFE ABB ACC ASHOKLEY BANDHANBNK BERGEPAINT CONCOR CUMMINSIND ESCORTS EXIDEIND FEDERALBNK
GLENMARK IDFCFIRSTB IGL INDIGO LICHSGFIN MFSL MPHASIS NAUKRI NMDC OFSS PAGEIND PEL PETRONET PFC RECLTD TATACHEM""".split()


def download() -> dict:
    import yfinance as yf
    tick = [s + ".NS" for s in UNIVERSE] + ["^NSEI"]
    raw = yf.download(tick, period="10y", interval="1d", auto_adjust=False, progress=False, group_by="ticker", threads=True)
    out = {}
    for t in tick:
        try:
            df = raw[t][["Open", "High", "Low", "Close", "Volume"]].dropna()
        except Exception:
            continue
        if len(df) > 250:
            out[t.replace(".NS", "")] = df
    return out


def main() -> None:
    if os.path.exists(CACHE):
        data = pickle.load(open(CACHE, "rb"))
    else:
        data = download()
        pickle.dump(data, open(CACHE, "wb"))
    nifty = data.pop("^NSEI")
    n_gap = nifty.Open / nifty.Close.shift(1) - 1
    rows = []
    for s, df in data.items():
        g = df.Open / df.Close.shift(1) - 1
        x = pd.DataFrame({"sym": s, "gap": g, "ngap": n_gap.reindex(df.index), "oc": df.Close / df.Open - 1,
                          "ho": df.High / df.Open - 1, "lo": df.Low / df.Open - 1})
        rows.append(x.dropna())
    a = pd.concat(rows)
    a = a[(a.gap.abs() < 0.15) & (a.oc.abs() < 0.25)]  # drop unadjusted corporate actions / bad prints
    a["rel"] = a.gap - a.ngap
    a["year"] = a.index.year
    print(f"stocks={a.sym.nunique()}  stock-days={len(a):,}  {a.index.min().date()} .. {a.index.max().date()}")
    cost = 0.0025

    def line(name: str, x: pd.DataFrame, side: pd.Series) -> None:
        net = side * x.oc - cost
        daily = net.groupby(level=0).mean()
        t = daily.mean() / daily.std(ddof=1) * np.sqrt(len(daily)) if len(daily) > 5 else np.nan
        print(f"{name:42s} n={len(net):6d} days={len(daily):5d} gross={(side*x.oc).mean()*1e4:+7.1f}bp net={net.mean()*1e4:+7.1f}bp "
              f"win={100*(net>0).mean():5.1f}% t={t:+6.2f}")

    print(f"\nFade the stock-specific gap, open->close, net of {cost*1e4:.0f}bp (13bp costs + 12bp daily-bar haircut)")
    for thr in (0.015, 0.02, 0.025, 0.03, 0.04, 0.06):
        x = a[a.rel.abs() >= thr]
        line(f"|relgap|>={thr*100:g}% both sides", x, -np.sign(x.rel))
    for thr in (0.02, 0.03, 0.04):
        x = a[a.rel <= -thr]; line(f"relgap<=-{thr*100:g}% LONG (buy the gap-down)", x, pd.Series(1.0, index=x.index))
        x = a[a.rel >= thr]; line(f"relgap>=+{thr*100:g}% SHORT (sell the gap-up)", x, pd.Series(-1.0, index=x.index))

    print("\nBy calendar year, |relgap|>=2% both sides (is it stable, or one lucky period?)")
    x = a[a.rel.abs() >= 0.02]
    net = -np.sign(x.rel) * x.oc - cost
    yr = pd.DataFrame({"n": net.groupby(x.year).size(), "net_bp": net.groupby(x.year).mean() * 1e4,
                       "win%": (net > 0).groupby(x.year).mean() * 100,
                       "long_bp": net[x.rel < 0].groupby(x.year[x.rel < 0]).mean() * 1e4,
                       "short_bp": net[x.rel > 0].groupby(x.year[x.rel > 0]).mean() * 1e4})
    print(yr.round(1).to_string())

    print("\nRisk of one trade (|relgap|>=2%, no stop): worst intraday excursion against the position")
    adverse = np.where(x.rel < 0, x.lo, -x.ho)  # long suffers the low, short suffers the high
    print("  adverse excursion percentiles 50/90/99/worst: " + " / ".join(f"{v*100:.1f}%" for v in np.percentile(adverse, [50, 10, 1, 0])))
    print("  trade P&L percentiles 1/5/50/95/99: " + " / ".join(f"{v*100:+.1f}%" for v in np.percentile(net, [1, 5, 50, 95, 99])))


if __name__ == "__main__":
    main()
