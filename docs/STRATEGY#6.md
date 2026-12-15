# Strategy #6 — Overbought Zone (OVERBOUGHT_ZONE_CE_V1)

CE-only, 3-minute NIFTY options-buying strategy. Code: `src/strategies/overbought_zone_ce.py`
(extends `MomentumBreakoutCEStrategy`). All values live in `config/settings.yml` → `portfolio.strategies[strategy_6]`.
**Status: `enabled: false`** (3m, Supertrend factor 2.0, 15% option stop-loss). It was re-enabled briefly to compare it against the portfolio with Strategy #7; that comparison is at the end, and you switched it off again.

## Indicators
| Indicator | Setting |
|---|---|
| Supertrend | ATR 10, factor 2.0 |
| RSI | 14 |
| CCI | 20 (hlc3) |
| Williams %R | 14 |
| Pivot points | Daily, Traditional (R1) |
| Bollinger Bands | 20, 3.0 |

## Entry (CE, all required, candle opens 09:15 – before 14:45, one trade/day)
1. Close above Supertrend (green / bull trend)
2. RSI(14) > 78
3. CCI(20) > 280
4. Williams %R(14) > -15
5. Close > Pivot R1
6. Close > upper Bollinger Band

## Exit
1. Close below Supertrend (red / bear trend) — "ST Flip Exit"
2. Hard EOD exit at 15:20

3. Option stop-loss: premium falls 15% below entry (fixed, no trailing) — "Stop Loss (-15%)"

## Backtest A: 3m vs 5m (2021-01-01 to 2026-12-11, Supertrend (10, 2), fixed 1 lot, charges + 0.5%/side slippage included)
| | 3m | **5m — live** |
|---|---|---|
| Trades | 136 | 107 |
| Win rate | 49.3% | 44.9% |
| Gross P&L | ₹49,026 | ₹26,359 |
| Charges + slippage | ₹26,763 | ₹20,666 |
| **Net P&L** | **+₹22,263** | **+₹5,694** |
| Max drawdown | 10.98% | 19.31% |
| EOD 15:20 exits (net) | 5 (+₹28,215) | 8 (+₹39,553) |
| ST-flip exits (net) | 131 (-₹5,952) | 99 (-₹33,859) |

Net P&L by year (₹), 3m / 5m: 2021 -8,359 / -12,369; 2022 +30,541 / +13,870; 2023 +11,319 / +3,234;
2024 -6,070 / -8,886; 2025 -4,940 / +12,090; 2026 -227 / -2,246.

5m is worse: fewer, lower-quality signals, so costs eat 78% of gross (vs 55%) and drawdown rises. Only 2025 favours 5m.

Earlier test, 3m with Supertrend (10, 3): net +₹13,546, drawdown 19.70% — also worse than (10, 2).
Reports: `data/portfolio_backtest_report_s6_from2020.html` (3m), `..._s6_5m_from2020.html` (5m), `..._s6_st3_from2020.html` (3m, ST 10,3).

## Backtest B: 15% option stop-loss (3m, Supertrend (10, 2), same period and costs)
| | No SL | **15% SL — live** |
|---|---|---|
| Trades | 136 | 136 |
| Win rate | 49.3% | 47.8% |
| Gross P&L | ₹49,026 | ₹52,004 |
| Charges + slippage | ₹26,763 | ₹26,783 |
| **Net P&L** | **+₹22,263** | **+₹25,221** |
| Max drawdown | 10.98% | 10.10% |
| Worst trade | -₹4,822 | -₹2,478 |
| Stop-loss exits | 0 | 30 (-₹57,714) |
| ST-flip exits | 131 (-₹5,952) | 101 (+₹54,719) |
| EOD 15:20 exits | 5 (+₹28,215) | 5 (+₹28,215) |

Net P&L by year (₹), no SL / 15% SL: 2021 -8,359 / -8,724; 2022 +30,541 / +29,437; 2023 +11,319 / +13,134;
2024 -6,070 / -5,028; 2025 -4,940 / -5,901; 2026 -227 / +2,303.

