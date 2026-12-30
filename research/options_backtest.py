"""NIFTY weekly-option strategies on real NSE daily prices (run research/options_data.py first).

Fixed before running; every strategy is printed, nothing is dropped:

  Held to expiry (enter at the close of each weekly expiry day into the NEXT weekly expiry, settle at intrinsic):
    W1 short ATM straddle                      (unlimited risk)
    W2 iron fly: W1 + long wings at +/- the straddle price        (defined risk)
    W3 iron condor: short strikes ~1 straddle-price OTM, wings 300 points further   (defined risk)
    W4 long ATM straddle                        (the buyer's side of W1)
    W5 trend buy: long ATM call if NIFTY closed above its 20-day average, else long ATM put
    W6 trend credit spread: above the 20-day average sell a put spread, below it a call spread
       (short strike ~1% OTM, long strike 200 points further)   (defined risk, smallest capital)
  Intraday (nearest expiry, enter at the day's opening price, exit at the day's closing price):
    D1 short ATM straddle open -> close
    D2 same, each leg stopped out at 30% above its entry price (uses the leg's daily high)
    D3 long ATM straddle open -> close
    D4 expiry-day only: short ATM straddle open -> close

Costs per leg per transaction: Rs 20 brokerage, exchange 0.03553% of premium, SEBI 0.0001%, GST 18% on those,
STT 0.15% of premium on sells (and on the intrinsic value of long options settled in the money),
stamp 0.003% on buys, plus slippage of max(Rs 0.25, 0.5% of premium) per unit. Legs that expire need no exit order.

Limits of this test: daily bars only. "Open" is the first traded price of each contract, which for a multi-leg
position is not a simultaneous fill; stops are assumed to fill at the stop price plus slippage.

Usage: python research/options_backtest.py
"""
from __future__ import annotations

import os
import pickle

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
FD = 0.07
STT_SELL, EXCH, SEBI, GST, STAMP, BROK = 0.0015, 0.0003553, 0.000001, 0.18, 0.00003, 20.0

raw = pickle.load(open(os.path.join(HERE, "_nifty_opt.pkl"), "rb"))
opt = raw[raw.FinInstrmTp == "IDO"].copy()
DAYS = sorted(opt.TradDt.unique())
SPOT = opt.groupby("TradDt").UndrlygPric.first()
LOT = opt.groupby("TradDt").NewBrdLotQty.agg(lambda s: int(s.mode().iloc[0]))
CHAIN = {d: g.set_index(["XpryDt", "StrkPric", "OptnTp"]).sort_index() for d, g in opt.groupby("TradDt")}
EXPIRIES = sorted(opt.XpryDt.unique())
MA20 = SPOT.rolling(20).mean()


def slip(p: float) -> float:
    return max(0.25, 0.005 * p)


def leg_cost(price: float, qty: int, sell: bool, order: bool = True) -> float:
    """Rupee cost of one transaction in one leg (order=False -> settled at expiry, no order placed)."""
    turn = price * qty
    brok = BROK if order else 0.0
    exch = turn * EXCH
    c = brok + exch + turn * SEBI + (brok + exch) * GST
    c += turn * STT_SELL if sell else turn * STAMP
    if order:
        c += slip(price) * qty
    return c


def px(day, exp, strike, typ, col="ClsPric"):
    try:
        v = float(CHAIN[day].at[(exp, float(strike), typ), col])
    except KeyError:
        return np.nan
    return v if v > 0 else np.nan


def strikes(day, exp):
    return np.array(sorted(set(CHAIN[day].loc[exp].index.get_level_values(0))))


def nearest(arr, x):
    return float(arr[np.abs(arr - x).argmin()])


def atm_by_parity(day, exp, col):
    """ATM = strike where call and put prices are closest (works for the open, where spot is not in the file)."""
    ch = CHAIN[day].loc[exp]
    w = ch[col].unstack()
    w = w[(w.CE > 0) & (w.PE > 0)] if {"CE", "PE"} <= set(w.columns) else w.iloc[0:0]
    near = w[np.abs(w.index - SPOT[day]) <= 600]
    if near.empty:
        return np.nan
    return float((near.CE - near.PE).abs().idxmin())


