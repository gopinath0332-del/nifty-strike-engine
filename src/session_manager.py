"""
src/session_manager.py
======================
Top-level orchestrator that ties together:
  - Kite WebSocket (live tick subscription)
  - CandleBuilder (3-min OHLCV aggregation)
  - Indicators (Supertrend, RSI, BB, Pivots)
  - SignalEngine (entry / exit evaluation)
  - OrderManager (order placement / simulation)
  - DiscordNotifier (alerts)

NIFTY 50 instrument token: 256265 (NSE)
This is the index token used for tick subscription.

Data flow
---------
  Kite WS tick
    └─► CandleBuilder.on_tick()
          └─► [candle closed] → update rolling DataFrame
                └─► apply_all(indicators)
                      └─► SignalEngine.evaluate()
                            └─► OrderManager.handle_*()
                                  └─► DiscordNotifier.*()
"""

from __future__ import annotations

import logging
import threading
import time as _time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import pandas as pd

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from kiteconnect import KiteTicker

from config.settings import Settings
from src.candle_builder import Candle, CandleBuilder
from src.discord_notifier import DiscordNotifier
from src.firestore_service import FirestoreService
from src.kite_auth import build_authenticated_kite
from src.market_calendar import (
    get_holiday_name,
    get_next_trading_day,
    is_market_holiday,
    is_market_hours,
    is_trading_day,
    is_weekend,
    sync_nse_holidays,
)
from src.order_manager import OrderManager
from src.position_sizer import PositionSizer
from src.state_manager import StateManager
from src.strategies import BaseStrategy, build_portfolio
from src.strike_selector import StrikeSelector
from src.underlyings import get_underlying
from src.formatting import rs

logger = logging.getLogger(__name__)
signals_logger = logging.getLogger("signals")
NIFTY_TOKEN = 256265           # Kite instrument token for NIFTY 50 index

# Minimum candles in the rolling buffer before signals are evaluated
# (needs at least BB_LENGTH=20 candles for valid indicators)
MIN_CANDLES = 25


@dataclass
class _StrategySlot:
    """Runtime container binding a strategy, its OrderManager, and its StateManager."""

    strategy: BaseStrategy
    order_manager: OrderManager
    state_manager: StateManager
    timeframe_minutes: int
    underlying: str = "NIFTY"  # which index feeds this strategy (params.underlying)