The stop cuts the worst loss roughly in half and adds ₹2,958 net with slightly lower drawdown; yearly results barely move.
Caveat: the backtest has no option prices. The SL level is estimated from spot high/low with an approximate delta
(`run_portfolio_backtest.py`), so SL fills are approximate. Report: `data/portfolio_backtest_report_s6_sl15_from2020.html`.

## Backtest C: portfolio with vs without Strategy #6
Shared wallet, fixed 1 lot, 2021-01-01 to 2026-12-11, charges + slippage included (strategies #1, #2, #4, #5 as enabled in `settings.yml`).

| | Without #6 | With #6 |
|---|---|---|
| Trades | 1,289 | 1,425 |
| Win rate | 44.7% | 45.0% |
| Gross P&L | ₹6,52,843 | ₹7,04,847 |
| Charges + slippage | ₹2,61,307 | ₹2,88,090 |
| **Net P&L** | **+₹3,91,536** | **+₹4,16,757** |
| Max drawdown | 38.67% (₹37,937) | 44.95% (₹44,099) |
| Max concurrent positions | 4 | 5 |

Net P&L by year (₹), without / with: 2021 -7,594 / -16,318; 2022 38,531 / 67,968; 2023 62,120 / 75,254;
2024 1,26,494 / 1,21,466; 2025 50,781 / 44,880; 2026 1,21,204 / 1,23,507.
Reports: `data/portfolio_backtest_report_pf_no_s6_sw_from2020.html`, `..._pf_with_s6_sw_from2020.html`.

## Decision: disabled
Strategy #6 is left disabled in the portfolio. Reasons (Backtest C and earlier runs):
- Adds only ₹25,221 net over ~6 years, about 6% of portfolio profit.
- Portfolio max drawdown rises from 38.67% to 44.95%; 2021 loss more than doubles (-₹7,594 to -₹16,318). It is not a diversifier.
- Standalone profit depends on 5 trades held to EOD (+₹28,215); everything else nets about zero. Not a robust edge.
- Every variant tried (ST factor 3, 5m timeframe) was worse; 3m / ST(10,2) / 15% SL is the best found.
Re-enable only after new evidence (e.g. out-of-sample data or a filter that fixes the 2021 and 2024-25 losses).

## Re-test: portfolio comparison with Strategy #7 (Sensex, delta 0.50)

Shared wallet, fixed 1 lot, 2020-01-01 to 2026-12-11, ₹1,00,000 start, net of charges and 0.5% slippage per side. Strategies 1, 2, 3, 4, 5 and 7 (#7 Sensex at delta 0.50) with and without #6:

| | Without #6 | With #6 |
|---|---|---|
| Trades | 1,964 | 2,141 |
| Net P&L | +₹6,11,382 | +₹6,27,720 |
| Max drawdown | 22.76% (Feb 2021) | 30.42% (Jun 2021) |
| Max concurrent positions | 5 | 6 |

Strategy #6 alone: 177 trades, 43.5% win rate, +₹16,338 net (costs ₹31,979), worst trade -₹2,478. Its P&L by exit: 5 EOD-held trades +₹28,215, 124 Supertrend-flip exits +₹63,602, 48 stop-outs (-15%) -₹75,479. By year: 2020 -₹8,883, 2021 -₹8,724, 2022 +₹29,437, 2023 +₹13,134, 2024 -₹5,028, 2025 -₹5,901, 2026 +₹2,303. Effect on the portfolio by year: 2020 -₹8,883, 2021 -₹8,724, 2022 +₹29,437, 2023 +₹13,134, 2024 -₹5,028, 2025 -₹5,901, 2026 +₹2,303.

It adds 2.7% to portfolio profit but raises the maximum drawdown by 7.7 points, and four of seven years lose money. The earlier conclusion still holds.

**Decision: disabled again.**