def settle(strike, typ, spot):
    return max(0.0, spot - strike) if typ == "CE" else max(0.0, strike - spot)


def run_expiry_trade(entry_day, exp, legs):
    """legs: list of (strike, type, +1 long / -1 short). Enter at entry_day close, settle at expiry. Rupees per lot."""
    lot = int(LOT[entry_day])
    spot_exp = float(SPOT[exp])
    pnl, cost = 0.0, 0.0
    for k, typ, side in legs:
        p0 = px(entry_day, exp, k, typ)
        if not np.isfinite(p0):
            return None
        p1 = settle(k, typ, spot_exp)
        pnl += side * (p1 - p0) * lot
        cost += leg_cost(p0, lot, sell=(side < 0))
        if p1 > 0:  # in the money at expiry: cash settled, STT on intrinsic for the long side
            cost += leg_cost(p1, lot, sell=(side > 0), order=False) if side > 0 else p1 * lot * (EXCH + SEBI)
    return pnl - cost, pnl


def weekly():
    out = {k: [] for k in ("W1 short ATM straddle (to expiry)", "W2 iron fly (defined risk)", "W3 iron condor (defined risk)",
                           "W4 long ATM straddle (to expiry)", "W5 trend buy: ATM call/put by 20-day avg",
                           "W6 trend credit spread (defined risk)")}
    risk = {k: [] for k in out}
    exps = [e for e in EXPIRIES if e in SPOT.index]
    for i in range(len(exps) - 1):
        d0, e = exps[i], exps[i + 1]
        if (e - d0).days > 9 or e not in CHAIN or e not in CHAIN[d0].index.get_level_values(0):
            continue  # keep to the weekly cycle
        ks = strikes(d0, e)
        s = float(SPOT[d0])
        atm = nearest(ks, s)
        ce, pe = px(d0, e, atm, "CE"), px(d0, e, atm, "PE")
        if not (np.isfinite(ce) and np.isfinite(pe)):
            continue
        strad = ce + pe
        lot = int(LOT[d0])
        up, dn = nearest(ks, atm + strad), nearest(ks, atm - strad)

        def add(name, legs, max_loss):
            r = run_expiry_trade(d0, e, legs)
            if r is not None:
                out[name].append((e, r[0], r[1]))
                risk[name].append(max_loss)

        add("W1 short ATM straddle (to expiry)", [(atm, "CE", -1), (atm, "PE", -1)], np.nan)
        add("W2 iron fly (defined risk)", [(atm, "CE", -1), (atm, "PE", -1), (up, "CE", 1), (dn, "PE", 1)], max(up - atm, atm - dn) * lot)
        add("W3 iron condor (defined risk)", [(up, "CE", -1), (dn, "PE", -1), (nearest(ks, up + 300), "CE", 1), (nearest(ks, dn - 300), "PE", 1)], 300 * lot)
        add("W4 long ATM straddle (to expiry)", [(atm, "CE", 1), (atm, "PE", 1)], strad * lot)
        if np.isfinite(MA20.get(d0, np.nan)):
            bull = s > MA20[d0]
            add("W5 trend buy: ATM call/put by 20-day avg", [(atm, "CE" if bull else "PE", 1)], (ce if bull else pe) * lot)
            if bull:
                k1 = nearest(ks, s * 0.99)
                add("W6 trend credit spread (defined risk)", [(k1, "PE", -1), (nearest(ks, k1 - 200), "PE", 1)], 200 * lot)
            else:
                k1 = nearest(ks, s * 1.01)
                add("W6 trend credit spread (defined risk)", [(k1, "CE", -1), (nearest(ks, k1 + 200), "CE", 1)], 200 * lot)
    return out, risk


