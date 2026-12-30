"""Screen the best replay's signals using optimistic NSE daily lows, never as fills."""
import io
import json
import zipfile
from datetime import date
from pathlib import Path

import pandas as pd
import requests

from apex3.config import load_config
from apex3.strategy.options_resolver import OptionContractSpec, estimate_option_stop_risk
from research.options_data import URL, HDR, KEEP


def screen(trade, cfg):
    day = date.fromisoformat(trade["date"])
    url = URL.format(d=day.strftime("%Y%m%d"))
    response = requests.get(url, headers=HDR, timeout=20)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        frame = pd.read_csv(archive.open(archive.namelist()[0]), usecols=KEEP)
    symbol = trade["symbol"]
    kind = "CE" if trade["side"] == "BUY" else "PE"
    frame = frame[(frame.TckrSymb == symbol) & (frame.OptnTp == kind)].copy()
    frame["expiry"] = pd.to_datetime(frame.XpryDt).dt.date
    dates = sorted(d for d in frame.expiry.unique() if (d - day).days >= 3)
    spot = trade["entry_price"]

    def rank(row):
        otm = row.StrkPric > spot if kind == "CE" else row.StrkPric < spot
        return otm, abs(row.StrkPric - spot)

    candidates = []
    for expiry in dates[:2 if dates and (dates[0] - day).days <= 6 else 1]:
        rows = frame[frame.expiry == expiry].itertuples()
        for row in sorted(rows, key=rank)[:3]:
            if not (row.LwPric > 0 and row.TtlTradgVol > 0 and row.NewBrdLotQty > 0):
                continue
            lot = int(row.NewBrdLotQty)
            spec = OptionContractSpec(symbol, expiry, row.StrkPric, kind, lot)
            risk = estimate_option_stop_risk(row.LwPric, lot, spec, cfg.options, cfg.costs)
            candidates.append(dict(expiry=str(expiry), strike=row.StrkPric, low=row.LwPric,
                                   lot=lot, estimated_risk=risk))
    if not candidates:
        raise ValueError(f"No traded candidates for {symbol} on {day}")
    return dict(day=str(day), symbol=symbol, kind=kind, source=url, candidates=candidates)


if __name__ == "__main__":
    config = load_config()
    replay = json.loads(Path("docs/entry-validation.json").read_text(encoding="utf8"))
    trades = replay["results"]["volume_1.8_2.0_trail"]["trades"]
    signals = [screen(trade, config) for trade in trades]
    Path("docs/option-affordability.json").write_text(
        json.dumps(signals, indent=2, allow_nan=False), encoding="utf8"
    )
    risks = [c["estimated_risk"] for s in signals for c in s["candidates"]]
    print(len(risks), "contracts, minimum estimated risk INR", min(risks))

