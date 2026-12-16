"""
src/order_manager.py
====================
Wraps Zerodha Kite Connect REST API for placing and closing option orders.

LIVE_ORDER_PLACEMENT gate
--------------------------
  If ``live_order_placement=False`` (default / simulation mode):
    - All logic executes normally
    - Discord alerts fire
    - No real orders are sent to the exchange
    - Simulated fills are acknowledged immediately

  Set ``live_order_placement=True`` only when ready to trade real money.

Order details
-------------
  Product  : MIS (intraday margin)
  Order type: MARKET
  Validity : DAY
  Exchange : NFO (NSE F&O) for NIFTY, BFO (BSE F&O) for SENSEX (see src/underlyings.py)
  Qty      : as configured (default 65 units per lot)
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from datetime import datetime
from typing import Any

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from kiteconnect import KiteConnect
from kiteconnect.exceptions import InputException

from src.discord_notifier import DiscordNotifier
from src.formatting import rs
from src.firestore_service import FirestoreService
from src.greeks import calculate_greeks
from src.position_sizer import PositionSizer
from src.signal_engine import SignalEngine
from src.strike_selector import StrikeSelectionError, StrikeSelector, select_strike
from src.underlyings import get_underlying

logger = logging.getLogger(__name__)


class OrderRejected(Exception):
    """The broker rejected or cancelled an order, so nothing was filled."""


def order_tag(strategy_id: str | None) -> str | None:
    """Kite order tag for a strategy (Kite allows alphanumeric, max 20 chars): 'strategy_4' -> 'strategy4'."""
    if not strategy_id:
        return None
    return re.sub(r"[^A-Za-z0-9]", "", strategy_id)[:20] or None


class OrderManager:
    """
    Places and closes option orders via Kite Connect.

    Parameters
    ----------
    kite                 : Authenticated KiteConnect instance.
    signal_engine        : SignalEngine for state callbacks.
    notifier             : DiscordNotifier instance.
    lot_size             : Units per lot (default 65).
    live_order_placement : If False, simulate fills without hitting exchange.
    """

    def __init__(
        self,
        kite: KiteConnect,
        signal_engine: SignalEngine,
        notifier: DiscordNotifier,
        lot_size: int = 65,
        live_order_placement: bool = False,
        strategy_name: str = "NIFTY Options Buying Strategy v9",
        firestore_service: FirestoreService | None = None,
        state_manager: Any = None,
        position_sizer: PositionSizer | None = None,
        use_broker_balance: bool = True,
        sizing_mode: str = "FIXED",
        lots: int = 1,
        strike_selection_mode: str = "DELTA",
        target_delta: float = 0.65,
        product: str = KiteConnect.PRODUCT_MIS,
        strategy_id: str | None = None,
        strategy_label: str | None = None,
        strategy_description: str | None = None,
        timeframe_minutes: int | None = None,
        portfolio_name: str | None = None,
        broker_sync: bool = True,
        strike_selector: StrikeSelector | None = None,
        underlying: str = "NIFTY",
        target_premium: float | None = None,
        roll_if_expiry_day: bool = True,
    ) -> None:
        self._ul = get_underlying(underlying)
        # Only NIFTY keeps the configured lot size; other underlyings take it from the live instrument master.
        self._lot_from_instrument = self._ul.name != "NIFTY"
        self._ul_kwargs: dict[str, Any] = {"underlying": self._ul.name} if self._lot_from_instrument else {}
        self._target_premium = target_premium
        self._roll_if_expiry_day = roll_if_expiry_day
        self._kite   = kite
        self._engine = signal_engine
        self._notify = notifier
        self._base_qty = lot_size
        self._lots   = max(1, int(lots))
        self._qty    = lot_size * self._lots
        self._live   = live_order_placement
        self._strategy_id = strategy_id
        self._strategy_name = strategy_name
        self._strategy_label = strategy_label or strategy_name
        self._strategy_description = strategy_description or ""
        self._timeframe_minutes = timeframe_minutes
        self._portfolio_name = portfolio_name
        self._firestore = firestore_service
        self._state_manager = state_manager
        self._sizer = position_sizer or PositionSizer(units_per_lot=lot_size)
        if self._lot_from_instrument:
            self._sizer = copy.copy(self._sizer)  # lot size is rewritten per entry; never share it with NIFTY strategies
        self._use_broker_balance = use_broker_balance
        self._sizing_mode = sizing_mode.strip().upper()
        self._strike_selection_mode = strike_selection_mode.strip().upper()
        self._target_delta = float(target_delta)
        self._default_product = (product or KiteConnect.PRODUCT_MIS).strip().upper()
        # Shared across strategies by SessionManager so the NFO instrument list is downloaded once a day.
        self._strike_selector = strike_selector or StrikeSelector(kite=kite, underlying=self._ul)
        # Adopting "any open NIFTY option" is only safe with one strategy; with several it would grab a sibling's position.
        self._broker_sync = broker_sync
        # Zerodha positions carry no strategy; tagged orders let startup tell whose position is whose.
        self.order_tag = order_tag(strategy_id)
        # Candle, EOD-watchdog and option-tick threads can all exit; only one sell per position.
        self._exit_lock = threading.Lock()

        # In-memory position tracking
        self._open_symbol: str | None   = None
        self._entry_price: float | None = None
        self._entry_time: datetime | None = None
        self._current_trade_id: str | None = None
        self._entry_order_id: str | None = None
        self._open_product: str = self._default_product
        self._exit_failures = 0
        self._next_exit_attempt = 0.0
        self._funds_blocked_on = None  # date of an insufficient-funds abort; no orders for the rest of that day

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def open_symbol(self) -> str | None:
        return self._open_symbol

    @property
    def entry_price(self) -> float | None:
        return self._entry_price

    @property
    def open_product(self) -> str:
        return self._open_product

    def restore_state(
        self,
        symbol: str | None,
        entry_price: float | None,
        trade_id: str | None = None,
        qty: int | None = None,
        product: str | None = None,
    ) -> None:
        """Restores open position state from disk/reconciliation on startup."""
        self._open_symbol = symbol
        self._entry_price = entry_price
        self._current_trade_id = trade_id
        self._open_product = (product or self._default_product).upper()
        if qty is not None:
            self._qty = qty
        logger.info(
            "OrderManager state restored: symbol=%s entry_price=%s trade_id=%s qty=%s product=%s",
            self._open_symbol, self._entry_price, self._current_trade_id, self._qty, self._open_product,
        )

    def check_margin_sufficient(self, required_margin: float, symbol: str) -> tuple[bool, float]:
        """
        Queries Kite equity margins to verify available live cash balance.
        Returns (is_sufficient, available_balance).
        """
        try:
            margins = self._kite.margins(segment="equity")
            available = margins.get("available", {})
            avail_balance = float(available.get("live_balance") or available.get("cash") or margins.get("net") or 0.0)
            is_sufficient = avail_balance >= required_margin
            return is_sufficient, avail_balance
        except Exception as exc:
            logger.warning("Could not verify Kite account margins: %s. Proceeding with caution.", exc)
            return True, -1.0

    def _place(self, transaction_type: str, symbol: str, product: str, fallback_required: float = 0.0) -> str | None:
        """
        Place a MARKET order on the underlying's option exchange (NFO / BFO) only if the account can fund it.

        Required margin comes from Kite's order_margins, which nets existing positions
        (closing a held long needs ~0, a naked short needs full margin). If funds are short,
        sends ONE Discord alert and blocks this strategy's orders for the rest of the day.
        Returns the order id, or None when the order was not sent.
        """
        today = datetime.now(tz=IST).date()
        if self._funds_blocked_on == today:
            return None
        order = dict(
            variety=KiteConnect.VARIETY_REGULAR,
            exchange=self._ul.exchange,
            tradingsymbol=symbol,
            transaction_type=transaction_type,
            quantity=self._qty,
            product=product,
            order_type=KiteConnect.ORDER_TYPE_MARKET,
        )
        try:
            required = float(self._kite.order_margins([{**order, "price": 0}])[0]["total"])
        except Exception as exc:
            logger.warning("Could not fetch order margin for %s: %s. Using estimate %s.", symbol, exc, rs(fallback_required, 2))
            required = fallback_required

        is_sufficient, available = self.check_margin_sufficient(required, symbol)
        if not is_sufficient:
            self._funds_blocked_on = today
            logger.error(
                "LIVE %s order NOT sent for %s: insufficient funds (Required=%s, Available=%s). "
                "No further orders today.",
                transaction_type, symbol, rs(required, 2), rs(available, 2),
            )
            label = {"strategy_label": self._strategy_label} if self._strategy_id else {}
            self._notify.margin_insufficient(
                symbol=symbol,
                side=transaction_type,
                required_margin=required,
                available_balance=available,
                qty=self._qty,
                **label,
            )
            return None

        live = dict(order, validity=KiteConnect.VALIDITY_DAY, market_protection=-1, tag=self.order_tag)
        try:
            return str(self._kite.place_order(**live))
        except InputException as exc:
            # An order must never depend on a label. InputException = request refused, so no order exists yet.
            if not live["tag"]:
                raise
            logger.warning("%s for %s rejected with tag %s (%s); retrying without tag.", transaction_type, symbol, live["tag"], exc)
            return str(self._kite.place_order(**{**live, "tag": None}))

    def handle_ce_entry(self, spot: float, candle_time: datetime, indicators: dict) -> None:
        """Buy a CE (call) option based on configured strike selection mode (DELTA or PREMIUM)."""
        try:
            symbol, ltp = self._strike_selector.select(
                spot,
                "CE",
                mode=self._strike_selection_mode,
                target_delta=self._target_delta,
                now_dt=candle_time,
                roll_if_today=self._roll_if_expiry_day,
                target_premium=self._target_premium,
            )
        except StrikeSelectionError as exc:
            logger.error("[%s] No CE entry: %s", self._strategy_id, exc)
            self._notify.error(f"{self._strategy_label}: CE entry skipped, strike selection failed: {exc}")
            return
        self._buy(symbol, "CE", spot, candle_time, indicators, estimated_ltp=ltp)

    def handle_pe_entry(self, spot: float, candle_time: datetime, indicators: dict) -> None:
        """Buy a PE (put) option based on configured strike selection mode (DELTA or PREMIUM)."""
        try:
            symbol, ltp = self._strike_selector.select(
                spot,
                "PE",
                mode=self._strike_selection_mode,
                target_delta=self._target_delta,
                now_dt=candle_time,
                roll_if_today=self._roll_if_expiry_day,
                target_premium=self._target_premium,
            )
        except StrikeSelectionError as exc:
            logger.error("[%s] No PE entry: %s", self._strategy_id, exc)
            self._notify.error(f"{self._strategy_label}: PE entry skipped, strike selection failed: {exc}")
            return
        self._buy(symbol, "PE", spot, candle_time, indicators, estimated_ltp=ltp)

    def handle_exit(
        self,
        reason: str,
        exit_price: float = 0.0,
        candle_time: datetime | None = None,
        spot: float | None = None,
    ) -> bool:
        """Close the open position. Returns False if the sell failed and the position is still open."""
        with self._exit_lock:
            return self._exit_locked(reason, exit_price, candle_time, spot)

    def _exit_locked(
        self,
        reason: str,
        exit_price: float,
        candle_time: datetime | None,
        spot: float | None,
    ) -> bool:
        if self._open_symbol is None:
            logger.warning("handle_exit called but no open position tracked (already exited?).")
            return True

        symbol = self._open_symbol
        now_ts = candle_time or datetime.now(tz=IST)

        # Safety: If spot price was accidentally passed as exit_price (> 5000), treat as spot
        if exit_price and exit_price > 5000.0:
            if not spot or spot <= 0:
                spot = exit_price
            exit_price = 0.0

        opt_exit_price: float | None = None
        exit_order_id: str | None = None
        exit_product = self._open_product or self._default_product

        if self._live:
            if time.monotonic() < self._next_exit_attempt:
                return False  # backing off after repeated exit failures

            # A SELL without a held long opens a naked short, so never sell unverified.
            broker_qty = 0
            try:
                for pos in self._kite.positions()["net"]:
                    if str(pos.get("tradingsymbol", "")) == symbol and int(pos.get("quantity", 0)) > 0:
                        broker_qty = int(pos["quantity"])
                        broker_prod = str(pos.get("product") or "").upper()
                        if broker_prod:
                            if broker_prod != exit_product:
                                logger.warning(
                                    "Exit product adjusted from %s to broker product %s for %s",
                                    exit_product, broker_prod, symbol,
                                )
                            exit_product = broker_prod
                        break
            except Exception as exc:
                self._exit_failed(symbol, f"could not verify broker position, exit order not sent: {exc}")
                return False

            if broker_qty <= 0:
                # Already flat (earlier sell whose response was lost, or closed by hand): a SELL now would open a short.
                logger.warning(
                    "%s is no longer held at the broker (closed outside the engine). Skipping exit order.", symbol
                )
                self._notify.error(
                    f"{self._strategy_label}: exit SELL for {symbol} skipped, the broker shows no open quantity "
                    f"(already sold or closed manually). Recorded as exited; please check the Kite order book."
                )
                reason = f"{reason} (closed at broker)"
                opt_exit_price = self._manual_exit_fill_price(symbol)
            else:
                # Partial manual exit: sell (and book P&L on) only what is left. _buy resets _qty.
                self._qty = min(self._qty, broker_qty)
                try:
                    order_id = self._place(KiteConnect.TRANSACTION_TYPE_SELL, symbol, exit_product)
                    if order_id is None:
                        return False  # insufficient funds: alerted once, no retry
                    exit_order_id = order_id
                    logger.info("LIVE exit order placed: order_id=%s product=%s", order_id, exit_product)
                    fill = self._fetch_fill_price(order_id)
                    if fill is not None:
                        opt_exit_price = fill
                except Exception as exc:
                    self._exit_failed(symbol, str(exc))
                    return False
        else:
            logger.info("[SIMULATION] Exit order skipped (LIVE_ORDER_PLACEMENT=false)")

        # If fill price wasn't immediately available, try fetching option LTP from Kite
        if opt_exit_price is None and self._kite:
            try:
                ltp_key = f"{self._ul.exchange}:{symbol}"
                ltp_resp = self._kite.ltp(ltp_key)
                if ltp_key in ltp_resp:
                    last_price = float(ltp_resp[ltp_key].get("last_price", 0.0))
                    if last_price > 0:
                        opt_exit_price = last_price
            except Exception:
                pass

        # If not determined via fill or Kite LTP, use provided exit_price if valid option price
        if opt_exit_price is None and exit_price and 0 < exit_price <= 5000.0:
            opt_exit_price = exit_price

        # Fallback to entry price if market closed or LTP unavailable (simulates flat exit instead of erroneous 0.0 or spot)
        if opt_exit_price is None or opt_exit_price <= 0:
            opt_exit_price = self._entry_price if (self._entry_price and self._entry_price > 0) else 0.0

        logger.info(
            "Exiting position %s | reason=%s | opt_price=%.2f | spot=%s",
            symbol,
            reason,
            opt_exit_price,
            f"{spot:.2f}" if spot else "N/A",
        )

        # Compute Gross PnL, Fee Structure (from Kite API with local fallback), and Net PnL
        gross_pnl = None
        pnl = None
        charges = None
        if self._entry_price is not None:
            gross_pnl = round((opt_exit_price - self._entry_price) * self._qty, 2)
            charges = self._fetch_trade_charges(
                symbol=symbol,
                exit_price=opt_exit_price,
                exit_product=exit_product,
                exit_order_id=exit_order_id,
            )
            pnl = round(gross_pnl - charges["total"], 2)

        # Notify Discord
        self._notify.exit_signal(
            symbol=symbol,
            reason=reason,
            entry_price=self._entry_price,
            exit_price=opt_exit_price,
            candle_time=now_ts,
            qty=self._qty,
            charges=charges,
            strategy_id=self._strategy_id,
            strategy_name=self._strategy_name,
            strategy_label=self._strategy_label if self._strategy_id else None,
        )

        # Update Firestore
        if self._firestore and self._current_trade_id:
            self._firestore.record_exit(
                trade_id=self._current_trade_id,
                exit_time=now_ts,
                exit_price=opt_exit_price,
                exit_reason=reason,
                pnl=pnl,
                gross_pnl=gross_pnl,
                charges=charges,
            )

        # Update persistent state
        if self._state_manager:
            try:
                self._state_manager.record_exit()
            except Exception as exc:
                logger.warning("Failed to record exit in state manager: %s", exc)

        # Record to local ledger and evaluate dynamic sizing criteria
        try:
            trade_id_val = self._current_trade_id or f"TRADE_{now_ts.strftime('%Y%m%d_%H%M%S')}"
            self._record_and_evaluate_sizing(
                trade_id=trade_id_val,
                symbol=symbol,
                entry_time=self._entry_time or now_ts,
                exit_time=now_ts,
                entry_price=self._entry_price,
                exit_price=opt_exit_price,
                exit_reason=reason,
                pnl=pnl if pnl is not None else 0.0,
                spot_price=spot or 0.0,
            )
        except Exception as exc:
            logger.error("Failed during position sizing evaluation: %s", exc)

        # Update state
        self._engine.on_exit_filled()
        self._open_symbol = None
        self._entry_price = None
        self._entry_time  = None
        self._current_trade_id = None
        self._entry_order_id = None
        self._open_product = self._default_product
        self._exit_failures = 0
        self._next_exit_attempt = 0.0
        return True

    def _exit_failed(self, symbol: str, detail: str) -> None:
        """Log an exit failure; alert on the 1st and 3rd, then retry only every 60s."""
        self._exit_failures += 1
        logger.error("Exit attempt %d failed for %s: %s", self._exit_failures, symbol, detail)
        if self._exit_failures == 1:
            self._notify.error(
                f"Exit order failed for {symbol}: {detail}\n"
                f"Position is STILL OPEN at the broker; the engine keeps managing it and will retry."
            )
        elif self._exit_failures == 3:
            self._notify.error(
                f"Exit for {symbol} failed 3 times; retrying every 60s. CHECK THE POSITION MANUALLY. Last error: {detail}"
            )
        if self._exit_failures >= 3:
            self._next_exit_attempt = time.monotonic() + 60.0

    def _manual_exit_fill_price(self, symbol: str) -> float | None:
        """Average price of the latest completed SELL for symbol today (e.g. a manual exit in Kite)."""
        try:
            sells = [
                o for o in self._kite.orders()
                if o.get("tradingsymbol") == symbol
                and o.get("transaction_type") == KiteConnect.TRANSACTION_TYPE_SELL
                and o.get("status") == "COMPLETE"
                and float(o.get("average_price") or 0) > 0
            ]
            return float(sells[-1]["average_price"]) if sells else None
        except Exception as exc:
            logger.warning("Could not fetch manual exit fill for %s: %s", symbol, exc)
            return None

    def _fetch_trade_charges(
        self,
        symbol: str,
        exit_price: float,
        exit_product: str,
        exit_order_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Fetch exact order-wise charges from Zerodha's virtual contract note API
        (`get_virtual_contract_note`), falling back to local NSE rate calculation
        in simulation mode or if the API call fails.
        """
        entry_price = self._entry_price or 0.0
        if self._kite and hasattr(self._kite, "get_virtual_contract_note"):
            try:
                params = [
                    {
                        "order_id": self._entry_order_id or "1",
                        "exchange": self._ul.exchange,
                        "tradingsymbol": symbol,
                        "transaction_type": KiteConnect.TRANSACTION_TYPE_BUY,
                        "variety": KiteConnect.VARIETY_REGULAR,
                        "product": self._open_product or self._default_product,
                        "order_type": KiteConnect.ORDER_TYPE_MARKET,
                        "quantity": self._qty,
                        "average_price": entry_price,
                    },
                    {
                        "order_id": exit_order_id or "2",
                        "exchange": self._ul.exchange,
                        "tradingsymbol": symbol,
                        "transaction_type": KiteConnect.TRANSACTION_TYPE_SELL,
                        "variety": KiteConnect.VARIETY_REGULAR,
                        "product": exit_product,
                        "order_type": KiteConnect.ORDER_TYPE_MARKET,
                        "quantity": self._qty,
                        "average_price": exit_price,
                    },
                ]
                resp = self._kite.get_virtual_contract_note(params)
                if (
                    isinstance(resp, list)
                    and len(resp) >= 1
                    and isinstance(resp[0], dict)
                    and isinstance(resp[0].get("charges"), dict)
                ):
                    brokerage = 0.0
                    stt = 0.0
                    exchange = 0.0
                    sebi = 0.0
                    stamp = 0.0
                    gst = 0.0
                    total = 0.0
                    buy_charges = 0.0
                    sell_charges = 0.0

                    for idx, leg in enumerate(resp):
                        chg = leg.get("charges") or {}
                        leg_total = float(chg.get("total", 0.0))
                        brokerage += float(chg.get("brokerage", 0.0))
                        stt += float(chg.get("transaction_tax", 0.0))
                        exchange += float(chg.get("exchange_turnover_charge", 0.0))
                        sebi += float(chg.get("sebi_turnover_charge", 0.0))
                        stamp += float(chg.get("stamp_duty", 0.0))
                        gst_raw = chg.get("gst", 0.0)
                        gst += float(gst_raw.get("total", 0.0)) if isinstance(gst_raw, dict) else float(gst_raw)
                        total += leg_total
                        if idx == 0:
                            buy_charges = leg_total
                        elif idx == 1:
                            sell_charges = leg_total

                    return {
                        "brokerage": round(brokerage, 2),
                        "stt": round(stt, 2),
                        "exchange": round(exchange, 2),
                        "sebi": round(sebi, 2),
                        "stamp": round(stamp, 2),
                        "gst": round(gst, 2),
                        "total": round(total, 2),
                        "buy_charges": round(buy_charges, 2),
                        "sell_charges": round(sell_charges, 2),
                        "source": "kite_contract_note",
                    }
            except Exception as exc:
                logger.warning("Failed to fetch virtual contract note from Kite; falling back to local estimate: %s", exc)

        rate = {"exchange_rate": self._ul.exchange_rate} if self._ul.exchange_rate else {}
        charges = PositionSizer.calculate_options_charges(
            buy_value=entry_price * self._qty,
            sell_value=exit_price * self._qty,
            **rate,
        )
        charges["source"] = "estimated"
        return charges

    def _record_and_evaluate_sizing(
        self,
        trade_id: str,
        symbol: str,
        entry_time: datetime,
        exit_time: datetime,
        entry_price: float | None,
        exit_price: float,
        exit_reason: str,
        pnl: float,
        spot_price: float = 0.0,
    ) -> None:
        """Appends closed trade to local ledger and runs position sizing evaluation."""
        match = re.search(r"(\d{4,5})(?:CE|PE)$", symbol)
        strike_val = int(match.group(1)) if match else 0
        trade_rec = {
            "trade_id": trade_id,
            "date": exit_time.astimezone(IST).date().isoformat() if hasattr(exit_time, "astimezone") else str(exit_time)[:10],
            "entry_time": entry_time.isoformat() if hasattr(entry_time, "isoformat") else str(entry_time),
            "exit_time": exit_time.isoformat() if hasattr(exit_time, "isoformat") else str(exit_time),
            "symbol": symbol,
            "option_type": "CE" if "CE" in symbol else "PE",
            "strike": strike_val,
            "spot_price": spot_price,
            "lot_size": self._qty,
            "entry_price": entry_price or 0.0,
            "exit_price": exit_price,
            "exit_reason": exit_reason,
            "pnl": pnl,
            "live_trade": self._live,
        }

        # 1. Save to local CSV ledger
        self._sizer.save_live_trade(trade_rec)

        # 2. Fetch trade history: Try Firestore first; fallback to local ledger
        trades: list[dict[str, Any]] = []
        if self._firestore and self._firestore.is_connected:
            trades = self._firestore.get_closed_trades(strategy_name=self._strategy_name)

        if not trades:
            trades = self._sizer.load_live_trades()

        # 3. Evaluate sizing criteria (incorporating real-time Zerodha cash balance)
        broker_cash = None
        if self._use_broker_balance and self._live:
            broker_cash = self._sizer.fetch_broker_cash(self._kite)

        current_lots = max(1, self._qty // self._base_qty)
        decision = self._sizer.evaluate(trades, current_lots=current_lots, broker_capital=broker_cash)

        logger.info(
            "[SIZING ENGINE] %s | Current: %d lot(s) | Rec: %d lot(s) | PnL=%s | DD=%.1f%% | %s",
            decision.headline, decision.current_lots, decision.recommended_lots,
            rs(decision.net_pnl, 2, sign=True), decision.drawdown_pct, decision.reason,
        )

        # 4. Trigger alert on Scale-Up, Step-Down, or every 10 trades milestone
        should_alert = (
            decision.action in ("SCALE_UP", "STEP_DOWN")
            or (decision.total_trades > 0 and decision.total_trades % 10 == 0)
        )

        if should_alert:
            self._notify.sizing_recommendation(
                headline=decision.headline,
                current_lots=decision.current_lots,
                recommended_lots=decision.recommended_lots,
                action=decision.action,
                total_trades=decision.total_trades,
                win_rate=decision.win_rate,
                net_pnl=decision.net_pnl,
                current_equity=decision.current_equity,
                drawdown_pct=decision.drawdown_pct,
                reason=decision.reason,
            )

    def evaluate_sizing_status(self) -> SizingDecision:
        """Runs a standalone sizing evaluation using current history and Zerodha cash."""
        trades: list[dict[str, Any]] = []
        if self._firestore and self._firestore.is_connected:
            trades = self._firestore.get_closed_trades(strategy_name=self._strategy_name)
        if not trades:
            trades = self._sizer.load_live_trades()

        broker_cash = None
        if self._use_broker_balance and self._live:
            broker_cash = self._sizer.fetch_broker_cash(self._kite)

        current_lots = max(1, self._qty // self._base_qty)
        return self._sizer.evaluate(trades, current_lots=current_lots, broker_capital=broker_cash)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _sync_existing_broker_trade(self, candle_time: datetime) -> bool:
        """
        Checks Kite net positions before placing a new LIVE buy order.
        If an open NIFTY option position or completed trade from today already
        exists on the broker (e.g. placed manually), adopts/syncs engine state
        and returns True so a duplicate order is not placed.
        """
        try:
            positions_data = self._kite.positions()
            net_positions = positions_data.get("net", []) if isinstance(positions_data, dict) else []
            if not isinstance(net_positions, list):
                return False

            # 1. Check for an active open NIFTY option position
            for pos in net_positions:
                qty = int(pos.get("quantity", 0))
                sym = str(pos.get("tradingsymbol", ""))
                if qty > 0 and sym.startswith(self._ul.name) and (sym.endswith("CE") or sym.endswith("PE")):
                    opt_type = "CE" if sym.endswith("CE") else "PE"
                    broker_product = str(pos.get("product") or KiteConnect.PRODUCT_MIS).upper()
                    fill = float(pos.get("average_price") or pos.get("buy_price") or 0.0)
                    trade_id = f"SYNC_{candle_time.strftime('%Y%m%d_%H%M%S')}_{opt_type}"
                    self.restore_state(
                        symbol=sym,
                        entry_price=fill,
                        trade_id=trade_id,
                        qty=qty,
                        product=broker_product,
                    )
                    self._entry_time = candle_time
                    self._engine.on_entry_filled(opt_type)
                    if self._state_manager:
                        try:
                            self._state_manager.record_entry(
                                trade_id=trade_id,
                                symbol=sym,
                                option_type=opt_type,
                                entry_price=fill,
                                entry_time=candle_time,
                                qty=qty,
                                spot_price=0.0,
                                product=broker_product,
                            )
                        except Exception as exc:
                            logger.warning("Failed to persist synced position: %s", exc)
                    msg = (
                        f"🔄 **Existing Broker Position Detected — Entry Skipped**\n"
                        f"• Contract: `{sym}` ({opt_type}, {broker_product}, qty={qty}, avg=₹{fill:.2f})\n"
                        f"• Adopted into engine management; skipping duplicate buy order."
                    )
                    logger.warning(msg)
                    self._notify.info(msg)
                    return True

            # 2. Check if a NIFTY option trade was already executed and closed today
            for pos in net_positions:
                sym = str(pos.get("tradingsymbol", ""))
                buy_qty = int(pos.get("day_buy_quantity") or pos.get("buy_quantity") or 0)
                if buy_qty > 0 and sym.startswith(self._ul.name) and (sym.endswith("CE") or sym.endswith("PE")):
                    self._engine.restore_state(
                        position=None,
                        trade_today=1,
                        last_reset_date=candle_time.astimezone(IST).date(),
                    )
                    msg = (
                        f"ℹ️ **Broker Trade Already Executed Today — Entry Skipped**\n"
                        f"• Contract: `{sym}` (buy_qty={buy_qty})\n"
                        f"• `trade_today` synced to 1; skipping duplicate buy order."
                    )
                    logger.warning(msg)
                    self._notify.info(msg)
                    return True
        except Exception as exc:
            logger.warning("Could not verify existing Kite positions before entry: %s", exc)

        return False

    def _resolve_compounding_capital(self) -> float:
        """Returns current equity for dynamic lot sizing (live Zerodha cash or initial_capital + net PnL)."""
        if self._use_broker_balance and self._live:
            cash = self._sizer.fetch_broker_cash(self._kite)
            if cash is not None and cash > 0:
                return cash

        trades: list[dict[str, Any]] = []
        if self._firestore and self._firestore.is_connected:
            trades = self._firestore.get_closed_trades(strategy_name=self._strategy_name)
        if not trades:
            trades = self._sizer.load_live_trades()

        net_pnl = sum(float(t.get("pnl") or 0.0) for t in trades)
        return max(0.0, self._sizer.initial_capital + net_pnl)

    def _buy(
        self,
        symbol: str,
        option_type: str,
        spot: float,
        candle_time: datetime,
        indicators: dict,
        estimated_ltp: float | None = None,
    ) -> None:
        logger.info(
            "Placing %s buy | symbol=%s qty=%d live=%s",
            option_type, symbol, self._qty, self._live,
        )

        # Pre-entry broker sync (prevents duplicate orders if a manual trade exists)
        if self._live and self._broker_sync and self._sync_existing_broker_trade(candle_time):
            return

        if self._lot_from_instrument:
            inst = self._strike_selector.get_instrument(symbol)
            live_lot = int(inst.get("lot_size") or 0) if inst else 0
            if live_lot <= 0:
                logger.error("[%s] %s has no lot size in the instrument master; entry skipped.", self._strategy_id, symbol)
                self._notify.error(f"{self._strategy_label}: entry skipped, no lot size found for {symbol}")
                return
            self._base_qty = live_lot
            self._sizer.units_per_lot = live_lot

        # Margin pre-check
        premium_estimate = estimated_ltp if (estimated_ltp and estimated_ltp > 0) else (spot * 0.01)

        # Dynamic capital-compounding lot sizing (when sizing_mode == DYNAMIC)
        if self._sizing_mode == "DYNAMIC":
            capital = self._resolve_compounding_capital()
            dyn_lots = self._sizer.calculate_compounding_lots(capital, premium_estimate)
            self._qty = dyn_lots * self._sizer.units_per_lot
            logger.info(
                "[DYNAMIC SIZING] Capital=%s | Alloc=%.0f%% | EstPrem=₹%.2f -> %d lot(s) (%d qty)",
                rs(capital, 2), self._sizer.alloc_pct * 100, premium_estimate, dyn_lots, self._qty,
            )
        else:
            self._qty = self._base_qty * self._lots

        fill_price: float | None = None

        if self._live:
            try:
                order_id = self._place(
                    KiteConnect.TRANSACTION_TYPE_BUY,
                    symbol,
                    self._default_product,
                    fallback_required=round(premium_estimate * self._qty, 2),
                )
                if order_id is None:
                    return  # insufficient funds: alerted once, no retry
                self._entry_order_id = order_id
                logger.info("LIVE buy order placed: order_id=%s", order_id)
                # Fetch average fill price (best-effort, fall back to estimated LTP)
                fill_price = self._fetch_fill_price(order_id)
                if fill_price is None and estimated_ltp and estimated_ltp > 0:
                    fill_price = estimated_ltp
            except Exception as exc:
                logger.error("Buy order failed: %s", exc)
                self._notify.error(f"Buy order failed for {symbol}: {exc}")
                return
        else:
            logger.info("[SIMULATION] Buy order skipped (LIVE_ORDER_PLACEMENT=false)")
            fill_price = estimated_ltp

        # Update state regardless of mode so logic continues correctly
        self._open_symbol = symbol
        self._entry_price = fill_price
        self._entry_time  = candle_time
        self._open_product = self._default_product
        self._engine.on_entry_filled(option_type)

        # Send Discord alert
        rsi      = indicators.get("rsi", 0.0)
        upper_bb = indicators.get("upper_bb", 0.0)
        lower_bb = indicators.get("lower_bb", 0.0)
        r1       = indicators.get("r1", 0.0)
        s1       = indicators.get("s1", 0.0)
        # Strike & Entry Greeks (IV & Delta)
        inst = self._strike_selector.get_instrument(symbol) if hasattr(self._strike_selector, "get_instrument") else None
        strike_num = int(inst["strike"]) if (inst and inst.get("strike")) else None
        if not strike_num:
            match = re.search(r"(\d{4,5})(?:CE|PE)$", symbol)
            strike_num = int(match.group(1)) if match else int(round(spot / 50.0) * 50)

        expiry_date = inst.get("expiry") if inst else getattr(self._strike_selector, "last_selected_expiry", None)
        expiry_display = None
        if expiry_date:
            is_rolled = getattr(self._strike_selector, "last_rolled", False)
            roll_note = " (Rolled - Next Expiry)" if is_rolled else ""
            expiry_display = f"{expiry_date.strftime('%d-%b-%Y')}{roll_note}"

        final_premium = fill_price or estimated_ltp or (spot * 0.01)

        greeks = None
        try:
            greeks = calculate_greeks(
                symbol=symbol,
                spot=spot,
                strike=float(strike_num),
                option_type=option_type,
                premium=final_premium,
                candle_time=candle_time,
                expiry_date=expiry_date,
            )
            logger.info(
                "[ENTRY GREEKS] %s %s Strike=%d | Premium=₹%.2f | IV=%.2f%% | Delta=%+.3f | DTE=%.1fd",
                symbol, option_type, strike_num, final_premium, greeks.iv, greeks.delta, greeks.time_to_expiry_days,
            )
        except Exception as exc:
            logger.warning("Could not calculate Greeks for %s: %s", symbol, exc)

        # Unique Trade ID
        ts_part = candle_time.astimezone(IST).strftime('%Y%m%d_%H%M%S')
        id_prefix = f"TRADE_{self._strategy_id}" if self._strategy_id else "TRADE"
        trade_id = f"{id_prefix}_{ts_part}_{option_type}"
        self._current_trade_id = trade_id

        # Persist open position to disk for crash recovery
        if self._state_manager:
            try:
                self._state_manager.record_entry(
                    trade_id=trade_id,
                    symbol=symbol,
                    option_type=option_type,
                    entry_price=fill_price or spot,
                    entry_time=candle_time,
                    qty=self._qty,
                    spot_price=spot,
                    product=self._default_product,
                    strategy_id=self._strategy_id,
                    strategy_name=self._strategy_name,
                )
            except Exception as exc:
                logger.warning("Failed to record entry in state manager: %s", exc)

        # Persist entry to Firestore
        if self._firestore:
            greeks_dict = {
                "iv": greeks.iv,
                "delta": greeks.delta,
                "time_to_expiry_days": greeks.time_to_expiry_days,
            } if greeks else None

            self._firestore.record_entry(
                trade_id=trade_id,
                strategy_name=self._strategy_name,
                symbol=symbol,
                option_type=option_type,
                strike=strike_num,
                spot_price=spot,
                lot_size=self._qty,
                entry_time=candle_time,
                entry_price=fill_price or spot,
                indicators=indicators,
                live_trade=self._live,
                greeks=greeks_dict,
                strategy_id=self._strategy_id,
                strategy_label=self._strategy_label,
                strategy_description=self._strategy_description,
                timeframe_minutes=self._timeframe_minutes,
                portfolio_name=self._portfolio_name,
            )

        iv_val = greeks.iv if greeks else None
        delta_val = greeks.delta if greeks else None

        if option_type == "CE":
            self._notify.ce_entry(
                symbol=symbol, strike=strike_num, spot=spot, qty=self._qty,
                candle_time=candle_time, rsi=rsi, upper_bb=upper_bb, r1=r1,
                entry_price=fill_price,
                iv=iv_val,
                delta=delta_val,
                expiry=expiry_display,
                strategy_id=self._strategy_id,
                strategy_name=self._strategy_name,
                strategy_label=self._strategy_label if self._strategy_id else None,
                timeframe_minutes=self._timeframe_minutes,
                **self._ul_kwargs,
            )
        else:
            self._notify.pe_entry(
                symbol=symbol, strike=strike_num, spot=spot, qty=self._qty,
                candle_time=candle_time, rsi=rsi, lower_bb=lower_bb, s1=s1,
                entry_price=fill_price,
                iv=iv_val,
                delta=delta_val,
                expiry=expiry_display,
                strategy_id=self._strategy_id,
                strategy_name=self._strategy_name,
                strategy_label=self._strategy_label if self._strategy_id else None,
                timeframe_minutes=self._timeframe_minutes,
                **self._ul_kwargs,
            )

    def _fetch_fill_price(self, order_id: str, retries: int = 3, delay_s: float = 0.3) -> float | None:
        """
        Fetch average fill price from Kite order book with brief retries
        so market fills have time to settle in Kite's order API.
        Returns None if no price yet (graceful degradation).
        Raises OrderRejected if the broker rejected or cancelled the order.
        """
        for attempt in range(retries):
            try:
                orders = self._kite.orders()
                for o in orders:
                    if str(o.get("order_id")) == str(order_id):
                        avg = float(o.get("average_price") or 0)
                        if avg > 0:
                            return avg
                        status = str(o.get("status") or "").upper()
                        if status in ("REJECTED", "CANCELLED"):
                            raise OrderRejected(f"order {order_id} {status}: {o.get('status_message') or 'no reason given'}")
            except OrderRejected:
                raise
            except Exception as exc:
                logger.warning("Could not fetch fill price (attempt %d): %s", attempt + 1, exc)
                return None

            if attempt < retries - 1:
                time.sleep(delay_s)
        return None