def intraday():
    names = ("D1 short ATM straddle open->close (daily)", "D2 same with 30% stop per leg", "D3 long ATM straddle open->close (daily)",
             "D4 expiry-day short straddle open->close")
    out = {k: [] for k in names}
    for d in DAYS:
        exp = min(e for e in EXPIRIES if e >= d)
        if exp not in CHAIN[d].index.get_level_values(0):
            continue
        atm = atm_by_parity(d, exp, "OpnPric")
        if not np.isfinite(atm):
            continue
        lot = int(LOT[d])
        legs = [(typ, px(d, exp, atm, typ, "OpnPric"), px(d, exp, atm, typ, "ClsPric"), px(d, exp, atm, typ, "HghPric")) for typ in ("CE", "PE")]
        if any(not np.isfinite(v) for leg in legs for v in leg[1:]):
            continue
        cost = sum(leg_cost(o, lot, True) + leg_cost(c, lot, False) for _, o, c, _ in legs)
        cost_long = sum(leg_cost(o, lot, False) + leg_cost(c, lot, True) for _, o, c, _ in legs)
        g = sum((o - c) * lot for _, o, c, _ in legs)
        out[names[0]].append((d, g - cost, g))
        out[names[2]].append((d, -g - cost_long, -g))
        if d == exp:
            out[names[3]].append((d, g - cost, g))
        g2, c2 = 0.0, 0.0
        for _, o, c, h in legs:
            stop = o * 1.30
            exit_px = stop if h >= stop else c
            g2 += (o - exit_px) * lot
            c2 += leg_cost(o, lot, True) + leg_cost(exit_px, lot, False)
        out[names[1]].append((d, g2 - c2, g2))
    return out


def summarise(name, trades, capital, since=None):
    df = pd.DataFrame(trades, columns=["d", "net", "gross"]).set_index("d").sort_index()
    if since is not None:
        df = df[df.index >= since]
    if len(df) < 5:
        return None
    yrs = max((df.index[-1] - df.index[0]).days / 365.25, 0.25)
    eq = df.net.cumsum()
    dd = (eq - eq.cummax()).min()
    t = df.net.mean() / df.net.std(ddof=1) * np.sqrt(len(df))
    ann = df.net.sum() / yrs
    return {"strategy": name, "trades": len(df), "win%": (df.net > 0).mean() * 100, "avg Rs": df.net.mean(), "worst Rs": df.net.min(),
            "net Rs/yr": ann, "max drawdown Rs": dd, "capital Rs": capital, "return %/yr": ann / capital * 100,
            "drawdown % of capital": dd / capital * 100, "t-stat": t, "costs % of gross": (df.gross.sum() - df.net.sum()) / max(abs(df.gross.sum()), 1) * 100}


if __name__ == "__main__":
    wk, risk = weekly()
    dy = intraday()
    lot_now = int(LOT.iloc[-1])
    spot_now = float(SPOT.iloc[-1])
    naked_margin = 0.16 * spot_now * lot_now  # rough SPAN + exposure for a short straddle, plus a buffer
    caps = {}
    for k in wk:
        r = np.array(risk[k], dtype=float)
        caps[k] = 1.3 * naked_margin if not np.isfinite(r).any() else 1.25 * np.nanmax(r)
    caps["W4 long ATM straddle (to expiry)"] = caps["W5 trend buy: ATM call/put by 20-day avg"] = 50_000.0
    for k in dy:
        caps[k] = 50_000.0 if k.startswith("D3") else 1.3 * naked_margin
    pd.set_option("display.width", 260, "display.float_format", lambda v: f"{v:,.1f}")
    print(f"data {DAYS[0].date()} .. {DAYS[-1].date()} ({len(DAYS)} sessions), NIFTY {spot_now:,.0f}, lot {lot_now}, 1 lot notional Rs {spot_now*lot_now:,.0f}")
    print(f"assumed capital for a naked short straddle: Rs {1.3*naked_margin:,.0f} (margin + 30% buffer)\n")
    one_year_ago = DAYS[-1] - pd.Timedelta(days=365)
    for label, since in (("PAST 1 YEAR", one_year_ago), ("FULL 2 YEARS", None)):
        rows = [summarise(k, v, caps[k], since) for k, v in {**wk, **dy}.items()]
        print(f"=== {label}, 1 lot, net of all costs.  FD benchmark = {FD*100:.0f}%/yr ===")
        print(pd.DataFrame([r for r in rows if r]).to_string(index=False))
        print()
    pickle.dump({"weekly": wk, "intraday": dy, "caps": caps}, open(os.path.join(HERE, "_opt_results.pkl"), "wb"))
