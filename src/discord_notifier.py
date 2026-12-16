"""
src/discord_notifier.py
=======================
Sends rich embed messages to a Discord webhook for all trade events.

Embed colours
-------------
  CE Entry  : 0x00C851  (green)
  PE Entry  : 0xFF4444  (red)
  ST Exit   : 0xFFBB33  (amber)
  EOD Exit  : 0x33B5E5  (blue)
  Profit    : 0x10B981  (emerald green)
  Loss      : 0xF43F5E  (rose red)
  Error     : 0x8B0000  (dark red)
  Info      : 0x888888  (grey)
"""

from __future__ import annotations
from src.formatting import rs

import logging
import queue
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

import requests

from src.formatting import rs

logger = logging.getLogger(__name__)

# Embed colour constants
_COLOR = {
    "ce_entry":  0x00C851,
    "pe_entry":  0xFF4444,
    "st_exit":   0xFFBB33,
    "eod_exit":  0x33B5E5,
    "profit":    0x10B981,
    "loss":      0xF43F5E,
    "error":     0x8B0000,
    "info":      0x888888,
    "holiday":   0xF59E0B,
}


def _format_strategy_badge(
    strategy_id: str | None = None,
    strategy_name: str | None = None,
    strategy_label: str | None = None,
    timeframe_minutes: int | None = None,
) -> str | None:
    """Build a concise human-readable strategy string for Discord embeds."""
    display = strategy_label or strategy_name or strategy_id
    if not display:
        return None
    parts = [f"**{display}**"]
    meta = []
    if strategy_id and strategy_id not in display:
        meta.append(strategy_id)
    if strategy_name and strategy_name not in display:
        meta.append(strategy_name)
    if timeframe_minutes is not None:
        meta.append(f"{timeframe_minutes}m")
    if meta:
        parts.append(f"(`{' | '.join(meta)}`)")
    return " ".join(parts)


