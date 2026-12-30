"""Does adapting to market conditions produce a profit?  Three levels, rules fixed before running.

  A. Intraday, stocks (1 year of 5-minute bars): classify the day at 10:15 from NIFTY, then
       trend day  (NIFTY moved >= 0.5% from yesterday's close) -> follow: long the 5 strongest stocks if up,
                                                                  short the 5 weakest if down
       quiet day  (NIFTY moved < 0.25%)                         -> fade: short the 5 strongest, long the 5 weakest
       in between                                               -> no trade
     hold to 15:10, 0.13% round-trip cost.  First 165 sessions = search, last 82 = held-out.

  B. Weekly NIFTY options (2 years of real NSE prices): compare the move the option market is pricing
     (ATM straddle / spot) with what NIFTY has actually been doing (20-day realised volatility).
       options expensive (top third of that ratio)  -> sell the straddle with protective wings (iron fly)
       options cheap     (bottom third)             -> buy the straddle
       otherwise                                    -> no trade
     Thresholds are set on year 1 only; year 2 is held-out.

  C. Monthly, whole assets (2009-2026): each month-end, for NIFTY 50, Next 50 and gold separately,
       hold it if its 12-month return beats cash, otherwise keep that third of the money in cash (6%).
     Trades fill one day after the signal, 0.15% per side.  Also: the same idea using a 10-month average,
     "hold only the single strongest asset", and volatility-scaled NIFTY.  Compared with buy-and-hold and a 7% FD.

Usage: python research/regime.py
"""
from __future__ import annotations

import os
import pickle
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
pd.set_option("display.width", 240, "display.float_format", lambda v: f"{v:,.1f}")


# ─────────────────────────────────────────────── A. intraday regime switch ───────────────────────────────────
def part_a() -> None:
    import edge_research as E
    from edge_research import D, EXIT, IS_DAYS, OKDAY, bi, hold, nifty_since_prev_close, since_prev_close, top_bottom
    print("=" * 110 + "\nA. INTRADAY REGIME SWITCH ON STOCKS (decide at 10:15, exit 15:10, net of 0.13% per trade)\n" + "=" * 110)
    t = bi(10, 15)
    nmv = nifty_since_prev_close(t)
    rel = since_prev_close(t) - nmv[:, None]
    TB = top_bottom(rel, 5)
    R = hold(t, EXIT)
    cost = 0.0013
    up, dn, quiet = nmv >= 0.005, nmv <= -0.005, np.abs(nmv) < 0.0025
    parts = {
        "trend-up day: long 5 strongest": np.where(up[:, None] & (TB > 0), 1.0, 0.0),
        "trend-down day: short 5 weakest": np.where(dn[:, None] & (TB < 0), -1.0, 0.0),
        "quiet day: fade (short strongest, long weakest)": np.where(quiet[:, None], -TB, 0.0),
    }
    parts["ALL THREE COMBINED (the adaptive strategy)"] = sum(parts.values())
    rows = []
    for name, W in parts.items():
        W = np.where(OKDAY, W, 0.0)
        d, k = np.nonzero(W)
        x = W[d, k] * R[d, k]
        ok = np.isfinite(x)
        d, x = d[ok], x[ok]
        r = {"rule": name}
        for tag, sel in (("search", d < IS_DAYS), ("held-out", d >= IS_DAYS)):
            net = x[sel] - cost
            dl = pd.Series(net).groupby(d[sel]).mean()
            r[f"{tag} trades"] = len(net)
            r[f"{tag} gross %"] = x[sel].mean() * 100
            r[f"{tag} net %"] = net.mean() * 100
            r[f"{tag} t"] = dl.mean() / dl.std(ddof=1) * np.sqrt(len(dl)) if len(dl) > 5 else np.nan
        rows.append(r)
    pd.set_option("display.float_format", lambda v: f"{v:,.2f}")
    print(pd.DataFrame(rows).to_string(index=False))
    pd.set_option("display.float_format", lambda v: f"{v:,.1f}")
    print(f"days classified: trend-up {int(up.sum())}, trend-down {int(dn.sum())}, quiet {int(quiet.sum())}, no-trade {int(D - up.sum() - dn.sum() - quiet.sum())}")


