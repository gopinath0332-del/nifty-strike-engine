I've read the live trading path (session, orders, crash recovery) and found some serious problems already. Now checking strike selection, sizing, candles and indicators.

Checking a few last details (number formatting, tests covering the risky paths), then writing the report.

What this repo does: it's a Python options-buying bot for NIFTY 50 that runs on a Raspberry Pi. It turns live Zerodha ticks into candles, runs several strategies (currently 1, 2, 3 and 4), and places buy and sell orders for NIFTY options, or only simulates them. Backtest scripts replay the same strategies on CSV data. **Load I assumed:** one Pi, one account, up to four strategies, a few trades a day. Heavy traffic isn't the risk here; real money is. So I weighted wrong orders far above speed.

## Must fix

1. **Strategies take over each other's broker positions** (`src/order_manager.py:L548-623`, `src/state_manager.py:L204-220`)
   - **What this is:** Before a live buy, `_sync_existing_broker_trade` asks Zerodha whether any NIFTY option is open. If one is, the strategy adopts it as its own and skips its buy. It also skips the buy if any NIFTY option was bought today.
   - **Problem:** This check was written for a single strategy. It doesn't know which strategy owns a position. Say Strategy 1 is holding a call and Strategy 4 then signals: Strategy 4 adopts Strategy 1's position. Both now think they own it, and both sell it, so the second sell opens a short position (you owe the option, with no limit on the loss). After any strategy trades, the others are blocked for the rest of the day. Crash recovery has the same flaw: each strategy restores the full broker quantity, so if Strategies 2 and 4 hold the same contract (130 units), each will sell 130.
   - **Fix:** When more than one strategy is enabled, skip this broker check at buy time. Startup already handles this case with `adopt_orphans` and `check_broker_traded_today=False`. At recovery, restore the quantity saved in the strategy's own state file, not the broker total. Add one test with two strategies and one open broker position.
   - **If we skip it:** With live orders on, the bot can sell twice and leave a short option position open.

2. **A rejected order is treated as filled** (`src/order_manager.py:L698-730`, `L234-254`, `L854-877`, `src/session_manager.py:L1188-1196`)
   - **What this is:** After placing an order, `_fetch_fill_price` reads the fill price and returns `None` if the order was REJECTED.
   - **Problem:**
     - **Rejected buy:** the code falls back to the estimated price and records a position that doesn't exist. At exit it sells an option you never bought, which opens a short.
     - **Rejected sell:** the code still records the exit and clears the position, but the broker still holds it. These are NRML orders, which can stay open overnight.
     - **Sell that errors out:** `handle_exit` returns early, but the session still calls `strat.on_exit_filled()`. The strategy then thinks it's flat, so nothing manages the position until the EOD watchdog.
   - **Fix:** Have `_fetch_fill_price` report a rejection separately from "no price yet". A rejected buy stops before any state is set. A rejected or failed sell keeps the position and sends a Discord alert. `handle_exit` returns True or False, and the session calls `on_exit_filled()` only on True. Add one test with a rejected buy and one with a rejected sell.
   - **If we skip it:** A single rejection (freeze limit, price band, a bad fallback symbol) can create a short position or leave an unmanaged one overnight.

3. **Strategy 2's stop-loss and trailing stop never run live** (`src/session_manager.py:L916-925`)
   - **What this is:** Strategy 2 exits at −13% on the option price, or on its trailing stop, by watching the option's own ticks. To get those ticks, `_resolve_option_token` looks up the option's id (its "instrument token") through `self._strike_selector`.
   - **Problem:** `SessionManager` never sets `_strike_selector`; it lives on each `OrderManager`. The lookup always returns `None`, so the bot never subscribes to the option's ticks and `on_option_tick` is never called. The backtests show the stop-loss working, but in live trading Strategy 2 only exits on a Supertrend flip or at EOD.
   - **Fix:** Look it up with `slot.order_manager._strike_selector.get_instrument(symbol)`, a one-line change. Add a test that opens a position and checks that the token gets subscribed.
   - **If we skip it:** Live losses on Strategy 2 can run well past −13%. Live results won't match the backtest.

4. **Disabling every strategy doesn't stop trading** (`src/session_manager.py:L233-258`, `L1110-1146`)
   - **What this is:** There's an old "no strategies" fallback, kept for older tests.
   - **Problem:** If you set every strategy to `enabled: false` to pause the bot, `_slots` is empty. The fallback then builds a V9 engine from the global settings and keeps placing CE and PE orders.
   - **Fix:** Delete both fallback blocks. With no strategies, log the fact and stay idle. Update any test that relied on the fallback. This removes about 70 lines.
   - **If we skip it:** The "off switch" doesn't work, and the bot trades a strategy you thought was off.

