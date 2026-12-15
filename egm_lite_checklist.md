# EGM Lite checklist — Strategy #8 `SENSEX_NARROW_CPR_CE_V1`

Spec: [docs/STRATEGY#8.md](docs/STRATEGY%238.md). User decisions (chat, 2026-12-15): name `SENSEX_NARROW_CPR_CE_V1`; backtest all three stop variants and let the user pick; 14:45 cutoff, 1 trade/day, no expiry-day roll; proceed and **enable** the strategy.

**Review baseline:** commit `ab20003`, working tree clean except the new untracked `docs/STRATEGY#8.md`.

- [x] [src/strategies/momentum_breakout_ce.py](src/strategies/momentum_breakout_ce.py): optional params `cpr_narrow_threshold` (block if width > threshold or unknown), `rsi_max` (block if RSI ≥ max), `williams_r_length` + `williams_r_threshold` (compute %R in `compute_indicators`; block if ≤ threshold or unknown). All off by default so #4, #5 and #7 are unchanged.
- [x] [src/strategies/registry.py](src/strategies/registry.py): register `strategy_8` / `SENSEX_NARROW_CPR_CE_V1`.
- [x] [config/settings.yml](config/settings.yml): `strategy_8` entry (SENSEX, 5m, RSI 68/80, W%R 14/-10, CPR ≤ 0.2, ST 10/1.5, BB 20/2.5, 09:15 start, 14:45 cutoff, 15:20 EOD, no roll). Stop rule and strike from the backtest. `enabled: true` per the user's instruction.
- [x] [scripts/run_sensex_backtest.py](scripts/run_sensex_backtest.py): `--strategy` (default `strategy_7`), compute and pass Williams %R, `--tsl TRIGGER,MOVE` override.
- [x] `tests/test_sensex_narrow_cpr_strategy.py`: boundary tests for each filter, plus a check that #7 is unaffected.
- [x] Run the full test suite.
- [x] Backtests: 3 stop variants; delta sweep 0.30–0.90 plus ₹500 (choose on 2020–2023, confirm on 2024–2026; IV 11%, 14% and 18%); overlap with #7; shared-wallet portfolio with and without #8.
- [x] Docs: STRATEGY#8.md results, README.md, AGENTS.md §1, §2, §4 and §5 (improvements.md does not track strategies, so it was not changed).

**Deferred / risks**
- `[⏳ ACK]` Option prices are Black-Scholes at a constant IV; there is no historical Sensex option data.
- Verified by `test_strategies_7_and_8_sharing_one_sensex_contract_restore_and_sell_own_qty`: #7 and #8 can hold the same BFO contract at once (each with its own order tag; broker sync is off in multi-strategy mode). Crash recovery matches by symbol, so check this on the first live days with `LIVE_ORDER_PLACEMENT=false`.
- Exclusion: CPR moderate/wide values are not used by the rules (agreed in the spec).

---
### 🔍 Assumption Lifecycle Legend:
- `[⚠️ UNVERIFIED]`: Siloed external contract. Requires indisputable evidence to verify.
- `[⏳ ACK]`: Acknowledged assumption. Factual evidence unavailable; risk accepted and opaque-box empirical test strictly scheduled.

**Executed 2026-12-15:** stop rule SL 15% fixed and delta 0.55 (backtest-chosen, confirmed by the user); `enabled: true`. Full suite green. Also updated `tests/test_sensex_ce_strategy.py` and `tests/test_sensex_live.py`, which assumed only one enabled Sensex strategy (assertions extended to cover #8, not weakened).