# ─────────────────────────────────────────────── B. options: rich vs cheap ───────────────────────────────────
def part_b() -> None:
    from options_backtest import CHAIN, EXPIRIES, LOT, SPOT, nearest, px, run_expiry_trade, strikes
    print("\n" + "=" * 110 + "\nB. WEEKLY NIFTY OPTIONS: SELL WHEN EXPENSIVE, BUY WHEN CHEAP (1 lot, net of costs)\n" + "=" * 110)
    rv = np.log(SPOT).diff().rolling(20).std()
    exps = [e for e in EXPIRIES if e in SPOT.index]
    rows = []
    for i in range(len(exps) - 1):
        d0, e = exps[i], exps[i + 1]
        if (e - d0).days > 9 or e not in CHAIN[d0].index.get_level_values(0) or not np.isfinite(rv.get(d0, np.nan)):
            continue
        ks = strikes(d0, e)
        s = float(SPOT[d0])
        atm = nearest(ks, s)
        ce, pe = px(d0, e, atm, "CE"), px(d0, e, atm, "PE")
        if not (np.isfinite(ce) and np.isfinite(pe)):
            continue
        strad = ce + pe
        n_days = int(np.busday_count(np.datetime64(d0, "D"), np.datetime64(e, "D")))
        expected = 0.8 * rv[d0] * np.sqrt(max(n_days, 1)) * s      # what recent behaviour implies the straddle is worth
        up, dn = nearest(ks, atm + strad), nearest(ks, atm - strad)
        fly = run_expiry_trade(d0, e, [(atm, "CE", -1), (atm, "PE", -1), (up, "CE", 1), (dn, "PE", 1)])
        naked = run_expiry_trade(d0, e, [(atm, "CE", -1), (atm, "PE", -1)])
        long_ = run_expiry_trade(d0, e, [(atm, "CE", 1), (atm, "PE", 1)])
        if fly and naked and long_:
            rows.append({"entry": d0, "ratio": strad / expected, "sell fly": fly[0], "sell naked": naked[0], "buy": long_[0],
                         "moved/priced": abs(float(SPOT[e]) - atm) / strad})
    df = pd.DataFrame(rows).set_index("entry")
    half = len(df) // 2
    y1, y2 = df.iloc[:half], df.iloc[half:]
    lo, hi = y1.ratio.quantile([1 / 3, 2 / 3])
    print(f"weeks: {len(df)}  (year 1: {len(y1)}, year 2: {len(y2)})   'expensive' = priced/recent > {hi:.2f},  'cheap' = < {lo:.2f}  (set on year 1 only)")
    print(f"on average NIFTY moved {df['moved/priced'].mean()*100:.0f}% of what the straddle priced in (below 100% favours sellers before costs)")

    def tab(part: pd.DataFrame, label: str) -> None:
        out = []
        for name, sel, col in (("expensive weeks -> sell iron fly", part.ratio > hi, "sell fly"),
                               ("expensive weeks -> sell naked straddle", part.ratio > hi, "sell naked"),
                               ("cheap weeks -> buy straddle", part.ratio < lo, "buy"),
                               ("ADAPTIVE: sell fly when expensive, buy when cheap", None, None),
                               ("no regime: sell iron fly every week", part.ratio > -1, "sell fly"),
                               ("no regime: buy straddle every week", part.ratio > -1, "buy")):
            x = pd.concat([part.loc[part.ratio > hi, "sell fly"], part.loc[part.ratio < lo, "buy"]]) if sel is None else part.loc[sel, col]
            if len(x) < 3:
                continue
            out.append({"rule": name, "trades": len(x), "win%": (x > 0).mean() * 100, "avg Rs": x.mean(), "total Rs": x.sum(),
                        "worst Rs": x.min(), "t": x.mean() / x.std(ddof=1) * np.sqrt(len(x))})
        print(f"\n{label}")
        print(pd.DataFrame(out).to_string(index=False))

    tab(y1, f"YEAR 1 (thresholds were chosen here)  {y1.index[0].date()} .. {y1.index[-1].date()}")
    tab(y2, f"YEAR 2 = PAST YEAR, HELD-OUT  {y2.index[0].date()} .. {y2.index[-1].date()}")