5. **Two exits can fire for the same position** (`src/session_manager.py:L704-721`, `L967`, `L1188`; `src/order_manager.py:L198-356`)
   - **What this is:** Three paths can close a position: the candle thread, the EOD watchdog thread, and the option-tick thread.
   - **Problem:** Only the option-tick path takes the lock. `handle_exit` clears `open_symbol` only at the very end, after several network calls (fill price, contract note, Discord, Firestore) that take seconds. If a Supertrend flip and the EOD watchdog both fire in that window, both send a SELL. Once you fix #3, the stop-loss thread racing the candle thread makes this much more likely.
   - **Fix:** Put the lock inside `OrderManager.handle_exit`, and inside it, return straight away if `open_symbol` is already `None`. Then delete the lock in `SessionManager`.
   - **If we skip it:** Now and then the bot sells twice, which leaves a short position.

## Should fix

6. **Lot size 65 is hard-coded** (`src/session_manager.py:L146`, `src/order_manager.py:L101,L500,L541`, `src/discord_notifier.py:L141,L203`, `src/state_manager.py:L201`)
   - **What this is:** These lines use 65 instead of `settings.lot_size`.
   - **Problem:** NSE changes the NIFTY lot size from time to time. If it changes and you update `trade.lot_size`, DYNAMIC sizing still orders multiples of 65, which Zerodha rejects. Lot counts in logs and Discord will also be wrong.
   - **Fix:** Pass `settings.lot_size` to `PositionSizer(units_per_lot=...)`. Everywhere else, use `self._sizer.units_per_lot` or `self._base_qty`.
   - **If we skip it:** Your current FIXED mode works today. The day the lot size changes, DYNAMIC orders get rejected.

7. **Money is shown in US number format** (`src/discord_notifier.py` (26 places), `src/position_sizer.py` (9), `scripts/generate_html_report.py` (33), `scripts/run_portfolio_backtest.py` (7), `src/session_manager.py:L604,L829`)
   - **What this is:** These places format money with Python's `:,` format.
   - **Problem:** That gives `₹100,000.00` where your rule asks for `₹1,00,000`. Discord alerts, backtest summaries and the HTML reports are all affected.
   - **Fix:** Add `src/formatting.py` with the `inr()` and `rs()` helpers from your global instructions, plus one test, and switch these places over. In the HTML report, use `toLocaleString('en-IN')`.
   - **If we skip it:** Every report and alert breaks your own formatting rule, and lakh amounts are easy to misread.

8. **The full instrument list is downloaded once per strategy, during the first signal** (`src/order_manager.py:L107`, `src/strike_selector.py:L126-148`)
   - **What this is:** Each `OrderManager` creates its own `StrikeSelector`. Each one downloads Zerodha's full NFO instrument list (about 1 lakh rows) the first time that strategy signals each day.
   - **Problem:** The download happens inside the entry path on a Pi, so the first order of the day waits several seconds. With four strategies, the same file is downloaded four times.
   - **Fix:** Create one `StrikeSelector` in `SessionManager`, pass it to every `OrderManager`, and call `get_instruments()` once in `_start_active_session`. That also gives #3 the shared selector it needs.
   - **If we skip it:** The first entry of each strategy each day fills later than the signal, at a worse price than the backtest assumes.

9. **Two backtest engines can disagree** (`scripts/run_backtest.py` (325 lines))
   - **What this is:** This is the older V9-only backtest, with its own sizing and charges logic.
   - **Problem:** `run_portfolio_backtest.py --strategy strategy_1` now does the same job. The two will drift apart, and when they disagree it isn't clear which one to believe.
   - **Fix:** Delete `run_backtest.py`. Remove its line from `AGENTS.md` and the hint in `generate_html_report.py:L76`. Nothing imports it.
   - **If we skip it:** You maintain two versions of the same backtest, and research results get mixed up.

## Nice to have

10. **Dead code and an unused dependency** (`src/session_manager.py:L657-659`, `requirements.txt`)
    - **What this is:** `_market_close_watchdog` is an alias for `_session_watchdog` that nothing calls. The `schedule` package is listed in `requirements.txt` but never imported.
    - **Problem:** Both are left over and do nothing.
    - **Fix:** Delete the 3-line alias and the `schedule` line. Separately, `pytz` is only a fallback for `zoneinfo` in 20 files, and `zoneinfo` is always available on Python 3.10+. Dropping it is safe but touches many files.
    - **If we skip it:** Only clutter.

I left out 3 smaller items. One example: candle volume adds up the day's running total from each tick, but NIFTY index ticks carry no volume and no indicator uses it.

**Verdict:** Before live trading is switched on, fix 1, 2 and 3 first, then 5. Each of them can leave a real position wrong or unprotected. In simulation mode they don't matter yet, except that #3 means Strategy 2's stop-loss would not have fired in live trading.
**Lean:** about −400 lines (#4, #9, #10) and −1 dependency possible (−2 with pytz).
**Not checked:** I read the live path in full: session manager, order manager, state manager, signal engine, the strategy plugins and the candle builder. I only skimmed the strike selector, position sizer, indicators and `market_calendar.py`. I didn't read `kite_auth.py`, `scripts/auto_login.py`, `firestore_service.py`, `greeks.py`, the HTML report generator, the other research scripts, or `deploy/` (your rules put `deploy/` off-limits without approval). I ran nothing against Zerodha. Findings 1–3 come from reading the code, not from a live run.

Should I fix 1, 2, 3 and 5, the live-order safety issues, with a test for each?