class DiscordNotifier:
    """
    Formats and delivers structured Discord webhook embeds asynchronously
    via an internal queue and background daemon worker thread.

    Parameters
    ----------
    webhook_url : str
        Full Discord webhook URL.
    live_order_placement : bool
        Included in every message footer so it is always visible.
    """

    def __init__(self, webhook_url: str, live_order_placement: bool = False, lot_size: int = 65) -> None:
        self._url   = webhook_url.strip() if webhook_url else ""
        self._live  = live_order_placement
        self._lot_size = lot_size  # units per lot (settings trade.lot_size), for "N lot" labels
        self._queue: queue.Queue[dict | None] = queue.Queue(maxsize=1000)
        self._session = requests.Session()

        # Background worker for asynchronous HTTP delivery
        self._worker_thread: threading.Thread | None = None
        if self._url:
            self._worker_thread = threading.Thread(
                target=self._worker,
                name="DiscordWebhookWorker",
                daemon=True,
            )
            self._worker_thread.start()

    # ------------------------------------------------------------------
    # Public notification methods
    # ------------------------------------------------------------------

    def ce_entry(
        self,
        symbol: str,
        strike: int,
        spot: float,
        qty: int,
        candle_time: datetime,
        rsi: float,
        upper_bb: float,
        r1: float,
        entry_price: float | None = None,
        iv: float | None = None,
        delta: float | None = None,
        expiry: str | None = None,
        strategy_id: str | None = None,
        strategy_name: str | None = None,
        strategy_label: str | None = None,
        timeframe_minutes: int | None = None,
        underlying: str = "NIFTY",
    ) -> None:
        fields: list[tuple[str, str, bool]] = []
        strat_badge = _format_strategy_badge(
            strategy_id=strategy_id,
            strategy_name=strategy_name,
            strategy_label=strategy_label,
            timeframe_minutes=timeframe_minutes,
        )
        if strat_badge:
            fields.append(("Strategy", strat_badge, False))
        fields.append(("Contract", symbol, True))
        if expiry:
            fields.append(("Expiry", str(expiry), True))
        fields.extend([
            (f"{underlying} Spot", f"{rs(spot, 2)}", True),
            ("Lot Size", f"{qty} units ({qty // self._lot_size} lot)" if qty >= self._lot_size else f"{qty} units", True),
        ])
        if entry_price is not None:
            margin = entry_price * qty
            fields.extend([
                ("Entry Premium", f"{rs(entry_price, 2)}", True),
                ("Margin Used", f"{rs(margin, 2)}", True),
            ])
        if iv is not None and delta is not None:
            fields.append(("Greeks (IV / Delta)", f"IV: **{iv:.1f}%** | Δ: **{delta:+.3f}**", True))
        fields.extend([
            ("RSI (14)", f"{rsi:.1f}", True),
            ("Upper BB", f"{rs(upper_bb, 2)}", True),
            ("Pivot R1", f"{rs(r1, 2)}", True),
            ("Trigger Time", _fmt_time(candle_time), True),
        ])

        title_tag = strategy_label or strategy_name
        title = (
            f"🚀 [{title_tag}] Long CE Position Opened (Call Buy)"
            if title_tag
            else "🚀 Long CE Position Opened (Call Buy)"
        )
        self._send(
            color=_COLOR["ce_entry"],
            title=title,
            fields=fields,
        )

    def pe_entry(
        self,
        symbol: str,
        strike: int,
        spot: float,
        qty: int,
        candle_time: datetime,
        rsi: float,
        lower_bb: float,
        s1: float,
        entry_price: float | None = None,
        iv: float | None = None,
        delta: float | None = None,
        expiry: str | None = None,
        strategy_id: str | None = None,
        strategy_name: str | None = None,
        strategy_label: str | None = None,
        timeframe_minutes: int | None = None,
        underlying: str = "NIFTY",
    ) -> None:
        fields: list[tuple[str, str, bool]] = []
        strat_badge = _format_strategy_badge(
            strategy_id=strategy_id,
            strategy_name=strategy_name,
            strategy_label=strategy_label,
            timeframe_minutes=timeframe_minutes,
        )
        if strat_badge:
            fields.append(("Strategy", strat_badge, False))
        fields.append(("Contract", symbol, True))
        if expiry:
            fields.append(("Expiry", str(expiry), True))
        fields.extend([
            (f"{underlying} Spot", f"{rs(spot, 2)}", True),
            ("Lot Size", f"{qty} units ({qty // self._lot_size} lot)" if qty >= self._lot_size else f"{qty} units", True),
        ])
        if entry_price is not None:
            margin = entry_price * qty
            fields.extend([
                ("Entry Premium", f"{rs(entry_price, 2)}", True),
                ("Margin Used", f"{rs(margin, 2)}", True),
            ])
        if iv is not None and delta is not None:
            fields.append(("Greeks (IV / Delta)", f"IV: **{iv:.1f}%** | Δ: **{delta:+.3f}**", True))
        fields.extend([
            ("RSI (14)", f"{rsi:.1f}", True),
            ("Lower BB", f"{rs(lower_bb, 2)}", True),
            ("Pivot S1", f"{rs(s1, 2)}", True),
            ("Trigger Time", _fmt_time(candle_time), True),
        ])

        title_tag = strategy_label or strategy_name
        title = (
            f"📉 [{title_tag}] Long PE Position Opened (Put Buy)"
            if title_tag
            else "📉 Long PE Position Opened (Put Buy)"
        )
        self._send(
            color=_COLOR["pe_entry"],
            title=title,
            fields=fields,
        )

    def exit_signal(
        self,
        symbol: str,
        reason: str,
        entry_price: float | None,
        exit_price: float,
        candle_time: datetime,
        qty: int = 65,
        charges: dict[str, float] | None = None,
        strategy_id: str | None = None,
        strategy_name: str | None = None,
        strategy_label: str | None = None,
    ) -> None:
        pnl = None
        pnl_str = "N/A"
        pnl_display = "N/A"
        roi_str = "N/A"
        pts_str = "N/A"
        color = _COLOR["eod_exit"] if "EOD" in reason else _COLOR["st_exit"]

        if entry_price is not None and entry_price > 0:
            pts = exit_price - entry_price
            gross_pnl = round(pts * qty, 2)
            total_charges = round(charges.get("total", 0.0), 2) if charges else 0.0
            pnl = round(gross_pnl - total_charges, 2)
            pts_str = f"{pts:+.2f} pts"
            roi = (pnl / (entry_price * qty)) * 100
            pnl_str = f"{rs(pnl, 2, sign=True)}"
            pnl_display = (
                f"**{pnl_str}** (Gross: {rs(gross_pnl, 2, sign=True)})"
                if charges
                else f"**{pnl_str}**"
            )
            roi_str = f"{roi:+.1f}%"
            color = _COLOR["profit"] if pnl >= 0 else _COLOR["loss"]

        title_tag = strategy_label or strategy_name
        prefix = f"[{title_tag}] " if title_tag else ""
        title = f"🚪 {prefix}Position Closed"
        if pnl is not None:
            if pnl > 0:
                title = f"🟢 {prefix}Trade Closed: PROFIT {rs(pnl, 2, sign=True)} ({roi_str})"
            else:
                title = f"🔴 {prefix}Trade Closed: LOSS {rs(pnl, 2, sign=True)} ({roi_str})"

        fields: list[tuple[str, str, bool]] = []
        strat_badge = _format_strategy_badge(
            strategy_id=strategy_id,
            strategy_name=strategy_name,
            strategy_label=strategy_label,
        )
        if strat_badge:
            fields.append(("Strategy", strat_badge, False))
        fields.extend([
            ("Contract", symbol, True),
            ("Exit Reason", reason, True),
            ("Net Trade P&L", pnl_display, True),
            ("Entry Premium", f"{rs(entry_price, 2)}" if entry_price else "N/A", True),
            ("Exit Premium", f"{rs(exit_price, 2)}", True),
            ("Points Captured", pts_str, True),
            ("ROI on Margin", roi_str, True),
            ("Quantity", f"{qty} units", True),
            ("Exit Time", _fmt_time(candle_time), True),
        ])

        if charges:
            total_chg = round(charges.get("total", 0.0), 2)
            fee_lines = (
                f"• **Brokerage:** {rs(charges.get('brokerage', 0.0), 2)}\n"
                f"• **STT:** {rs(charges.get('stt', 0.0), 2)}\n"
                f"• **Exchange Txn Fee:** {rs(charges.get('exchange', 0.0), 2)}\n"
                f"• **SEBI Turnover Fee:** {rs(charges.get('sebi', 0.0), 2)}\n"
                f"• **Stamp Duty:** {rs(charges.get('stamp', 0.0), 2)}\n"
                f"• **GST (18%):** {rs(charges.get('gst', 0.0), 2)}"
            )
            fields.append((f"Fee Structure (Total: {rs(total_chg, 2)})", fee_lines, False))

        self._send(
            color=color,
            title=title,
            fields=fields,
        )

    def margin_insufficient(
        self,
        symbol: str,
        side: str,
        required_margin: float,
        available_balance: float,
        qty: int,
        strategy_label: str | None = None,
    ) -> None:
        shortfall = max(0.0, required_margin - available_balance)
        fields: list[tuple[str, str, bool]] = []
        if strategy_label:
            fields.append(("Strategy", f"**{strategy_label}**", False))
        fields.extend([
            ("Contract", symbol, True),
            ("Order", f"{side} (MARKET)", True),
            ("Quantity", f"{qty} units", True),
            ("Required Margin", f"{rs(required_margin, 2)}", True),
            ("Available Cash", f"{rs(available_balance, 2)}", True),
            ("Shortfall", f"{rs(shortfall, 2)}", True),
            ("Action", "Order was not sent to the exchange. No retries: this strategy's orders are paused for the rest of today. "
                       "Check the position in Kite and act manually.", False),
        ])
        prefix = f"[{strategy_label}] " if strategy_label else ""
        self._send(
            color=_COLOR["error"],
            title=f"❌ {prefix}{side} Order NOT Sent: Insufficient Funds",
            fields=fields,
        )

    def morning_briefing(
        self,
        user_id: str,
        mode: str,
        lot_size: int,
        timeframe: int,
        entry_cutoff: str,
        eod_exit: str,
        available_cash: float | None = None,
        prev_close: float | None = None,
        pivot: float | None = None,
        r1: float | None = None,
        s1: float | None = None,
        active_strategies: list[str] | None = None,
    ) -> None:
        """Sends the 09:14 AM morning briefing embed right before market open."""
        cash_str = f"{rs(available_cash, 2)}" if available_cash is not None else "N/A (Simulation)"
        pivots_str = (
            f"**P:** {rs(pivot, 2)}  |  **R1:** {rs(r1, 2)}  |  **S1:** {rs(s1, 2)}"
            if (pivot is not None and r1 is not None and s1 is not None)
            else "Awaiting market data"
        )
        prev_close_str = f"{rs(prev_close, 2)}" if prev_close else "N/A"

        fields = [
            ("Broker Auth", f"User: `{user_id}` (Token Valid ✅)", True),
            ("Trading Mode", f"**{mode}** ({lot_size} units / 1 lot)", True),
            ("Cash Available", cash_str, True),
            ("NIFTY Prev Close", prev_close_str, True),
            ("Daily Pivots", pivots_str, False),
            (
                "Execution Parameters",
                f"• Timeframe: **{timeframe}m Candle Builder Armed** ✅\n"
                f"• Cutoff Time: {entry_cutoff} IST (No new entries after)\n"
                f"• Hard EOD Exit: {eod_exit} IST sharp\n"
                f"• Risk Rules: Max 1 Trade/Day per Strategy • Trailing Supertrend Stop",
                False,
            ),
        ]
        if active_strategies:
            fields.append((
                f"Active Portfolio Strategies ({len(active_strategies)})",
                "\n".join(f"• {s}" for s in active_strategies),
                False,
            ))

        self._send(
            color=_COLOR["eod_exit"],
            title="🛡️ Nifty Strike Engine — System Armed & Ready",
            fields=fields,
        )

    def eod_summary(
        self,
        date_str: str,
        signals_evaluated: int,
        trades_taken_str: str,
        day_range_str: str,
        next_session_str: str = "tomorrow 08:50 AM IST",
    ) -> None:
        """Sends the 15:30 PM EOD market close summary embed."""
        fields = [
            ("Date", date_str, True),
            ("Market Status", "Closed (15:30 IST)", True),
            ("Signals Evaluated", f"{signals_evaluated} candles", True),
            ("Trades Taken", trades_taken_str, False),
            ("NIFTY Day Range", day_range_str, True),
            ("Bot Status", f"Entering standby until {next_session_str}", False),
        ]

        self._send(
            color=_COLOR["eod_exit"],
            title="📊 Nifty Strike Engine — EOD Session Summary",
            fields=fields,
        )

    def market_holiday(
        self,
        holiday_name: str,
        date_str: str,
        day_name: str,
        next_session: str,
    ) -> None:
        """Sends a market holiday alert embed to Discord."""
        fields = [
            ("Date", f"**{date_str} ({day_name})**", True),
            ("Holiday / Occasion", f"**{holiday_name}**", True),
            ("Market Status", "🛑 **Exchanges Closed (NSE / BSE)**", False),
            (
                "Engine Action",
                "• WebSocket tick stream connection bypassed.\n"
                "• Automated order placement suspended.\n"
                "• Engine in low-power standby mode.",
                False,
            ),
            ("Next Trading Session", f"🗓️ **{next_session} at 09:14 IST**", False),
        ]
        self._send(
            color=_COLOR["holiday"],
            title="🏖️ Nifty Strike Engine — Market Holiday Standby",
            fields=fields,
        )

    def auth_success(
        self,
        user_id: str,
        message: str = "Daily access token generated and saved to .env",
        service_status: str = "Restarting nifty-strike-engine service to apply token",
    ) -> None:
        """Sends an authentication success embed to Discord."""
        now_str = datetime.now(tz=IST).strftime("%H:%M:%S IST")
        fields = [
            ("Broker User ID", f"`{user_id}` (Token Active ✅)", True),
            ("Auth Status", "Success ✅", True),
            ("Time", now_str, True),
            ("Token Storage", message, False),
            ("Engine Action", service_status, False),
            ("Schedule", "Standby until 09:14 IST briefing • Market open 09:15 IST", False),
        ]
        self._send(
            color=_COLOR["profit"],
            title="🔑 Zerodha Morning Authentication Successful",
            fields=fields,
        )

    def auth_failure(
        self,
        user_id: str,
        error: str,
    ) -> None:
        """Sends an authentication failure embed to Discord."""
        now_str = datetime.now(tz=IST).strftime("%H:%M:%S IST")
        fields = [
            ("Broker User ID", f"`{user_id}`", True),
            ("Auth Status", "Failed ❌", True),
            ("Time", now_str, True),
            ("Error Details", f"```{error[:300]}```", False),
            ("Action Required", "Check TOTP secret & credentials in .env or run auto_login.py manually.", False),
        ]
        self._send(
            color=_COLOR["error"],
            title="❌ Zerodha Morning Authentication Failed",
            fields=fields,
        )

    def sizing_recommendation(
        self,
        headline: str,
        current_lots: int,
        recommended_lots: int,
        action: str,
        total_trades: int,
        win_rate: float,
        net_pnl: float,
        current_equity: float,
        drawdown_pct: float,
        reason: str,
    ) -> None:
        """Sends rich position sizing recommendation alert to Discord."""
        color = _COLOR["profit"] if action == "SCALE_UP" else (_COLOR["loss"] if action == "STEP_DOWN" else _COLOR["info"])
        fields = [
            ("Current Size", f"{current_lots} lot(s) ({current_lots * self._lot_size} units)", True),
            ("Recommended Size", f"**{recommended_lots} lot(s)** ({recommended_lots * self._lot_size} units)", True),
            ("Action", f"**{action}**", True),
            ("Track Record", f"{total_trades} trades (Win Rate: {win_rate:.1f}%)", True),
            ("Net Profit / Equity", f"{rs(net_pnl, 2, sign=True)} (Eq: {rs(current_equity, 2)})", True),
            ("Current Drawdown", f"{drawdown_pct:.1f}% from peak", True),
            ("Guidance", reason, False),
        ]
        self._send(
            color=color,
            title=f"📊 Sizing Recommendation: {headline}",
            fields=fields,
        )

    def error(self, message: str) -> None:
        self._send(
            color=_COLOR["error"],
            title="🚨 Error Alert",
            fields=[("Detail", message, False)],
        )

    def info(self, message: str) -> None:
        self._send(
            color=_COLOR["info"],
            title="ℹ️ System Notification",
            fields=[("Message", message, False)],
        )

    # ------------------------------------------------------------------
    # Asynchronous Delivery & Lifecycle
    # ------------------------------------------------------------------

    def flush(self, timeout: float = 5.0) -> None:
        """Waits until all queued notifications are delivered (up to timeout seconds)."""
        if self._url and self._worker_thread and self._worker_thread.is_alive():
            try:
                self._queue.join()
            except Exception:
                pass

    def stop(self, timeout: float = 2.0) -> None:
        """Flushes pending messages and stops the background worker thread."""
        if self._url and self._worker_thread and self._worker_thread.is_alive():
            self._queue.put(None)
            self._worker_thread.join(timeout=timeout)

    def _send(self, color: int, title: str, fields: list[tuple[str, str, bool]]) -> None:
        """Enqueue a Discord embed payload for non-blocking background delivery."""
        if not self._url:
            logger.debug("Discord webhook URL not configured; message dropped.")
            return

        payload = {
            "embeds": [
                {
                    "title":  title,
                    "color":  color,
                    "fields": [
                        {"name": name, "value": str(value), "inline": inline}
                        for name, value, inline in fields
                    ],
                    "footer": {
                        "text": f"Nifty Strike Engine • Mode: {'LIVE' if self._live else 'SIMULATION'}",
                    },
                    "timestamp": datetime.now(tz=IST).isoformat(),
                }
            ]
        }

        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            logger.warning("Discord notification queue is full (1000 items). Dropping message: %s", title)

    def _worker(self) -> None:
        """Background worker thread consuming and delivering Discord webhook payloads."""
        while True:
            payload = self._queue.get()
            if payload is None:
                # Poison pill sent by stop()
                self._queue.task_done()
                break

            try:
                resp = self._session.post(self._url, json=payload, timeout=8)
                if resp.status_code == 429:
                    # Discord rate-limit backoff handling
                    try:
                        retry_after = float(resp.json().get("retry_after", 1.0))
                    except Exception:
                        retry_after = 1.0
                    logger.warning("Discord webhook rate-limited. Backing off for %.2fs...", retry_after)
                    time.sleep(retry_after)
                    # Retry once after backoff
                    self._session.post(self._url, json=payload, timeout=8)
                elif resp.status_code not in (200, 204):
                    logger.warning(
                        "Discord webhook returned HTTP %d: %s",
                        resp.status_code, resp.text,
                    )
            except Exception as exc:
                logger.warning("Failed to deliver Discord notification: %s", exc)
            finally:
                self._queue.task_done()


def _fmt_time(dt: datetime) -> str:
    """Format datetime as 'HH:MM IST'."""
    try:
        ist_dt = dt.astimezone(IST)
    except Exception:
        ist_dt = dt
    return ist_dt.strftime("%H:%M IST")