# ─────────────────────────────────────────────── C. monthly asset rotation ───────────────────────────────────
CASH, FD, COST = 0.06, 0.07, 0.0015


def month_table(px: pd.DataFrame):
    """Month-end signal dates and next-day-close to next-day-close holding returns for each asset."""
    days = px.index
    me = pd.Series(days, index=days).groupby([days.year, days.month]).last().values
    pos = {d: i for i, d in enumerate(days)}
    recs = []
    for j in range(len(me) - 1):
        i_in, i_out = pos[me[j]] + 1, pos[me[j + 1]] + 1
        if i_out >= len(days):
            break
        recs.append((me[j], days[i_out], px.iloc[i_out] / px.iloc[i_in] - 1, (days[i_out] - days[i_in]).days / 365.25))
    return recs


def stats(r: pd.Series, per_year: float = 12) -> dict:
    eq = (1 + r).cumprod()
    yrs = len(r) / per_year
    yearly = (1 + r).groupby(r.index.year).prod() - 1
    return {"CAGR %": (eq.iloc[-1] ** (1 / yrs) - 1) * 100, "vol %": r.std() * np.sqrt(per_year) * 100,
            "worst fall %": (eq / eq.cummax() - 1).min() * 100, "worst year %": yearly.min() * 100,
            "losing years": int((yearly < 0).sum()), "Rs 1 lakh became": eq.iloc[-1] * 1e5}


def run_alloc(px: pd.DataFrame, weight_fn) -> pd.Series:
    """weight_fn(signal_day) -> Series of asset weights (sum <= 1, remainder in cash)."""
    w_prev = pd.Series(0.0, index=px.columns)
    out = {}
    for sig, end, fwd, yrs in month_table(px):
        w = weight_fn(sig)
        if w is None:
            continue
        w = w.reindex(px.columns).fillna(0.0)
        turn = (w - w_prev).abs().sum()
        out[end] = float((w * fwd).sum() + (1 - w.sum()) * CASH * yrs - turn * COST)
        w_prev = w
    return pd.Series(out)


