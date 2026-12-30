# Stock options decision on ₹15,000

**Paper only.** The project requires a one-year net return above 7% (₹1,050). The available 247 sessions run from 27 October 2025 to 26 October 2026. This is a historical window with a reused sample, and the data end before the latest trading session. The [annual replay](corrected-1year.json) and [57-session replay](corrected-3months.json) model cash equity. They cannot establish option returns.

## Entry and exit tests

The [nine cases](entry-validation.json) use completed bars, adverse spread and tick rounding, and trading charges. The 4 basis point input is a modeled spread. Actual fill quality, downtime and cloud expense remain unmeasured.

| Equity replay | Net ₹ | Return |
|---|---:|---:|
| Current gates, no continuous equity trail | 399.01 | 2.66% |
| Spot trail from 1R | 483.58 | 3.22% |
| Spot trail from 1.5R | 476.84 | 3.18% |
| Fresh signals from 09:50 IST | 399.01 | 2.66% |
| Stop entries at 11:30 | 314.16 | 2.09% |
| Flatten at 14:00 | 404.88 | 2.70% |
| Volume gates at 1.8× and 2.0× | 462.90 | 3.09% |
| Lower volume gates plus 1R trail | 613.10 | 4.09% |
| Baseline with 10 basis point spread | 273.52 | 1.82% |

Options already use a spot trail from 1R with 1.5 ATR distance and 0.2R minimum lock. Keep 2.0× and 2.2× volume gates pending stronger evidence. The best case made ₹319.51 in the first 164 sessions and ₹293.59 in the remaining 83. Its eight longs earned ₹311.71 and four shorts ₹301.39. These are signal directions, not independently classified market regimes. The [51-stock trial](radar-4bps.json) using standard volume gates and a 1R trail lost ₹1,122.22. Its [wider spread trial](radar-10bps.json) lost ₹1,016.28 with fewer fills. No stock qualifies for live selection.

## One-lot feasibility

Run `python -m research.entry_validation` then `python -m research.option_affordability` from the project root. The [NSE screen](option-affordability.json) links each source file. It checks up to three ITM-first strikes per eligible expiry for each of 12 signals using the equity fill as a spot proxy. The screen uses daily lows to give premiums an optimistic starting point. Those lows are unavailable for signal selection in real time. The 35% crash stop, 3% limit buffer, lot sizes and estimated fees give minimum modeled loss of ₹2,528.22 across 42 candidates against ₹120 allowed. A stop-limit can remain unfilled. Never assume this modeled loss is a guaranteed maximum.

## Conditions for reassessment

Require intraday expired-contract bid, ask, volume, depth and lot history with timestamped spot data. Replay whole-lot premium fills, unfilled orders, gaps and partial executions on independent dates. Include fees, slippage and hosting. Require a net result above the benchmark, controlled drawdowns, verified broker reconciliation and a paper run through market close. A health response alone cannot verify any of these. The annual audit is a separate decision check and does not prevent a manual live launch.
