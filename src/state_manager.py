"""
src/state_manager.py
====================
Manages persistent runtime state and crash recovery for Nifty Strike Engine.

Lifecycle:
----------
  1. When an option order is placed in the exchange:
     Creates `data/active_position.json` with the active trade details.
  2. When the position exits:
     Removes `data/active_position.json` from disk completely.
  3. On startup/crash recovery:
     - If `data/active_position.json` exists:
       Recovers open position and confirms with broker (Kite) in live mode.
     - If `data/active_position.json` does NOT exist:
       In live mode, queries Kite net positions to verify if any position is open,
       or if a trade was already completed earlier today (via `day_buy_quantity`).
"""

from __future__ import annotations

import json
import re
import logging
import os
import tempfile
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

try:
    import zoneinfo
    IST = zoneinfo.ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")

from src.underlyings import UNDERLYINGS

if TYPE_CHECKING:
    from kiteconnect import KiteConnect
    from src.discord_notifier import DiscordNotifier
    from src.order_manager import OrderManager
    from src.signal_engine import SignalEngine

logger = logging.getLogger(__name__)

# shortcut: engine tags come from ids like strategy_4 -> "strategy4"; pass the portfolio's tags if ids change.
_ENGINE_TAG = re.compile(r"^strategy\d+$")

DEFAULT_STATE_FILE = "data/active_position.json"