def part_c() -> None:
    print("\n" + "=" * 110 + "\nC. MONTHLY ROTATION BETWEEN NIFTY 50, NEXT 50, GOLD AND CASH (net of 0.15% per side)\n" + "=" * 110)
    raw = pickle.load(open(os.path.join(HERE, "_assets.pkl"), "rb"))
    px = pd.DataFrame({"NIFTY 50": raw["^NSEI"], "Next 50": raw["JUNIORBEES.NS"], "Gold": raw["GOLDBEES.NS"]}).dropna()
    r = px.pct_change()
    r = r.mask(r.abs() > 0.12, 0.0)   # Yahoo bad prints in the ETF series
    px = (1 + r.fillna(0)).cumprod()
    ma10m = px.rolling(210).mean()
    rv20 = r["NIFTY 50"].rolling(20).std() * np.sqrt(252)
    n = px.shape[1]

    def past(sig, months):
        i = px.index.get_loc(sig)
        return None if i < months * 21 else px.iloc[i] / px.iloc[i - months * 21] - 1

    def abs_mom(months):
        def f(sig):
            p = past(sig, months)
            return None if p is None else (p > CASH * months / 12).astype(float) / n
        return f

    def above_ma(sig):
        return None if ma10m.loc[sig].isna().any() else (px.loc[sig] > ma10m.loc[sig]).astype(float) / n

    def strongest(sig):
        p = past(sig, 6)
        if p is None:
            return None
        w = pd.Series(0.0, index=px.columns)
        if p.max() > CASH * 0.5:
            w[p.idxmax()] = 1.0
        return w

    def vol_scaled(sig):
        v = rv20.loc[sig]
        if not np.isfinite(v) or past(sig, 12) is None:
            return None
        return pd.Series({"NIFTY 50": min(1.0, 0.12 / v), "Next 50": 0.0, "Gold": 0.0})

    def fixed(**w):
        return lambda sig: None if past(sig, 12) is None else pd.Series(w).reindex(px.columns).fillna(0.0)

    rules = {
        "ADAPTIVE: hold each asset only if 12m return beats cash": abs_mom(12),
        "ADAPTIVE: same with 6m lookback": abs_mom(6),
        "ADAPTIVE: same with 9m lookback": abs_mom(9),
        "ADAPTIVE: hold each asset only above its 10-month average": above_ma,
        "ADAPTIVE: only the single strongest asset (6m), else cash": strongest,
        "ADAPTIVE: NIFTY scaled down when volatility is high": vol_scaled,
        "static: 1/3 NIFTY, 1/3 Next 50, 1/3 gold (rebalanced)": fixed(**{"NIFTY 50": 1 / 3, "Next 50": 1 / 3, "Gold": 1 / 3}),
        "static: NIFTY 50 buy and hold": fixed(**{"NIFTY 50": 1.0}),
        "static: gold buy and hold": fixed(**{"Gold": 1.0}),
        "static: cash at 6% (no trading)": fixed(),
    }
    res = {k: run_alloc(px, f) for k, f in rules.items()}
    common = res["ADAPTIVE: hold each asset only if 12m return beats cash"].index
    res = {k: v.reindex(common).dropna() for k, v in res.items()}
    print(f"period {common[0].date()} .. {common[-1].date()}  ({len(common)} months).  A 7% FD turns Rs 1 lakh into Rs {1e5*(1+FD)**(len(common)/12):,.0f}.")
    print(pd.DataFrame([{"rule": k, **stats(v)} for k, v in res.items()]).to_string(index=False))

    main = res["ADAPTIVE: hold each asset only if 12m return beats cash"]
    stat3 = res["static: 1/3 NIFTY, 1/3 Next 50, 1/3 gold (rebalanced)"]
    nif = res["static: NIFTY 50 buy and hold"]
    print("\nSplit in two halves (CAGR % / worst fall %):")
    h = len(common) // 2
    for nm, sl in (("first half", slice(0, h)), ("second half", slice(h, None))):
        a, b, c = stats(main.iloc[sl]), stats(stat3.iloc[sl]), stats(nif.iloc[sl])
        print(f"  {nm} {common[sl][0].date()}..{common[sl][-1].date()}: adaptive {a['CAGR %']:.1f} / {a['worst fall %']:.1f}   "
              f"static thirds {b['CAGR %']:.1f} / {b['worst fall %']:.1f}   NIFTY {c['CAGR %']:.1f} / {c['worst fall %']:.1f}")
    yr = pd.DataFrame({"adaptive 12m": (1 + main).groupby(main.index.year).prod() - 1,
                       "static thirds": (1 + stat3).groupby(stat3.index.year).prod() - 1,
                       "NIFTY": (1 + nif).groupby(nif.index.year).prod() - 1}) * 100
    print("\nCalendar years, % (last row is the partial current year):")
    print(yr.round(1).T.to_string())
    last12 = {k: ((1 + v.iloc[-12:]).prod() - 1) * 100 for k, v in res.items()}
    print("\nPast 12 months, %:  " + ";  ".join(f"{k.split(':')[1].strip()[:34]} {v:+.1f}" for k, v in last12.items()))
    ex = main - stat3
    print(f"\nadaptive minus static-thirds: {ex.mean()*1200:+.1f}%/yr, t = {ex.mean()/ex.std(ddof=1)*np.sqrt(len(ex)):+.2f}   "
          f"(is the switching itself adding return, or just the diversification?)")
    pickle.dump(res, open(os.path.join(HERE, "_regime_c.pkl"), "wb"))


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "abc"
    if "a" in which:
        part_a()
    if "b" in which:
        part_b()
    if "c" in which:
        part_c()
