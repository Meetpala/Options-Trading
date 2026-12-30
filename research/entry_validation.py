"""Run from the project root with python -m research.entry_validation. No broker access."""
from copy import deepcopy
from datetime import time
from collections import defaultdict
import json
from pathlib import Path

from backtest_3months import load_preparsed_data, run_fast_backtest
from apex3.config import load_config
from apex3.strategy.engine import build_active_radar


def main():
    config = load_config()
    symbols = build_active_radar(config.raw_dict)
    data = load_preparsed_data(["NSEI", *symbols])
    days = sorted(set(data["NSEI"]["df"]["Datetime"].dt.date))
    split = days[2 * len(days) // 3].isoformat()
    cases = {
        "baseline": {},
        "trail_1R": dict(trail_enabled=True),
        "trail_1.5R": dict(trail_enabled=True, trail_activation_r=1.5),
        "fresh_signals_from_0950": dict(entry_start_time=time(9, 50)),
        "stop_entries_1130": dict(entry_cutoff_time=time(11, 30)),
        "exit_1400": dict(flatten_time=time(14)),
        "volume_1.8_2.0": {},
        "volume_1.8_2.0_trail": dict(trail_enabled=True),
        "wider_fills_10bps": dict(execution_spread_bps=10),
    }
    output = dict(instrument="cash equity proxy only", start=str(days[0]), end=str(days[-1]),
                  split=split, sessions=len(days), options_verified=False, live_approved=False,
                  benchmark_pct=config.fd_benchmark_annual_pct, results={})
    for name, args in cases.items():
        cfg = deepcopy(config)
        if name.startswith("volume"):
            cfg.raw_dict["signal_gates"].update(min_volume_surge_ratio=1.8, probation_volume_surge_ratio=2.0)
        replay = run_fast_backtest(data, symbols, replay_config=cfg, session_dates=days, **args)
        trades = replay["trades"]
        groups = defaultdict(list)
        for t in trades:
            for key in (t["side"], t["symbol"], "early" if t["date"] < split else "late", t["exit_reason"]):
                groups[key].append(t["net_pnl"])
        summary = {k: replay[k] for k in ("total_trades", "net_pnl", "total_charges", "profit_pct")}
        summary["breakdown"] = {k: [len(v), round(sum(v), 2)] for k, v in groups.items()}
        summary["trades"] = trades
        output["results"][name] = summary
        print(name, len(trades), replay["net_pnl"], replay["profit_pct"], summary["breakdown"].get("late"), flush=True)
    Path("docs/entry-validation.json").write_text(json.dumps(output, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()