class StateManager:
    """
    Persists and recovers active trading state.
    """

    def __init__(self, state_file: str = DEFAULT_STATE_FILE) -> None:
        self.state_file = state_file
        dirname = os.path.dirname(self.state_file)
        if dirname:
            os.makedirs(dirname, exist_ok=True)

    # ------------------------------------------------------------------
    # Disk I/O (Atomic)
    # ------------------------------------------------------------------

    def load_active_position(self) -> dict[str, Any] | None:
        """
        Load active position from disk.
        Returns dict if file exists and is valid, else None.
        """
        if not os.path.exists(self.state_file):
            return None

        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and data.get("symbol"):
                    return data
                return None
        except Exception as exc:
            logger.warning("Failed to read active position file '%s': %s", self.state_file, exc)
            return None

    def save_state(self, state: dict[str, Any]) -> None:
        """Atomically write active position to disk via a temporary file."""
        dirname = os.path.dirname(self.state_file) or "."
        try:
            temp_file = tempfile.NamedTemporaryFile("w", dir=dirname, delete=False, encoding="utf-8")
            json.dump(state, temp_file, indent=2, default=str)
            temp_file.flush()
            temp_file.close()
            os.replace(temp_file.name, self.state_file)
            logger.info("Created active position file: %s", self.state_file)
        except Exception as exc:
            logger.error("Failed to save active position to %s: %s", self.state_file, exc)
            if "temp_file" in locals() and os.path.exists(temp_file.name):
                try:
                    os.remove(temp_file.name)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Position Lifecycle
    # ------------------------------------------------------------------

    def record_entry(
        self,
        trade_id: str,
        symbol: str,
        option_type: str,
        entry_price: float,
        entry_time: datetime,
        qty: int,
        spot_price: float,
        product: str = "MIS",
        strategy_id: str | None = None,
        strategy_name: str | None = None,
    ) -> None:
        """
        Creates active position json file only when a position is placed.
        """
        today_str = datetime.now(tz=IST).strftime("%Y-%m-%d")
        state: dict[str, Any] = {
            "date": today_str,
            "trade_id": trade_id,
            "symbol": symbol,
            "option_type": option_type.upper(),
            "entry_price": float(entry_price),
            "entry_time": entry_time.isoformat(),
            "qty": int(qty),
            "spot_price": float(spot_price),
            "product": str(product or "MIS").upper(),
        }
        if strategy_id:
            state["strategy_id"] = strategy_id
        if strategy_name:
            state["strategy_name"] = strategy_name
        self.save_state(state)

    def record_highest_price(self, highest_price: float) -> None:
        """Save the open position's highest option price, so a restart keeps the trailing stop's ratchet."""
        state = self.load_active_position()
        if state is None:
            return
        state["highest_price"] = float(highest_price)
        self.save_state(state)

    def record_exit(self) -> None:
        """
        Removes the active position json file when a position exits.
        """
        if os.path.exists(self.state_file):
            try:
                os.remove(self.state_file)
                logger.info("Position exited. Removed %s from disk.", self.state_file)
            except Exception as exc:
                logger.warning("Could not remove active position file %s: %s", self.state_file, exc)

    def record_daily_reset(self, new_date: date) -> None:
        """
        Removes any leftover active position file on a new trading day.
        """
        if os.path.exists(self.state_file):
            try:
                os.remove(self.state_file)
                logger.info("New trading day %s. Removed stale %s.", new_date.isoformat(), self.state_file)
            except Exception as exc:
                logger.warning("Could not remove stale %s: %s", self.state_file, exc)

    # ------------------------------------------------------------------
    # Reconciliation & Crash Recovery
    # ------------------------------------------------------------------

    def reconcile(
        self,
        kite: KiteConnect | None,
        order_manager: OrderManager,
        signal_engine: SignalEngine,
        live_mode: bool,
        notifier: DiscordNotifier | None = None,
        adopt_orphans: bool = True,
        check_broker_traded_today: bool = True,
        exclude_symbols: frozenset[str] | set[str] = frozenset(),
        order_tag: str | None = None,
    ) -> dict[str, Any]:
        """
        Reconciles in-memory state with disk and broker positions on startup.

        ``exclude_symbols``: contracts other strategies own (from their state files);
        never adopted here as orphans.
        ``order_tag``: this strategy's Kite order tag. With no state file, today's
        tagged orders rebuild its open position (and mark that it already traded).
        """
        today = datetime.now(tz=IST).date()
        today_str = today.isoformat()
        active_pos = self.load_active_position()

        # --------------------------------------------------------------
        # Case 1: Active position file exists on disk
        # --------------------------------------------------------------
        if active_pos is not None:
            saved_date = active_pos.get("date", "")

            # Stale position from a previous calendar day. Live: NRML positions can survive the night
            # (failed EOD sell, Pi down), so the broker check below decides instead of deleting blind.
            if saved_date != today_str and not (live_mode and kite):
                logger.warning(
                    "Found stale active position from %s on disk. Cleaning up for fresh day %s.",
                    saved_date, today_str,
                )
                self.record_exit()
                signal_engine.restore_state(position=None, trade_today=0, last_reset_date=today)
                order_manager.restore_state(symbol=None, entry_price=None, trade_id=None)
                return {"status": "fresh_day", "trade_today": 0, "open_position": None}

            # File belongs to today!
            symbol = str(active_pos.get("symbol"))
            opt_type = str(active_pos.get("option_type", "CE"))
            entry_price = float(active_pos.get("entry_price", 0.0))
            trade_id = str(active_pos.get("trade_id", f"REC_{today_str}_{opt_type}"))
            qty = int(active_pos.get("qty", order_manager._base_qty))
            product = str(active_pos.get("product") or "MIS").upper()

            if live_mode and kite:
                broker_pos = self._find_broker_open_position(kite, symbol=symbol)
                if broker_pos:
                    # Verified open on Kite! Re-adopt it.
                    broker_sym = broker_pos["tradingsymbol"]
                    # Own qty only: the broker total includes other strategies holding the same contract.
                    broker_qty = min(qty, int(broker_pos["quantity"]))
                    broker_product = str(broker_pos.get("product") or product).upper()
                    broker_fill = float(broker_pos.get("average_price") or broker_pos.get("buy_price") or entry_price)

                    order_manager.restore_state(
                        symbol=broker_sym,
                        entry_price=broker_fill,
                        trade_id=trade_id,
                        qty=broker_qty,
                        product=broker_product,
                    )
                    signal_engine.restore_state(position=opt_type, trade_today=1, last_reset_date=today)

                    recovery_msg = (
                        f"🔄 **Crash Recovery: Position Re-Adopted**\n"
                        f"• Contract: `{broker_sym}` ({opt_type}, {broker_product})\n"
                        f"• Quantity: {broker_qty} units\n"
                        f"• Entry Price: ₹{broker_fill:.2f}\n"
                        f"• Status: Re-linked to active trailing stop & 15:00 EOD exit."
                    )
                    if saved_date != today_str:
                        recovery_msg += f"\n• ⚠️ Held OVERNIGHT from {saved_date}: check it; it exits on the next signal or at EOD today."
                    logger.warning(recovery_msg)
                    if notifier:
                        notifier.info(recovery_msg)

                    return {"status": "recovered_live_position", "trade_today": 1, "symbol": broker_sym}
                elif saved_date != today_str:
                    # Yesterday's position is closed at the broker: a normal fresh day.
                    logger.warning("Stale position %s from %s is closed on broker. Fresh day %s.", symbol, saved_date, today_str)
                    self.record_exit()
                    signal_engine.restore_state(position=None, trade_today=0, last_reset_date=today)
                    order_manager.restore_state(symbol=None, entry_price=None, trade_id=None)
                    return {"status": "fresh_day", "trade_today": 0, "open_position": None}
                else:
                    # File exists but position was closed on broker while offline!
                    logger.warning("Position %s was closed on broker while offline. Removing json file.", symbol)
                    self.record_exit()
                    signal_engine.restore_state(position=None, trade_today=1, last_reset_date=today)
                    order_manager.restore_state(symbol=None, entry_price=None, trade_id=None)

                    offline_exit_msg = (
                        f"⚠️ **Crash Recovery: Position Closed Externally**\n"
                        f"• Contract `{symbol}` closed on broker while engine was offline.\n"
                        f"• Removed active position file; `trade_today` preserved as 1."
                    )
                    if notifier:
                        notifier.info(offline_exit_msg)

                    return {"status": "closed_externally", "trade_today": 1, "open_position": None}

            else:
                # Simulation Mode
                order_manager.restore_state(
                    symbol=symbol,
                    entry_price=entry_price,
                    trade_id=trade_id,
                    qty=qty,
                    product=product,
                )
                signal_engine.restore_state(position=opt_type, trade_today=1, last_reset_date=today)
                logger.info("Restored simulated position from disk: %s (entry=%.2f)", symbol, entry_price)
                return {"status": "recovered_simulation_position", "trade_today": 1, "symbol": symbol}

        # --------------------------------------------------------------
        # Case 2: No active position file exists on disk
        # --------------------------------------------------------------
        if live_mode and kite:
            tagged = self._tagged_net_positions(kite)

            # State file lost: rebuild this strategy's own position from its tagged orders
            for sym, t in tagged.get(order_tag or "", {}).items():
                broker_pos = self._find_broker_open_position(kite, symbol=sym) if t["qty"] > 0 else None
                if broker_pos:
                    qty = min(t["qty"], int(broker_pos["quantity"]))
                    opt_type = "CE" if sym.endswith("CE") else "PE"
                    product = str(broker_pos.get("product") or "MIS").upper()
                    trade_id = f"TAG_{order_tag}_{today_str}_{opt_type}"
                    order_manager.restore_state(symbol=sym, entry_price=t["price"], trade_id=trade_id, qty=qty, product=product)
                    signal_engine.restore_state(position=opt_type, trade_today=1, last_reset_date=today)
                    self.record_entry(trade_id=trade_id, symbol=sym, option_type=opt_type, entry_price=t["price"],
                                      entry_time=datetime.now(tz=IST), qty=qty, spot_price=0.0, product=product)
                    msg = (
                        f"🔄 **Position Rebuilt From Tagged Orders**\n"
                        f"• Contract: `{sym}` ({opt_type}, {product}, qty={qty}, avg=₹{t['price']:.2f})\n"
                        f"• Tag `{order_tag}`; state file was missing. Re-created {self.state_file}."
                    )
                    logger.warning(msg)
                    if notifier:
                        notifier.info(msg)
                    return {"status": "recovered_from_tagged_orders", "trade_today": 1, "symbol": sym}

            # Never adopt a contract another strategy's tagged orders still hold
            exclude_symbols = set(exclude_symbols) | {
                sym for tag, held in tagged.items() if tag != order_tag
                for sym, t in held.items() if t["qty"] > 0
            }

            # Check if broker has an open position (e.g. orphan position)
            broker_pos = self._find_broker_open_position(kite, exclude=exclude_symbols) if adopt_orphans else None
            if broker_pos:
                broker_sym = broker_pos["tradingsymbol"]
                broker_qty = int(broker_pos["quantity"])
                broker_product = str(broker_pos.get("product") or "MIS").upper()
                opt_type = "CE" if broker_sym.endswith("CE") else "PE"
                broker_fill = float(broker_pos.get("average_price") or broker_pos.get("buy_price") or 0.0)
                trade_id = f"ORPHAN_{today_str}_{opt_type}"

                order_manager.restore_state(
                    symbol=broker_sym,
                    entry_price=broker_fill,
                    trade_id=trade_id,
                    qty=broker_qty,
                    product=broker_product,
                )
                signal_engine.restore_state(position=opt_type, trade_today=1, last_reset_date=today)

                # Create the active position file now that it is adopted
                self.record_entry(
                    trade_id=trade_id,
                    symbol=broker_sym,
                    option_type=opt_type,
                    entry_price=broker_fill,
                    entry_time=datetime.now(tz=IST),
                    qty=broker_qty,
                    spot_price=0.0,
                    product=broker_product,
                )

                orphan_msg = (
                    f"🔄 **Orphan Position Discovered on Broker**\n"
                    f"• Contract: `{broker_sym}` ({opt_type}, {broker_product})\n"
                    f"• Adopted into engine management. Created {self.state_file}."
                )
                logger.warning(orphan_msg)
                if notifier:
                    notifier.info(orphan_msg)

                return {"status": "orphan_position_adopted", "trade_today": 1, "symbol": broker_sym}

            # No open position on broker: check if a trade completed earlier today
            traded_today = self._has_broker_traded_today(kite) if check_broker_traded_today else False
            traded_today = traded_today or bool(tagged.get(order_tag or ""))
            trade_today_val = 1 if traded_today else 0

            signal_engine.restore_state(position=None, trade_today=trade_today_val, last_reset_date=today)
            order_manager.restore_state(symbol=None, entry_price=None, trade_id=None)
            logger.info("No active position file. Broker status: traded_today=%s", traded_today)
            return {"status": "synced", "trade_today": trade_today_val, "open_position": None}

        # Simulation mode and no file
        signal_engine.restore_state(position=None, trade_today=0, last_reset_date=today)
        order_manager.restore_state(symbol=None, entry_price=None, trade_id=None)
        return {"status": "clean", "trade_today": 0, "open_position": None}

    # ------------------------------------------------------------------
    # Broker Inspection Helpers
    # ------------------------------------------------------------------

    def _find_broker_open_position(
        self, kite: KiteConnect, symbol: str | None = None, exclude: frozenset[str] | set[str] = frozenset()
    ) -> dict[str, Any] | None:
        """Inspects Kite net positions for an open option (NIFTY for blind scans, any supported underlying for a named symbol)."""
        try:
            positions_data = kite.positions()
            net_positions = positions_data.get("net", [])
            for pos in net_positions:
                qty = int(pos.get("quantity", 0))
                sym = str(pos.get("tradingsymbol", ""))
                product = str(pos.get("product", ""))
                # A named symbol (our own recorded position) may be any supported underlying; a blind scan stays NIFTY-only.
                prefixes = tuple(UNDERLYINGS) if symbol else ("NIFTY",)
                if qty > 0 and sym.startswith(prefixes) and (sym.endswith("CE") or sym.endswith("PE")):
                    if (symbol and sym != symbol) or sym in exclude:
                        continue
                    logger.info("Found open broker position: %s (qty=%d product=%s)", sym, qty, product)
                    return pos
        except Exception as exc:
            logger.error("Failed to query Kite positions: %s", exc)
        return None

    def _tagged_net_positions(self, kite: KiteConnect) -> dict[str, dict[str, dict[str, float]]]:
        """Today's filled orders by tag: ``{tag: {symbol: {"qty": bought - sold, "price": avg buy}}}``."""
        out: dict[str, dict[str, dict[str, float]]] = {}
        try:
            orders = kite.orders() or []
        except Exception as exc:
            logger.error("Failed to read Kite order book for tagged recovery: %s", exc)
            return out
        for o in orders:
            filled = int(o.get("filled_quantity") or 0)
            # Kite may keep our tag in `tag` or only in the `tags` list (next to its own, e.g. "mktp").
            tags = {t for t in [o.get("tag"), *(o.get("tags") or [])] if t and _ENGINE_TAG.match(str(t))}
            for tag in tags if filled > 0 else ():
                held = out.setdefault(tag, {}).setdefault(str(o.get("tradingsymbol")), {"qty": 0, "price": 0.0})
                if str(o.get("transaction_type")).upper() == "BUY":
                    held["qty"] += filled
                    held["price"] = float(o.get("average_price") or held["price"])
                else:
                    held["qty"] -= filled
        return out

    def _has_broker_traded_today(self, kite: KiteConnect) -> bool:
        """Checks if a NIFTY option trade was already executed and closed today on Kite."""
        try:
            positions_data = kite.positions()
            net_positions = positions_data.get("net", [])
            for pos in net_positions:
                sym = str(pos.get("tradingsymbol", ""))
                buy_qty = int(pos.get("day_buy_quantity") or pos.get("buy_quantity") or 0)
                if buy_qty > 0 and sym.startswith("NIFTY") and (sym.endswith("CE") or sym.endswith("PE")):
                    logger.info("Found completed trade on broker today: %s (buy_qty=%d)", sym, buy_qty)
                    return True
        except Exception as exc:
            logger.error("Failed to check broker trade history: %s", exc)
        return False
