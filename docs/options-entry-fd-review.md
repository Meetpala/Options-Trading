**Historical estimates superseded by the [corrected trading decision](trading-decision.md).**

# APEX-3 entry review on ₹15,000

**Decision — keep the current rules in paper mode.** The one-year benchmark requires more than ₹1,050 net (7%). The available stock data cover 27 October 2025 through 26 October 2026, 247 sessions. The later 82 sessions begin 30 June 2026. This split shows stability within an already researched year. It is not an independent forward test.

## Option affordability

For each of the nine equity trades in [the annual audit](../one_year_conservative_audit.json), use the recorded equity entry price as a spot proxy. Match calls for longs and puts for shorts, using the resolver’s ITM-first ordering, three strikes per eligible expiry, at least three calendar days left, and next expiry also considered when six or fewer days remain. From the NSE daily derivatives files, take each traded candidate’s daily low and historical lot size. Apply the engine’s 35% premium trigger, 3% limit buffer, ₹0.05 ticks and current [Zerodha option charges](https://zerodha.com/charges/). The table shows the lowest estimated risk per signal among the 33 candidates. Links download NSE daily ZIP files.

| Date | Symbol | Option | Strike | Daily low | Lot | Estimated loss at SL limit with fees |
|---|---|---|---:|---:|---:|---:|
| [2025-11-04](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20251104_F_0000.csv.zip) | JSWSTEEL | PE | 1190 | 19.65 | 675 | 4,996.68 |
| [2025-12-31](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20251231_F_0000.csv.zip) | HDFCLIFE | CE | 750 | 15.95 | 1100 | 6,621.23 |
| [2025-12-31](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20251231_F_0000.csv.zip) | HEROMOTOCO | CE | 5750 | 119.85 | 150 | 6,722.06 |
| [2026-03-25](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20260325_F_0000.csv.zip) | BHARTIARTL | CE | 1820 | 14.00 | 475 | 2,528.22 |
| [2026-07-27](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20260727_F_0000.csv.zip) | HEROMOTOCO | CE | 5000 | 205.00 | 150 | 11,460.78 |
| [2026-07-27](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20260727_F_0000.csv.zip) | EICHERMOT | CE | 7700 | 190.00 | 100 | 7,103.76 |
| [2026-09-07](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20260907_F_0000.csv.zip) | TRENT | PE | 2850 | 62.65 | 225 | 5,290.60 |
| [2026-09-23](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20260923_F_0000.csv.zip) | HINDALCO | CE | 980 | 9.60 | 700 | 2,578.29 |
| [2026-10-09](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20261009_F_0000.csv.zip) | BAJAJFINSV | CE | 1720 | 35.85 | 300 | 4,040.06 |

Daily lows are deliberately optimistic and can occur after the signal. They cannot be used to place trades. No historical intraday option order books were available to establish actionable bids, asks, depth, or actual exit fills. Stop-limit orders may fail to fill. This screen tests affordability only. It does not establish annual option returns.

## Equity entry sensitivity

Only one setting group changes per row. Non-core thresholds are aligned with the live configuration (2.2× volume and 0.72 close strength). The unadjusted replay uses 2.5× and 0.75 and produced the same baseline. The 15-symbol equity replay uses next-bar entries, a 2R target and its existing fee model. The stress column subtracts an additional 0.10% of entry and exit turnover on each respective leg, keeping fills and quantity fixed. This is a sensitivity calculation, not a forecast.

| Entry setting | Trades | First 165 net ₹ | Last 82 net ₹ | Full year net ₹ | ROI | Stressed net ₹ |
|---|---:|---:|---:|---:|---:|---:|
| Current | 9 | 222.63 | 440.76 | 663.39 | 4.42% | 416.94 |
| Volume 1.8× / 2.0× | 12 | 299.11 | 437.21 | 736.32 | 4.91% | 408.74 |
| Volume 2.2× / 2.5× | 6 | 97.99 | 280.10 | 378.09 | 2.52% | 226.45 |
| Minimum ATR 0.20% | 24 | -17.65 | 431.97 | 414.32 | 2.76% | -266.52 |
| Range consumed up to 65% | 12 | 100.69 | 554.28 | 654.97 | 4.37% | 311.08 |
| Maximum stop width 1.00% | 11 | 226.55 | 388.24 | 614.79 | 4.10% | 318.31 |
| Minimum stop width 0.40% | 9 | 222.63 | 440.76 | 663.39 | 4.42% | 416.94 |
| Close strength 0.65 / 0.70 | 9 | 222.63 | 440.76 | 663.39 | 4.42% | 416.94 |
| Breakout cushion 0.10 ATR | 9 | 222.63 | 440.76 | 663.39 | 4.42% | 416.94 |
| ADX minimum 20 | 9 | 222.63 | 440.76 | 663.39 | 4.42% | 416.94 |

The current seven long trades earned ₹353.10 and two shorts earned ₹310.29. Lower volume increased short profits to ₹386.77 on four trades while long profits fell to ₹349.55 on eight. The extra ₹72.93 for the year disappears under the added execution cost. Lowering the ATR floor produced a ₹306.24 loss on longs despite ₹720.56 of short gains. These samples cannot establish a reliable stock ranking or a separate rule for bearish days.

The annual equity simulator uses a fixed spread input for eligibility and a ₹0.05 entry adjustment. It does not simulate the live option trailing stop or account for premium decay. Before reconsidering live execution, require an attainable whole lot within ₹120 risk and a year of timestamped contract-level replay above 7% net after fees, slippage and operating costs, with confirmation on unseen sessions.
