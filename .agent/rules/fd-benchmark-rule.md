---
trigger: always_on
---

# APEX-3 Core Strategy Change Governance: 1-Year FD Benchmark Rule

1. **Do NOT change core trading logic** (`apex3/strategy/signal.py`, `apex3/strategy/regime.py`, `apex3/strategy/trail.py`, core entry/exit logic in `apex3/strategy/engine.py`, or core signal/gate thresholds in `apex3/config.yaml`) **unless** the proposed change strictly **beats the 1-Year Fixed Deposit (FD) return benchmark (`>= 7.00%` annualized net ROI)** across at least the past 1 year of backtested data (`backtest_1year.py`), net of all Zerodha brokerage and statutory charges.
2. Any core trading logic change must be verified with:
   - `.venv\Scripts\python.exe backtest_1year.py --enforce-fd-gate` (`beats_fd_1y == True`, `profit_pct > 7.0`)
   - `.venv\Scripts\python.exe backtest_3months.py` (`[PASS]`)
   - `.venv\Scripts\python.exe -m pytest apex3/tests -q` (all tests pass)
3. Operational/safety infrastructure hardening (broker reconciliation, margin isolation, compliance guards, logging, health checks) is permitted without altering core signal edge, provided all tests and benchmarks remain green.