class SessionManager:
    """
    Manages a full intraday trading session.

    Parameters
    ----------
    settings : Settings
        Loaded application settings.
    """

    def __init__(
        self,
        settings: Settings,
        kite_client: KiteConnect | None = None,
        notifier: DiscordNotifier | None = None,
        firestore: FirestoreService | None = None,
        state_manager: StateManager | None = None,
    ) -> None:
        self._s = settings
        self._custom_holidays = getattr(settings, "custom_holidays", None)

        # Latest known NIFTY spot price (from ticks)
        self._spot: float = 0.0

        # Tick tracking for heartbeat watchdog
        self._last_tick_time: float | None = None
        self._last_reconnect_attempt: float = 0.0
        self._consecutive_stale_reconnects: int = 0

        self._ticker: KiteTicker | None = None
        self._running: bool = False
        self._intentional_stop: bool = False
        self._recovering_ws: bool = False
        self._ws_dead: bool = False  # reconnects exhausted: stop the stale-feed alerts and resets

        # Build Kite REST client (or use injected client)
        self._kite = (
            kite_client
            if kite_client is not None
            else build_authenticated_kite(
                settings.kite_api_key, settings.kite_access_token
            )
        )

        # Core components
        self._notifier = notifier or DiscordNotifier(
            webhook_url=settings.discord_webhook_url,
            live_order_placement=settings.live_order_placement,
            lot_size=settings.lot_size,
        )
        self._firestore = firestore or FirestoreService(
            credentials_path=settings.firestore_credentials_path,
            collection_name=settings.firestore_collection,
        )
        # Shared Portfolio Position Sizer (all strategies draw from one capital pool)
        self._sizer = PositionSizer(
            initial_capital=settings.sizing_initial_capital,
            base_lots=settings.sizing_base_lots,
            max_lots=settings.sizing_max_lots,
            profit_step_per_lot=settings.sizing_profit_step_per_lot,
            min_trades_per_scale=settings.sizing_min_trades_per_scale,
            step_down_dd_pct=settings.sizing_step_down_dd_pct,
            units_per_lot=settings.lot_size,
            alloc_pct=settings.sizing_alloc_pct,
        )

        # One selector for every strategy: one daily NFO instrument download, not one per strategy
        self._strike_selector = StrikeSelector(kite=self._kite)
        # One selector per underlying (separate instrument list and exchange); NIFTY is the default one.
        self._selectors: dict[str, StrikeSelector] = {"NIFTY": self._strike_selector}

        # Build enabled portfolio strategies
        self._strategies: list[BaseStrategy] = build_portfolio(settings)
        self._slots: list[_StrategySlot] = []
        now_ist_init = datetime.now(tz=IST)
        multi = len(self._strategies) > 1
        # Contracts each strategy's state file claims (today's, or one carried overnight that reconcile re-checks
        # with the broker), so orphan adoption never takes a sibling's position.
        owned_symbols = set()
        for strat in self._strategies:
            pos = StateManager(state_file=f"data/active_position_{strat.strategy_id}.json").load_active_position()
            if pos:
                owned_symbols.add(pos["symbol"])

        for idx, strat in enumerate(self._strategies):
            ul = get_underlying((strat.config.params or {}).get("underlying"))
            if ul.name not in self._selectors:
                self._selectors[ul.name] = StrikeSelector(kite=self._kite, underlying=ul)
            sp = strat.config.params or {}
            sm = (
                state_manager
                if (state_manager is not None and idx == 0)
                else StateManager(state_file=f"data/active_position_{strat.strategy_id}.json")
            )
            if hasattr(strat.signal_engine, "_state_manager"):
                strat.signal_engine._state_manager = sm

            om = OrderManager(
                kite=self._kite,
                signal_engine=strat.signal_engine,
                notifier=self._notifier,
                lot_size=int(sp.get("lot_size", settings.lot_size)) if ul.name != "NIFTY" else settings.lot_size,
                live_order_placement=settings.live_order_placement,
                strategy_name=strat.name,
                firestore_service=self._firestore,
                state_manager=sm,
                position_sizer=self._sizer,
                use_broker_balance=settings.sizing_use_broker_balance,
                sizing_mode=settings.sizing_mode,
                lots=strat.config.lots,
                strike_selection_mode=strat.config.strike_selection_mode,
                target_delta=strat.config.target_delta,
                product=settings.product,
                strategy_id=strat.strategy_id,
                strategy_label=strat.label,
                strategy_description=strat.description,
                timeframe_minutes=strat.timeframe_minutes,
                portfolio_name=settings.portfolio_name,
                broker_sync=not multi,
                strike_selector=self._selectors[ul.name],
                underlying=ul.name,
                target_premium=float(sp["target_premium"]) if sp.get("target_premium") is not None else None,
                roll_if_expiry_day=bool(sp.get("roll_if_expiry_day", True)),
            )

            # Startup reconciliation and recovery for this strategy
            logger.info("Running startup reconciliation for %s (%s)...", strat.strategy_id, strat.name)
            rec_kwargs: dict[str, Any] = {
                "kite": self._kite,
                "order_manager": om,
                "signal_engine": strat.signal_engine,
                "live_mode": settings.live_order_placement,
                "notifier": self._notifier,
                "order_tag": om.order_tag,
            }
            if multi:
                rec_kwargs["adopt_orphans"] = (idx == 0)
                rec_kwargs["check_broker_traded_today"] = False
                rec_kwargs["exclude_symbols"] = owned_symbols
            rec_result = sm.reconcile(**rec_kwargs)
            logger.info("Reconciliation complete (%s): %s", strat.strategy_id, rec_result.get("status"))

            # Safety Check: If position restored past EOD exit, force close immediately
            if om.open_symbol is not None:
                eod_hh, eod_mm = strat.config.eod_exit_hhmm
                if now_ist_init.time() >= time(eod_hh, eod_mm):
                    logger.warning(
                        "🚨 [STARTUP RECONCILIATION] [%s] Restored position %s at %s >= EOD exit (%s)! Force-closing.",
                        strat.strategy_id,
                        om.open_symbol,
                        now_ist_init.strftime("%H:%M:%S"),
                        strat.config.eod_exit_time,
                    )
                    om.handle_exit(
                        reason=f"EOD {strat.config.eod_exit_time} Startup Watchdog Exit",
                        exit_price=0.0,
                        candle_time=now_ist_init,
                        spot=(self._spot if ul.name == "NIFTY" else 0.0) or 0.0,
                    )

            self._slots.append(
                _StrategySlot(
                    strategy=strat,
                    order_manager=om,
                    state_manager=sm,
                    timeframe_minutes=strat.timeframe_minutes,
                    underlying=ul.name,
                )
            )

        # Backward-compatible primary aliases (for single-strategy tests & helpers)
        if self._slots:
            self._state_manager = self._slots[0].state_manager
            self._engine = self._slots[0].strategy.signal_engine
            self._order_mgr = self._slots[0].order_manager
        else:
            # Every strategy disabled = paused: no engine, so no orders can be placed.
            logger.warning("No enabled strategies in portfolio.strategies — engine will stay idle (no orders).")
            self._state_manager = self._engine = self._order_mgr = None

        # Log initial position sizing & broker balance status
        try:
            init_sizing = self._order_mgr.evaluate_sizing_status()
            logger.info(
                "Sizing Engine Ready: Current=%d lot(s) | Rec=%d lot(s) | Equity=%s | %s",
                init_sizing.current_lots, init_sizing.recommended_lots,
                rs(init_sizing.current_equity, 2), init_sizing.reason,
            )
        except Exception as exc:
            logger.debug("Initial sizing evaluation skipped: %s", exc)

        # Option token subscriptions for tick-by-tick SL / Trailing SL
        self._option_tokens: dict[int, list[_StrategySlot]] = {}
        # Tokens subscribed on the current connection; candle, SL and connect threads all sync, so one lock.
        self._subscribed: set[int] = set()
        self._sub_lock = threading.Lock()
        self._sync_option_subscriptions()

        # Multi-timeframe CandleBuilders & rolling OHLCV buffers
        unique_timeframes = sorted(
            {slot.timeframe_minutes for slot in self._slots if slot.underlying == "NIFTY"}
            or {settings.candle_interval_minutes}
        )
        self._candle_builders: dict[int, CandleBuilder] = {
            tf: CandleBuilder(
                interval_minutes=tf,
                market_hours_only=settings.enforce_market_hours,
            )
            for tf in unique_timeframes
        }
        # Buffers hold the whole warmup: EMA(200) on a short window drifts from the backtest's full-history value.
        buf_len = max(300, self._effective_warmup_candles(settings))
        self._candle_buffers: dict[int, deque[dict]] = {
            tf: deque(maxlen=buf_len) for tf in unique_timeframes
        }
        self._primary_timeframe: int = (
            settings.candle_interval_minutes
            if settings.candle_interval_minutes in self._candle_builders
            else unique_timeframes[0]
        )
        self._candle_builder = self._candle_builders[self._primary_timeframe]
        self._candle_buffer = self._candle_buffers[self._primary_timeframe]

        # Other underlyings (e.g. SENSEX): own spot, candle builders/buffers and pivots, keyed by name / (name, tf).
        # Empty unless an enabled strategy trades one, so NIFTY-only runs are unchanged.
        extra_tfs = {(s.underlying, s.timeframe_minutes) for s in self._slots if s.underlying != "NIFTY"}
        self._ul_builders: dict[tuple[str, int], CandleBuilder] = {
            k: CandleBuilder(interval_minutes=k[1], market_hours_only=settings.enforce_market_hours) for k in extra_tfs
        }
        self._ul_buffers: dict[tuple[str, int], deque[dict]] = {k: deque(maxlen=buf_len) for k in extra_tfs}
        self._ul_pivots: dict[str, dict[str, float] | None] = {k[0]: None for k in extra_tfs}
        self._ul_spot: dict[str, float] = {k[0]: 0.0 for k in extra_tfs}
        self._ul_by_token: dict[int, str] = {get_underlying(n).spot_token: n for n in self._ul_pivots}

        # Cache official Daily Pivots (P, R1, S1) & pre-seed historical candles on startup
        # Skip during weekend, holiday, or post-market (>= 15:30) standby to avoid wasted API calls
        # and pre-login token errors; _start_active_session() warms them up before market open.
        self._daily_pivots: dict[str, float] | None = None
        now_init_ist = datetime.now(tz=IST)
        should_warmup_on_init = (
            not settings.enforce_market_hours
            or (
                is_trading_day(now_init_ist, self._custom_holidays)
                and now_init_ist.time() < time(15, 30)
            )
        )
        if should_warmup_on_init:
            self.fetch_daily_pivots()
            for ul_name in self._ul_pivots:
                self.fetch_daily_pivots(ul_name)
            preseed_cnt = self._effective_warmup_candles(settings)
            self.preseed_historical_candles(count=preseed_cnt)
        else:
            logger.info(
                "Skipping startup pivot/candle warmup during standby (%s IST).",
                now_init_ist.strftime("%Y-%m-%d %H:%M"),
            )

        # Daily metrics for EOD summary
        self._candles_evaluated_today: int = 0
        self._session_date: date = datetime.now(tz=IST).date()

    # ------------------------------------------------------------------
    # Public entry point & Market Hours Orchestration
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Start the session. Enforces market hours and weekend bypass."""
        mode = "LIVE" if self._s.live_order_placement else "SIMULATION"
        logger.info("Starting Nifty Strike Engine in %s mode.", mode)
        self._running = True

        if not self._s.enforce_market_hours:
            logger.info("Market hours enforcement disabled. Connecting WebSocket directly.")
            self._start_active_session()
            return

        now_ist = datetime.now(tz=IST)

        # 1. Weekend Check (Saturday & Sunday)
        if is_weekend(now_ist):
            day_name = now_ist.strftime("%A")
            next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
            next_session_str = next_trade_date.strftime("%A (%d %b)")
            logger.info(
                "⏸️ Today is %s (Weekend). NSE market is closed. WebSocket connection bypassed.",
                day_name,
            )
            self._notifier.info(
                f"⏸️ **Nifty Strike Engine in Weekend Standby**\n"
                f"• Today is **{day_name}** — Indian markets (NSE) are closed.\n"
                f"• WebSocket connection bypassed.\n"
                f"• Engine is sleeping in standby mode, awaiting {next_session_str} 09:14 IST open."
            )
            self._standby_loop()
            return

        # 2. Market Holiday Check (NSE Official & Custom Holidays)
        if is_market_holiday(now_ist, self._custom_holidays):
            holiday_name = get_holiday_name(now_ist, self._custom_holidays) or "NSE Trading Holiday"
            day_name = now_ist.strftime("%A")
            date_str = now_ist.strftime("%Y-%m-%d")
            next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
            next_session_str = next_trade_date.strftime("%A, %d %b %Y")
            logger.info(
                "🏖️ Today is %s (%s) — %s. NSE market is closed. WebSocket connection bypassed.",
                date_str,
                day_name,
                holiday_name,
            )
            self._notifier.market_holiday(
                holiday_name=holiday_name,
                date_str=date_str,
                day_name=day_name,
                next_session=next_session_str,
            )
            self._standby_loop()
            return

        # 3. Weekday Outside Market Hours Check
        if not is_market_hours(now_ist, self._custom_holidays):
            t = now_ist.time()
            if t < time(9, 14):
                logger.info(
                    "⏸️ Pre-market standby (%s IST). Waiting for market open at 09:14 IST.",
                    now_ist.strftime("%H:%M"),
                )
                self._notifier.info(
                    f"⏳ **Nifty Strike Engine — Pre-Market Standby**\n"
                    f"• Time: **{now_ist.strftime('%H:%M:%S')} IST**\n"
                    f"• Historical Pre-seed: **{len(self._candle_buffer)} candles loaded** ✅\n"
                    f"• Status: Service online & waiting for 09:14 IST morning briefing."
                )
            else:
                logger.info(
                    "⏸️ Post-market standby (%s IST). Market closed for today.",
                    now_ist.strftime("%H:%M"),
                )
            self._standby_loop()
            return

        # 3. Active market session!
        self._start_active_session()

    def _start_active_session(self) -> None:
        """Starts WebSocket and watchdog for an active trading session."""
        if not self._daily_pivots:
            self.fetch_daily_pivots()
        for ul_name, piv in self._ul_pivots.items():
            if not piv:
                self.fetch_daily_pivots(ul_name)
        if len(self._candle_buffer) < MIN_CANDLES or any(len(b) < MIN_CANDLES for b in self._ul_buffers.values()):
            preseed_cnt = self._effective_warmup_candles(self._s)
            self.preseed_historical_candles(count=preseed_cnt)
        self._intentional_stop = False
        self._recovering_ws = False
        self._consecutive_stale_reconnects = 0
        # Download each option instrument list now, not inside the first entry signal
        for selector in self._selectors.values():
            selector.get_instruments()
        self._send_morning_briefing()
        threading.Thread(target=self._session_watchdog, name="SessionWatchdog", daemon=True).start()
        self._start_ticker()

    def _spot_for(self, underlying: str) -> float:
        return self._spot if underlying == "NIFTY" else self._ul_spot.get(underlying, 0.0)

    def fetch_daily_pivots(self, underlying: str = "NIFTY") -> dict[str, float] | None:
        """
        Fetches the official previous trading day's bar (interval='day') from Kite
        and calculates Traditional Daily Pivot Points: P, R1, S1.
        Matches TradingView's ta.pivot_point_levels('Traditional', 'D') exactly.
        ``underlying`` picks the index (NIFTY by default); other indices keep their own pivots.
        """
        ul = get_underlying(underlying)
        cached = self._daily_pivots if ul.name == "NIFTY" else self._ul_pivots.get(ul.name)
        if not self._kite:
            return cached

        try:
            today = datetime.now(tz=IST).date()
            from_dt = today - timedelta(days=6)
            records = self._kite.historical_data(
                instrument_token=ul.spot_token,
                from_date=from_dt,
                to_date=today,
                interval="day",
            )
            if records:
                prev_bar = records[-1]
                rec_date = prev_bar.get("date")
                if hasattr(rec_date, "date") and rec_date.date() == today and len(records) >= 2:
                    prev_bar = records[-2]

                ph = float(prev_bar["high"])
                pl = float(prev_bar["low"])
                pc = float(prev_bar["close"])

                p = (ph + pl + pc) / 3.0
                pivot = round(p, 2)
                r1 = round(2.0 * p - pl, 2)
                s1 = round(2.0 * p - ph, 2)

                piv = {
                    "pivot": pivot,
                    "r1": r1,
                    "s1": s1,
                    "prev_close": pc,
                    "prev_high": ph,
                    "prev_low": pl,
                }
                if ul.name == "NIFTY":
                    self._daily_pivots = piv
                else:
                    self._ul_pivots[ul.name] = piv
                logger.info(
                    "Official %s Daily Pivots cached: P=%.2f, R1=%.2f, S1=%.2f (from prev bar H=%.2f, L=%.2f, C=%.2f)",
                    ul.name, pivot, r1, s1, ph, pl, pc,
                )
                return piv
        except Exception as exc:
            logger.debug("Could not compute %s daily pivots from Kite daily data: %s", ul.name, exc)

        return cached

    def _effective_warmup_candles(self, settings: Settings) -> int:
        base = int(getattr(settings, "warmup_candles", 250))
        strat_max = max(
            (int((s.config.params or {}).get("warmup_candles", 0)) for s in self._strategies),
            default=0,
        )
        return max(base, strat_max)

    def preseed_historical_candles(self, count: int = 250) -> int:
        """
        Pre-seeds historical NIFTY 50 candles into each timeframe's buffer
        (e.g. 5m, 15m) so all enabled portfolio strategies are warmed up at open.

        Returns the number of candles loaded into the primary timeframe buffer.
        """
        if not self._kite:
            logger.debug("Kite client not initialized; skipping candle pre-seeding.")
            return 0

        now_ist = datetime.now(tz=IST)
        from_dt = now_ist.date() - timedelta(days=max(10, count // 25))  # 500 5m candles need ~7 trading days

        all_buffers = [("NIFTY", tf, buf) for tf, buf in self._candle_buffers.items()]
        all_buffers += [(ul_name, tf, buf) for (ul_name, tf), buf in self._ul_buffers.items()]
        for ul_name, tf, buf in all_buffers:
            token = get_underlying(ul_name).spot_token
            try:
                interval_str = "minute" if tf == 1 else f"{tf}minute"
                records = self._kite.historical_data(
                    instrument_token=token,
                    from_date=from_dt,
                    to_date=now_ist,
                    interval=interval_str,
                )

                if not records:
                    logger.warning("No historical %s candles returned for %s token %d.", interval_str, ul_name, token)
                    continue

                recent_records = records[-count:] if len(records) > count else records
                buf.clear()
                for rec in recent_records:
                    rec_dt = rec.get("date")
                    if hasattr(rec_dt, "tzinfo") and rec_dt.tzinfo is not None:
                        ist_ts = rec_dt.astimezone(IST)
                    elif hasattr(rec_dt, "replace"):
                        ist_ts = rec_dt.replace(tzinfo=IST)
                    elif isinstance(rec_dt, str):
                        try:
                            parsed_dt = datetime.fromisoformat(rec_dt)
                            ist_ts = parsed_dt if parsed_dt.tzinfo else parsed_dt.replace(tzinfo=IST)
                        except Exception:
                            ist_ts = now_ist
                    else:
                        ist_ts = now_ist

                    buf.append({
                        "open": float(rec.get("open", 0.0)),
                        "high": float(rec.get("high", 0.0)),
                        "low": float(rec.get("low", 0.0)),
                        "close": float(rec.get("close", 0.0)),
                        "volume": float(rec.get("volume", 0.0)),
                        "timestamp": ist_ts,
                        "date": ist_ts.date(),
                    })

                logger.info(
                    "Pre-seeded %d historical %s %s candles into buffer (Buffer size: %d).",
                    len(buf),
                    ul_name,
                    interval_str,
                    len(buf),
                )
            except Exception as exc:
                logger.warning("Could not pre-seed historical %s %dm candles: %s", ul_name, tf, exc)

        return len(self._candle_buffer)

    def _send_morning_briefing(self) -> None:
        """Gathers account, token, and daily pivot data to dispatch the 09:14 AM morning briefing."""
        mode = "LIVE" if self._s.live_order_placement else "SIMULATION"
        user_id = "Zerodha User"
        available_cash: float | None = None
        prev_close: float | None = None
        pivot: float | None = None
        r1: float | None = None
        s1: float | None = None

        # 1. Fetch user profile / ID
        try:
            profile = self._kite.profile()
            user_id = profile.get("user_id", user_id)
        except Exception as exc:
            logger.debug("Could not fetch user profile: %s", exc)

        # 2. Fetch cash margin
        try:
            margins = self._kite.margins(segment="equity")
            avail = margins.get("available", {})
            available_cash = float(avail.get("live_balance") or avail.get("cash") or margins.get("net") or 0.0)
        except Exception as exc:
            logger.debug("Could not fetch margins: %s", exc)

        # 3. Fetch previous day High, Low, Close and compute Pivots
        if not self._daily_pivots:
            self.fetch_daily_pivots()

        if self._daily_pivots:
            pivot = self._daily_pivots.get("pivot")
            r1 = self._daily_pivots.get("r1")
            s1 = self._daily_pivots.get("s1")
            prev_close = self._daily_pivots.get("prev_close")

        # 4. Dispatch Discord briefing
        try:
            active_strategy_lines = [
                f"{s.label} (`{s.strategy_id}`, {s.timeframe_minutes}m, Δ={s.config.target_delta:.2f})"
                for s in self._strategies
            ]
            self._notifier.morning_briefing(
                user_id=user_id,
                mode=mode,
                lot_size=self._s.lot_size,
                timeframe=self._s.candle_interval_minutes,
                entry_cutoff=self._s.entry_cutoff_time,
                eod_exit=self._s.eod_exit_time,
                available_cash=available_cash,
                prev_close=prev_close,
                pivot=pivot,
                r1=r1,
                s1=s1,
                active_strategies=active_strategy_lines or None,
            )
            logger.info(
                "Morning briefing dispatched to Discord: User=%s, Cash=%s, Pivots(P=%.2f, R1=%.2f, S1=%.2f)",
                user_id,
                f"{rs(available_cash, 2)}" if available_cash is not None else "N/A",
                pivot or 0.0,
                r1 or 0.0,
                s1 or 0.0,
            )
        except Exception as exc:
            logger.warning("Failed to send morning briefing: %s", exc)

    def _standby_loop(self) -> None:
        """Standby loop when market is closed, checking every 60s until market opens."""
        logger.info("Entering low-power standby loop. Checking market status every 60s...")
        last_notified_holiday_date: date | None = (
            datetime.now(tz=IST).date()
            if is_market_holiday(datetime.now(tz=IST), self._custom_holidays)
            else None
        )
        while self._running:
            now_ist = datetime.now(tz=IST)
            today_date = now_ist.date()

            # Date rollover holiday check (alerts once per holiday date in continuous standby)
            if is_market_holiday(now_ist, self._custom_holidays):
                if last_notified_holiday_date != today_date:
                    last_notified_holiday_date = today_date
                    holiday_name = get_holiday_name(now_ist, self._custom_holidays) or "NSE Trading Holiday"
                    day_name = now_ist.strftime("%A")
                    date_str = now_ist.strftime("%Y-%m-%d")
                    next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
                    next_session_str = next_trade_date.strftime("%A, %d %b %Y")
                    logger.info(
                        "🏖️ [Standby Loop] Today is %s (%s) — %s. NSE market is closed.",
                        date_str,
                        day_name,
                        holiday_name,
                    )
                    self._notifier.market_holiday(
                        holiday_name=holiday_name,
                        date_str=date_str,
                        day_name=day_name,
                        next_session=next_session_str,
                    )

            if is_market_hours(now_ist, self._custom_holidays):
                logger.info("Market session is now active (%s IST)! Launching WebSocket...", now_ist.strftime("%H:%M:%S"))
                self._start_active_session()
                break

            # Sleep in small increments so SIGINT/SIGTERM cleanly interrupt
            for _ in range(60):
                if not self._running:
                    break
                _time.sleep(1)

    def _session_watchdog(self) -> None:
        """
        Continuous background watchdog running during active market session:
          1. Hard EOD Exit Guard: Ensures open positions are force-closed at eod_exit_time
             (default 15:00 IST), completely independent of whether WebSocket ticks or candles arrive.
          2. WebSocket Health Guard: Detects stalled feeds (>60s without ticks during market hours)
             and triggers automatic connection reset.
          3. Market Close Guard: Dispatches EOD summary and shuts down session at 15:30 IST.
        """
        logger.info(
            "Session watchdog armed: Hard EOD exit guard at %s IST | Market close guard at 15:30 IST.",
            self._s.eod_exit_time,
        )

        while self._running:
            try:
                now_ist = datetime.now(tz=IST)
                now_t = now_ist.time()

                # 1. Hard EOD Exit Guard across all active portfolio strategies
                open_slots = [
                    slot for slot in self._slots
                    if slot.order_manager.open_symbol is not None
                    and now_t >= time(*slot.strategy.config.eod_exit_hhmm)
                ]

                if open_slots:
                    for slot in open_slots:
                        ul_key = get_underlying(slot.underlying).ltp_key
                        exit_spot = self._spot_for(slot.underlying)
                        if (not exit_spot or exit_spot <= 0) and self._kite:
                            try:
                                resp = self._kite.ltp([ul_key])
                                exit_spot = float(resp.get(ul_key, {}).get("last_price", 0.0))
                            except Exception as exc:
                                logger.debug("Failed to fetch spot LTP during EOD watchdog exit: %s", exc)
                        om = slot.order_manager
                        eod_str = slot.strategy.config.eod_exit_time
                        strat_tag = slot.strategy.strategy_id
                        logger.warning(
                            "🚨 [EOD WATCHDOG] [%s] Current time %s >= EOD cutoff %s with open position %s! "
                            "Triggering hard EOD exit.",
                            strat_tag,
                            now_ist.strftime("%H:%M:%S"),
                            eod_str,
                            om.open_symbol,
                        )
                        om.handle_exit(
                            reason=f"EOD {eod_str} Watchdog Exit",
                            exit_price=0.0,
                            candle_time=now_ist,
                            spot=exit_spot if exit_spot and exit_spot > 0 else 0.0,
                        )

                # 2. Market Close Guard (15:30 IST on a trading day)
                # Evaluated before is_market_hours() since is_market_hours() is False after 15:30:00.
                if is_trading_day(now_ist, self._custom_holidays) and now_t >= time(15, 30):
                    logger.info("Market close reached (15:30 IST). Dispatching EOD summary and stopping session...")
                    self._send_eod_summary(now_ist)
                    self.stop()
                    break

                # Holiday & Market Hours Guard: Exit watchdog if market is closed or today is a holiday
                if not is_market_hours(now_ist, self._custom_holidays):
                    logger.info("Session watchdog: Market is closed or today is a holiday. Shutting down active session...")
                    self.stop()
                    break

                # 3. WebSocket Health Guard (Tick Heartbeat)
                # Evaluated during active trading hours (09:15 to 15:30 IST)
                if time(9, 15) <= now_t < time(15, 30) and not self._ws_dead:
                    if self._ticker is not None and self._last_tick_time is not None:
                        stale_sec = _time.time() - self._last_tick_time
                        if stale_sec > 60.0:
                            now_epoch = _time.time()
                            cooldown = min(300.0, 60.0 * (2 ** min(self._consecutive_stale_reconnects, 3)))
                            if (now_epoch - self._last_reconnect_attempt) > cooldown:
                                self._last_reconnect_attempt = now_epoch
                                self._consecutive_stale_reconnects += 1
                                if self._consecutive_stale_reconnects >= 3:
                                    try:
                                        sync_nse_holidays(force=True)
                                        if is_market_holiday(now_ist, self._custom_holidays, auto_sync=False):
                                            holiday_name = get_holiday_name(now_ist, self._custom_holidays, auto_sync=False) or "NSE Trading Holiday"
                                            logger.info(
                                                "🏖️ [HEARTBEAT WATCHDOG] Unannounced holiday detected after %d stale checks: %s. Stopping session.",
                                                self._consecutive_stale_reconnects,
                                                holiday_name,
                                            )
                                            self._notifier.market_holiday(
                                                holiday_name=holiday_name,
                                                date_str=now_ist.strftime("%Y-%m-%d"),
                                                day_name=now_ist.strftime("%A"),
                                                next_session=get_next_trading_day(now_ist, self._custom_holidays).strftime("%A, %d %b %Y"),
                                            )
                                            self.stop()
                                            break
                                    except Exception as exc:
                                        logger.debug("Holiday re-check failed during stale WS watchdog: %s", exc)
                                logger.warning(
                                    "⚠️ [HEARTBEAT WATCHDOG] No ticks received for %ds (threshold 60s, attempt #%d). Recovering stale WebSocket...",
                                    int(stale_sec),
                                    self._consecutive_stale_reconnects,
                                )
                                self._recover_stale_websocket(int(stale_sec))

            except Exception as exc:
                logger.error("Unexpected error in session watchdog loop: %s", exc)

            _time.sleep(5)

    def _recover_stale_websocket(self, stale_seconds: int) -> None:
        """Forces recovery on a silent/stalled WebSocket connection."""
        try:
            self._notifier.info(
                f"⚠️ **WebSocket Feed Stalled**: No ticks received for {stale_seconds}s.\n"
                "• Triggering automated connection reset to restore live feed."
            )
        except Exception as exc:
            logger.debug("Failed to deliver stalled WebSocket alert to Discord: %s", exc)

        try:
            if self._ticker:
                ws_obj = getattr(self._ticker, "ws", None)
                if ws_obj and hasattr(ws_obj, "dropConnection"):
                    logger.info("Dropping stalled WebSocket connection via dropConnection(abort=True)...")
                    self._recovering_ws = True
                    ws_obj.dropConnection(abort=True)
                elif hasattr(self._ticker, "resubscribe"):
                    logger.info("Triggering ticker.resubscribe()...")
                    self._ticker.resubscribe()
        except Exception as exc:
            logger.error("Error while resetting stalled WebSocket: %s", exc)

    def _send_eod_summary(self, now_ist: datetime) -> None:
        """Dispatches the 15:30 IST EOD Session Summary embed to Discord."""
        date_str = now_ist.strftime("%Y-%m-%d")
        today = now_ist.date()

        # 1. Day Range of NIFTY
        day_high: float | None = None
        day_low: float | None = None

        # Inspect local candle buffer for today's bars
        today_candles = [c for c in self._candle_buffer if c.get("date") == today]
        if today_candles:
            day_high = max(c["high"] for c in today_candles)
            day_low = min(c["low"] for c in today_candles)

        # Fallback to Kite OHLC API if local buffer is empty or partial
        if (day_high is None or day_low is None) and self._kite:
            try:
                ohlc_resp = self._kite.ohlc(["NSE:NIFTY 50"])
                data = ohlc_resp.get("NSE:NIFTY 50", {}).get("ohlc", {})
                day_high = day_high or data.get("high")
                day_low = day_low or data.get("low")
            except Exception as exc:
                logger.debug("Could not fetch NIFTY OHLC for EOD summary: %s", exc)

        range_str = (
            f"{rs(day_low, 2)} – {rs(day_high, 2)}"
            if (day_high and day_low and day_high > 0 and day_low > 0)
            else "N/A"
        )

        # 2. Trades taken summary (portfolio-wide)
        trades_count = sum(slot.strategy.trade_today for slot in self._slots)
        if not self._slots:
            trades_str = "0 (No strategies enabled — engine idle)"
        elif trades_count == 0:
            trades_str = "0 (No strategy met entry criteria)"
        else:
            parts = [
                f"{slot.strategy.label}: {slot.strategy.trade_today}"
                for slot in self._slots
                if slot.strategy.trade_today > 0
            ]
            trades_str = f"{trades_count} total (" + ", ".join(parts) + ")"

        # 3. Next session label with holiday awareness
        next_trade_date = get_next_trading_day(now_ist, self._custom_holidays)
        tomorrow = now_ist.date() + timedelta(days=1)
        if is_market_holiday(tomorrow, self._custom_holidays):
            hol_name = get_holiday_name(tomorrow, self._custom_holidays) or "Holiday"
            next_session = f"{next_trade_date.strftime('%A, %d %b')} (Tomorrow: {hol_name} — Closed 🏖️)"
        elif is_weekend(tomorrow):
            next_session = f"{next_trade_date.strftime('%A, %d %b')} 08:50 AM IST (Weekend Standby ⏸️)"
        else:
            next_session = f"tomorrow ({next_trade_date.strftime('%A')}) 08:50 AM IST"

        # 4. Dispatch embed
        try:
            self._notifier.eod_summary(
                date_str=date_str,
                signals_evaluated=self._candles_evaluated_today,
                trades_taken_str=trades_str,
                day_range_str=range_str,
                next_session_str=next_session,
            )
            logger.info(
                "EOD Summary dispatched: Date=%s, Candles=%d, Trades=%d, Range=%s",
                date_str, self._candles_evaluated_today, trades_count, range_str,
            )
        except Exception as exc:
            logger.warning("Failed to dispatch EOD summary: %s", exc)

    def stop(self) -> None:
        """Gracefully stop the WebSocket and exit."""
        logger.info("Stopping session manager...")
        self._intentional_stop = True
        self._running = False
        if self._ticker:
            try:
                self._ticker.stop()
            except Exception as exc:
                logger.debug("Error stopping ticker: %s", exc)
        now_ist = datetime.now(tz=IST)
        if is_market_hours(now_ist):
            self._notifier.info("🛑 Nifty Strike Engine stopped during active market session.")
        else:
            self._notifier.info("⏸️ Nifty Strike Engine stopped (Pre-market restart / standby).")
        self._notifier.stop()

    # ------------------------------------------------------------------
    # Kite WebSocket callbacks
    # ------------------------------------------------------------------

    def _start_ticker(self) -> None:
        self._ticker = KiteTicker(
            api_key=self._s.kite_api_key,
            access_token=self._s.kite_access_token,
        )
        self._ticker.on_connect    = self._on_connect
        self._ticker.on_ticks      = self._on_ticks
        self._ticker.on_close      = self._on_close
        self._ticker.on_error      = self._on_error
        self._ticker.on_reconnect  = self._on_reconnect
        self._ticker.on_noreconnect = self._on_noreconnect

        # Blocking call — runs the event loop internally
        self._ticker.connect(threaded=False)

    def _resolve_option_token(self, om: OrderManager, symbol: str) -> int | None:
        """Resolve NFO instrument_token for an option tradingsymbol."""
        try:
            inst = om._strike_selector.get_instrument(symbol)
            if inst and inst.get("instrument_token"):
                return int(inst["instrument_token"])
        except Exception as exc:
            logger.debug("Could not resolve instrument_token for %s: %s", symbol, exc)
        return None

    def _sync_option_subscriptions(self) -> None:
        """
        Keep strategy trailing-stop state and WebSocket option token subscriptions
        synchronized with currently open positions. Any caller subscribes every
        open position's token not yet subscribed, so a sync from another thread
        can never hide a new position's token from its stop-loss.
        """
        with self._sub_lock:
            self._sync_option_subscriptions_locked()

    def _sync_option_subscriptions_locked(self) -> None:
        new_map: dict[int, list[_StrategySlot]] = {}
        for slot in self._slots:
            om = slot.order_manager
            strat = slot.strategy
            tsl = getattr(strat, "trailing_stop", None)
            if om.open_symbol is not None:
                if tsl is not None and not tsl.is_active and om.entry_price:
                    tsl.reset(om.entry_price, highest_price=self._saved_highest_price(slot))
                if tsl is not None:
                    tok = self._resolve_option_token(om, om.open_symbol)
                    if tok is not None:
                        new_map.setdefault(tok, []).append(slot)
            else:
                if tsl is not None and tsl.is_active:
                    tsl.clear()

        self._option_tokens = new_map
        added = [tok for tok in new_map if tok not in self._subscribed]

        if added and self._ticker is not None:
            try:
                self._ticker.subscribe(added)
                self._ticker.set_mode(self._ticker.MODE_LTP, added)
                self._subscribed.update(added)
                logger.info("Subscribed option token(s) for tick SL/TSL: %s", added)
            except Exception as exc:
                logger.warning("Failed to subscribe option token(s) %s: %s", added, exc)

    @staticmethod
    def _saved_highest_price(slot: _StrategySlot) -> float | None:
        """Highest option price saved for the slot's open position (restores the trailing-stop step after a restart)."""
        try:
            pos = slot.state_manager.load_active_position() if slot.state_manager else None
        except Exception as exc:
            logger.debug("Could not read saved highest price for %s: %s", slot.strategy.strategy_id, exc)
            return None
        if not isinstance(pos, dict) or pos.get("symbol") != slot.order_manager.open_symbol:
            return None
        hp = pos.get("highest_price")
        return float(hp) if isinstance(hp, (int, float)) else None

    def _handle_option_sl_exit(
        self,
        slot: _StrategySlot,
        reason: str,
        ltp: float,
        ts: datetime,
    ) -> None:
        """Execute an option-level SL / TSL exit in a background thread."""
        # No lock here: OrderManager.handle_exit serialises exits per position.
        om = slot.order_manager
        if om.open_symbol is None:
            return
        logger.warning(
            "🛑 [OPTION SL/TSL] [%s] %s triggered for %s at LTP=%.2f",
            slot.strategy.strategy_id,
            reason,
            om.open_symbol,
            ltp,
        )
        if not om.handle_exit(
            reason=reason,
            exit_price=ltp,
            candle_time=ts.astimezone(IST),
            spot=self._spot_for(slot.underlying),
        ):
            return  # sell failed: position still open, keep its stop armed
        slot.strategy.on_exit_filled()
        self._sync_option_subscriptions()

    def _on_connect(self, ws, response) -> None:  # noqa: ANN001
        self._recovering_ws = False
        index_tokens = [NIFTY_TOKEN] + list(self._ul_by_token)
        logger.info("WebSocket connected. Subscribing to index token(s) %s.", index_tokens)
        self._ticker.subscribe(index_tokens)
        self._ticker.set_mode(self._ticker.MODE_FULL, index_tokens)
        with self._sub_lock:
            self._subscribed.clear()  # a new connection starts with no option subscriptions
            self._sync_option_subscriptions_locked()

    def _on_ticks(self, ws, ticks: list[dict]) -> None:  # noqa: ANN001
        self._last_tick_time = _time.time()
        self._consecutive_stale_reconnects = 0
        for tick in ticks:
            tok = tick.get("instrument_token")
            if tok != NIFTY_TOKEN:
                if tok in self._ul_by_token:
                    self._on_underlying_tick(self._ul_by_token[tok], tick)
                    continue
                if tok in self._option_tokens:
                    opt_ltp: float = tick.get("last_price", 0.0)
                    opt_ts: datetime = tick.get("timestamp") or datetime.now(tz=timezone.utc)
                    if opt_ltp > 0:
                        for slot in list(self._option_tokens.get(tok, [])):
                            tsl = getattr(slot.strategy, "trailing_stop", None)
                            step_before = tsl.current_step if tsl is not None else 0
                            should_exit, reason = slot.strategy.on_option_tick(opt_ltp)
                            if tsl is not None and tsl.current_step > step_before and slot.state_manager:
                                try:  # only on a step-up, so a few file writes per trade
                                    slot.state_manager.record_highest_price(tsl.highest_price)
                                except Exception as exc:
                                    logger.warning("Could not save trailing-stop high for %s: %s", slot.strategy.strategy_id, exc)
                            if should_exit:
                                threading.Thread(
                                    target=self._handle_option_sl_exit,
                                    args=(slot, reason, opt_ltp, opt_ts),
                                    daemon=True,
                                ).start()
                continue

            ltp: float   = tick.get("last_price", 0.0)
            vol: float   = tick.get("volume_traded", 0.0)
            ts: datetime = tick.get("timestamp") or datetime.now(tz=timezone.utc)

            if ltp <= 0:
                continue

            self._spot = ltp
            for tf, builder in self._candle_builders.items():
                if builder.on_tick(ltp, vol, ts):
                    candle = builder.last_closed_candle
                    # Run indicator + signal evaluation in a separate thread
                    # so we don't block the WebSocket receive loop
                    threading.Thread(
                        target=self._process_closed_candle,
                        args=(candle, tf),
                        daemon=True,
                    ).start()

    def _on_underlying_tick(self, name: str, tick: dict) -> None:
        """Index tick for a non-NIFTY underlying: update its spot and feed its candle builders."""
        ltp: float = tick.get("last_price", 0.0)
        if ltp <= 0:
            return
        vol: float = tick.get("volume_traded", 0.0)
        ts: datetime = tick.get("timestamp") or datetime.now(tz=timezone.utc)
        self._ul_spot[name] = ltp
        for (ul_name, tf), builder in self._ul_builders.items():
            if ul_name == name and builder.on_tick(ltp, vol, ts):
                threading.Thread(
                    target=self._process_closed_candle,
                    args=(builder.last_closed_candle, tf, name),
                    daemon=True,
                ).start()

    def _on_close(self, ws, code, reason) -> None:  # noqa: ANN001
        if self._intentional_stop or self._recovering_ws:
            logger.info("WebSocket closed during %s (code=%s)", "shutdown" if self._intentional_stop else "recovery", code)
            return
        logger.warning("WebSocket closed: code=%s reason=%s", code, reason)

    def _on_error(self, ws, code, reason) -> None:  # noqa: ANN001
        if self._intentional_stop or self._recovering_ws:
            logger.debug("Suppressed expected WebSocket error during %s: code=%s reason=%s", "shutdown" if self._intentional_stop else "recovery", code, reason)
            return
        logger.error("WebSocket error: code=%s reason=%s", code, reason)
        now_ist = datetime.now(tz=IST)
        if is_market_hours(now_ist, self._custom_holidays):
            self._notifier.error(f"WebSocket error (code={code}): {reason}")
        else:
            logger.debug("Suppressed Discord error alert for code=%s outside active market hours.", code)

    def _on_reconnect(self, ws, attempts_count) -> None:  # noqa: ANN001
        logger.warning("WebSocket reconnecting (attempt %d)…", attempts_count)

    def _on_noreconnect(self, ws) -> None:  # noqa: ANN001
        # Keep _running: the watchdog must still do the EOD exits over REST and the 15:30 stop.
        self._ws_dead = True
        logger.critical("WebSocket exhausted reconnect attempts. No live ticks; watchdog keeps EOD exits running.")
        self._notifier.error(
            "WebSocket lost connection permanently. No live ticks, so no candle signals or option stop-losses.\n"
            "The watchdog still force-closes open positions at each strategy's EOD time and stops at 15:30."
        )

    # ------------------------------------------------------------------
    # Candle processing pipeline
    # ------------------------------------------------------------------

    def _process_closed_candle(
        self,
        candle: Candle,
        timeframe_minutes: int | None = None,
        underlying: str = "NIFTY",
    ) -> None:
        """
        Called (in a background thread) each time a candle closes for a timeframe.
        Updates the timeframe's indicator buffer, evaluates all enabled strategies
        on that timeframe, and dispatches orders.
        """
        try:
            tf = timeframe_minutes or self._primary_timeframe
            is_nifty = underlying == "NIFTY"
            buf = self._candle_buffers.get(tf, self._candle_buffer) if is_nifty else self._ul_buffers[(underlying, tf)]
            pivots = self._daily_pivots if is_nifty else self._ul_pivots.get(underlying)
            spot = self._spot_for(underlying)
            ist_ts = candle.timestamp.astimezone(IST)

            # Track daily evaluation count (primary timeframe)
            if is_nifty and tf == self._primary_timeframe:
                c_date = ist_ts.date()
                if c_date != self._session_date:
                    self._candles_evaluated_today = 0
                    self._session_date = c_date
                self._candles_evaluated_today += 1

            # After a mid-session restart the preseed already holds this slot's partial candle (Kite returns
            # the forming bar); the live one only saw ticks since the restart. Merge them into one bar.
            if buf and buf[-1]["timestamp"] == ist_ts:
                prev = buf.pop()
                candle.open = prev["open"]
                candle.high = max(candle.high, prev["high"])
                candle.low = min(candle.low, prev["low"])

            # Append candle to rolling buffer
            buf.append({
                "open":    candle.open,
                "high":    candle.high,
                "low":     candle.low,
                "close":   candle.close,
                "volume":  candle.volume,
                "timestamp": ist_ts,
                "date":    ist_ts.date(),
            })

            if len(buf) < MIN_CANDLES:
                logger.debug(
                    "[%dm] Buffer warming up: %d / %d candles",
                    tf, len(buf), MIN_CANDLES,
                )
                return

            df = pd.DataFrame(list(buf))

            target_slots = [slot for slot in self._slots if slot.timeframe_minutes == tf and slot.underlying == underlying]
            for slot in target_slots:
                strat = slot.strategy
                om = slot.order_manager
                _, indicators = strat.compute_indicators(df, daily_pivots=pivots)

                logger.debug(
                    "[%s | %dm] Candle %s | C=%.2f bull=%s bear=%s RSI=%.1f",
                    strat.strategy_id,
                    tf,
                    ist_ts.strftime("%H:%M"),
                    candle.close,
                    indicators.get("bull_trend"),
                    indicators.get("bear_trend"),
                    indicators.get("rsi") or 0,
                )

                result = strat.evaluate(candle, indicators)

                signals_logger.info(
                    "[CANDLE EVAL] Strategy=%s (%dm) | Time=%s | Close=%.2f | Bull=%s Bear=%s | RSI=%.1f | "
                    "UpperBB=%.2f LowerBB=%.2f | R1=%.2f S1=%.2f | "
                    "Signals: CE_Entry=%s PE_Entry=%s Exit_CE=%s Exit_PE=%s (Reason='%s')",
                    strat.strategy_id,
                    tf,
                    ist_ts.strftime("%Y-%m-%d %H:%M:%S"),
                    candle.close,
                    indicators.get("bull_trend"),
                    indicators.get("bear_trend"),
                    indicators.get("rsi") or 0.0,
                    indicators.get("upper_bb") or 0.0,
                    indicators.get("lower_bb") or 0.0,
                    indicators.get("r1") or 0.0,
                    indicators.get("s1") or 0.0,
                    result.ce_entry,
                    result.pe_entry,
                    result.exit_ce,
                    result.exit_pe,
                    result.exit_reason,
                )

                if result.exit_ce or result.exit_pe:
                    # Only mark the strategy flat if the sell went through; else it re-signals next candle.
                    if om.handle_exit(
                        reason=result.exit_reason,
                        exit_price=0.0,
                        candle_time=candle.timestamp,
                        spot=spot,
                    ):
                        strat.on_exit_filled()
                        self._sync_option_subscriptions()
                elif result.ce_entry:
                    om.handle_ce_entry(
                        spot=spot,
                        candle_time=candle.timestamp,
                        indicators=indicators,
                    )
                    self._sync_option_subscriptions()
                elif result.pe_entry:
                    om.handle_pe_entry(
                        spot=spot,
                        candle_time=candle.timestamp,
                        indicators=indicators,
                    )
                    self._sync_option_subscriptions()

        except Exception as exc:
            logger.exception("Unhandled error in _process_closed_candle: %s", exc)
            self._notifier.error(f"Internal error processing candle: {exc}")

