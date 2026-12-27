"""Telegram notification formatter & HTTP client for SMC Hybrid London (V4 H1-Core).

Supports 4 distinct alert templates tagged with ``[V4-LDN]`` (or ``[V4-PAPER]`` when
``paper_mode = true``):
1. NEW PENDING: Full manual limit order ticket with Thai & IC Markets Server timestamps,
   context source, trigger type + metadata badges (``[PRIORITY PULLBACK]``, ``[IFVG EDGE]``,
   ``[H1 Grade A]``), Entry / SL ($ & points) / TP 4.0R (No BE), Suggested Lot + Planned Risk
   (USC & % of allocated capital), ``MT5 Comment: V4``, Auto-Cancel rules (4h or
   ``MissedBoat > 2.5R``), and mandatory ``NEWS GUARD`` reminder.
2. CANCEL PENDING: C1–C4 reason breakdown, original Entry price, and immediate MT5 limit
   order deletion instruction.
3. ACTIVE / CLOSED SUMMARY: Concise fill detection and SL/TP close summaries with R-multiple
   and Journal logging reminder.
4. TEST CONNECTION: Short connectivity check message for ``--test-telegram``.
"""

from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

import requests

from src.strategy_v4 import (
    CANCEL_C1_MISSED_BOAT,
    CANCEL_C2_INVALID_SL,
    CANCEL_C3_EXPIRED,
    CANCEL_C4_ROLLOVER,
    EVENT_CANCEL_PENDING,
    EVENT_NEW_PENDING,
    EVENT_ORDER_FILLED,
    EVENT_TRADE_CLOSED_SL,
    EVENT_TRADE_CLOSED_TP,
    MT5_COMMENT,
    NEWS_GUARD_TEXT,
    STRATEGY_TAG,
    StrategyEvent,
    normalize_price,
)
from src.time_utils import TimestampInput, now_server_time, to_server_time


LIVE_TAG = STRATEGY_TAG  # "[V4-LDN]"
PAPER_TAG = "[V4-PAPER]"
TH_TZ = ZoneInfo("Asia/Bangkok")
TELEGRAM_API_BASE_URL = "https://api.telegram.org"

CANCEL_REASON_LABELS: dict[str, str] = {
    CANCEL_C1_MISSED_BOAT: "C1 (MissedBoat — Price reached >= 2.5R / TP before filling)",
    CANCEL_C2_INVALID_SL: "C2 (InvalidSL — Closed M15 candle broke beyond SL)",
    CANCEL_C3_EXPIRED: "C3 (Expired — Unfilled >= 4 hours)",
    CANCEL_C4_ROLLOVER: "C4 (Rollover — Server Time reached 23:00)",
}


class TelegramNotifyError(RuntimeError):
    """Raised when Telegram configuration is missing or Bot API delivery fails."""


def get_strategy_tag(paper_mode: bool = False) -> str:
    """Return ``[V4-PAPER]`` when ``paper_mode`` is True, otherwise ``[V4-LDN]``."""
    return PAPER_TAG if bool(paper_mode) else LIVE_TAG


def format_dual_timestamps(timestamp: Optional[TimestampInput] = None) -> tuple[str, str, datetime]:
    """Return ``(thai_time_str, server_time_str, server_dt)`` from any timestamp input."""
    server_dt = to_server_time(timestamp) if timestamp is not None else now_server_time()
    thai_dt = server_dt.astimezone(TH_TZ)
    return (
        thai_dt.strftime("%Y-%m-%d %H:%M TH"),
        server_dt.strftime("%Y-%m-%d %H:%M Server"),
        server_dt,
    )


def _format_symbol_label(symbol: str, broker_symbol: Optional[str] = None) -> str:
    sym = str(symbol).strip()
    brk = str(broker_symbol or "").strip()
    if brk and brk != sym:
        return f"{sym} ({brk})"
    return sym


def _format_price(value: float, digits: int) -> str:
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"Price must be finite, got {value!r}")
    clean_digits = max(0, int(digits))
    rounded = normalize_price(num, clean_digits)
    return f"{rounded:.{clean_digits}f}"


def _is_dollar_quoted(symbol: str, digits: int) -> bool:
    sym_upper = symbol.upper()
    if digits <= 3 and any(
        token in sym_upper for token in ("XAU", "XAG", "OIL", "XTI", "XBR", "BTC")
    ):
        return True
    if digits <= 2 and sym_upper.endswith("USD"):
        return True
    return False


def _format_sl_distance(risk_dist: float, symbol: str, digits: int) -> str:
    clean_digits = max(0, int(digits))
    points = int(round(abs(risk_dist) * (10 ** clean_digits)))
    price_dist = _format_price(abs(risk_dist), clean_digits)
    if _is_dollar_quoted(symbol, clean_digits):
        return f"${price_dist} / {points} pts"
    return f"{price_dist} / {points} pts"


def _format_balance_amount(amount: float) -> str:
    if abs(amount - round(amount)) < 1e-6:
        return f"{int(round(amount)):,}"
    return f"{amount:,.2f}"


def collect_signal_badges(order: Mapping[str, Any]) -> list[str]:
    """Collect ordered metadata badges including ``[PRIORITY PULLBACK]``, ``[IFVG EDGE]``, and ``[H1 Grade A]``."""
    raw_badges = [str(b) for b in (order.get("badges") or []) if str(b).strip()]
    badges: list[str] = []

    if order.get("priority_pullback") or "[PRIORITY PULLBACK]" in raw_badges:
        badges.append("[PRIORITY PULLBACK]")
    if order.get("ifvg_edge") or "[IFVG EDGE]" in raw_badges:
        badges.append("[IFVG EDGE]")
    if order.get("struct_grade") == "GradeA_SweepBOS" or "[H1 Grade A]" in raw_badges:
        badges.append("[H1 Grade A]")

    for extra in raw_badges:
        if extra not in badges:
            badges.append(extra)

    return badges


def format_new_pending(
    event: StrategyEvent,
    account_balance: float = 1500.0,
    paper_mode_override: Optional[bool] = None,
) -> str:
    """Format message (a) NEW PENDING alert for manual MT5 Limit order placement."""
    if not event.order:
        raise ValueError("NEW_PENDING event requires a non-empty 'order' payload.")

    order = event.order
    is_paper = (
        bool(paper_mode_override)
        if paper_mode_override is not None
        else bool(event.paper_mode or order.get("paper_mode", False))
    )
    tag = get_strategy_tag(is_paper)
    sym_label = _format_symbol_label(event.symbol, event.broker_symbol or order.get("broker_symbol"))

    direction = str(order.get("direction") or event.direction or "BUY").upper()
    order_type = str(order.get("order_type") or f"{direction} LIMIT").upper()
    digits = int(order.get("digits", 2))

    entry = float(order["entry"])
    sl = float(order["sl"])
    tp = float(order["tp"])
    risk_dist = float(order.get("risk_dist", abs(entry - sl)))
    target_rr = float(order.get("target_rr", order.get("actual_rr", 4.0)))

    context_source = str(order.get("watch_source") or "UNKNOWN")
    trigger_type = str(order.get("trigger_type") or "UNKNOWN")
    badges = collect_signal_badges(order)
    badge_suffix = f" {' '.join(badges)}" if badges else ""

    ts_raw = order.get("created_at_server") or event.timestamp_server
    th_str, srv_str, srv_dt = format_dual_timestamps(ts_raw)

    expiry_srv_dt = srv_dt + timedelta(hours=4)
    expiry_th_dt = expiry_srv_dt.astimezone(TH_TZ)
    missed_boat_price = (
        entry + 2.5 * risk_dist if direction == "BUY" else entry - 2.5 * risk_dist
    )

    lot_size = float(order.get("lot_size", 0.01))
    planned_risk = float(order.get("planned_risk_usc", 0.0))
    currency = str(order.get("account_currency", "USC"))
    effective_balance = float(order.get("account_balance", account_balance))
    if effective_balance > 0:
        risk_pct = round((planned_risk / effective_balance) * 100.0, 2)
    else:
        risk_pct = float(order.get("risk_percent_actual", 0.0))

    mt5_comment = str(order.get("mt5_comment") or MT5_COMMENT)
    news_guard = str(order.get("news_guard") or NEWS_GUARD_TEXT)
    sl_dist_str = _format_sl_distance(risk_dist, event.symbol, digits)
    bal_str = _format_balance_amount(effective_balance)

    lines = [
        f"{tag} NEW PENDING — {sym_label}",
        f"Direction: {order_type}",
        f"Context: {context_source} | Trigger: {trigger_type}{badge_suffix}",
        f"Time: {th_str} ({srv_str})",
        "",
        f"Entry: {_format_price(entry, digits)}",
        f"SL: {_format_price(sl, digits)} ({sl_dist_str})",
        f"TP {target_rr:.1f}R (No BE): {_format_price(tp, digits)}",
        (
            f"Suggested Lot: {lot_size:.2f} | "
            f"Planned Risk: {planned_risk:.2f} {currency} "
            f"({risk_pct:.2f}% of {bal_str} {currency})"
        ),
        "",
        f"MT5 Comment: {mt5_comment}",
        (
            f"Auto-Cancel: 4h ({expiry_th_dt.strftime('%H:%M')} TH / "
            f"{expiry_srv_dt.strftime('%H:%M')} Server) or MissedBoat > 2.5R "
            f"(@ {_format_price(missed_boat_price, digits)})"
        ),
        news_guard,
    ]
    return "\n".join(lines)


def format_cancel_pending(
    event: StrategyEvent,
    paper_mode_override: Optional[bool] = None,
) -> str:
    """Format message (b) CANCEL PENDING alert with C1–C4 reason and MT5 deletion command."""
    if not event.order:
        raise ValueError("CANCEL_PENDING event requires a non-empty 'order' payload.")

    order = event.order
    is_paper = (
        bool(paper_mode_override)
        if paper_mode_override is not None
        else bool(event.paper_mode or order.get("paper_mode", False))
    )
    tag = get_strategy_tag(is_paper)
    sym_label = _format_symbol_label(event.symbol, event.broker_symbol or order.get("broker_symbol"))

    direction = str(order.get("direction") or event.direction or "BUY").upper()
    order_type = str(order.get("order_type") or f"{direction} LIMIT").upper()
    digits = int(order.get("digits", 2))
    entry_str = _format_price(float(order["entry"]), digits)

    raw_reason = str(event.reason or order.get("cancel_reason") or "UNKNOWN")
    reason_label = CANCEL_REASON_LABELS.get(raw_reason, raw_reason)
    th_str, srv_str, _ = format_dual_timestamps(event.timestamp_server)

    lines = [
        f"{tag} CANCEL PENDING — {sym_label}",
        f"Order: {order_type} | Original Entry: {entry_str}",
        f"Reason: {reason_label}",
        f"Time: {th_str} ({srv_str})",
        "ACTION: DELETE LIMIT ORDER IN MT5 IMMEDIATELY! (ลบคำสั่ง Limit ใน MT5 ทันที)",
    ]
    return "\n".join(lines)


def format_active_or_closed_summary(
    event: StrategyEvent,
    paper_mode_override: Optional[bool] = None,
) -> str:
    """Format message (c) concise ACTIVE (filled) or CLOSED (SL/TP hit) summary with Journal reminder."""
    if not event.order:
        raise ValueError(f"{event.event_type} event requires a non-empty 'order' payload.")

    order = event.order
    is_paper = (
        bool(paper_mode_override)
        if paper_mode_override is not None
        else bool(event.paper_mode or order.get("paper_mode", False))
    )
    tag = get_strategy_tag(is_paper)
    sym_label = _format_symbol_label(event.symbol, event.broker_symbol or order.get("broker_symbol"))
    direction = str(order.get("direction") or event.direction or "BUY").upper()
    digits = int(order.get("digits", 2))

    entry = float(order["entry"])
    sl = float(order["sl"])
    tp = float(order["tp"])
    lot_size = float(order.get("lot_size", 0.01))
    currency = str(order.get("account_currency", "USC"))
    th_str, srv_str, _ = format_dual_timestamps(event.timestamp_server)

    if event.event_type == EVENT_ORDER_FILLED:
        target_rr = float(order.get("target_rr", order.get("actual_rr", 4.0)))
        lines = [
            f"{tag} ACTIVE (ORDER FILLED) — {sym_label}",
            f"Trade: {direction} @ {_format_price(entry, digits)} (Lot {lot_size:.2f})",
            f"SL: {_format_price(sl, digits)} | TP: {_format_price(tp, digits)} ({target_rr:.1f}R, No BE)",
            f"Time: {th_str} ({srv_str})",
            "Journal: Order filled — log active trade in Journal & watch USD Red News (19:30/20:30 TH).",
        ]
        return "\n".join(lines)

    if event.event_type in (EVENT_TRADE_CLOSED_TP, EVENT_TRADE_CLOSED_SL):
        is_tp = event.event_type == EVENT_TRADE_CLOSED_TP
        outcome_label = "TP HIT" if is_tp else "SL HIT"
        exit_price = tp if is_tp else sl
        default_r = float(order.get("actual_rr", 4.0)) if is_tp else -1.0
        result_r = float(
            event.result_r if event.result_r is not None else order.get("result_r", default_r)
        )
        r_str = f"{result_r:+.2f}R"

        if is_tp:
            pnl_usc = float(order.get("planned_reward_usc", 0.0))
        else:
            pnl_usc = -abs(float(order.get("planned_risk_usc", 0.0)))

        lines = [
            f"{tag} CLOSED SUMMARY ({outcome_label} {r_str}) — {sym_label}",
            f"Trade: {direction} | Entry: {_format_price(entry, digits)} -> Exit: {_format_price(exit_price, digits)}",
            f"Result: {r_str} ({pnl_usc:+.2f} {currency})",
            f"Time: {th_str} ({srv_str})",
            f"Journal: Trade closed ({outcome_label}) — please record {r_str} in your V4 Journal!",
        ]
        return "\n".join(lines)

    raise ValueError(f"Unsupported active/closed summary event_type: {event.event_type!r}")


def format_test_connection(
    paper_mode: bool = False,
    timestamp: Optional[TimestampInput] = None,
    symbols: Optional[Sequence[str]] = None,
) -> str:
    """Format message (d) short TEST CONNECTION message for verifying Telegram credentials."""
    tag = get_strategy_tag(paper_mode)
    mode_label = "PAPER MODE" if paper_mode else "LIVE FORWARD TEST"
    th_str, srv_str, _ = format_dual_timestamps(timestamp)
    sym_text = ", ".join(str(s) for s in symbols if str(s).strip()) if symbols else "XAUUSD"

    lines = [
        f"{tag} TEST CONNECTION OK",
        "Strategy: SMC Hybrid London (V4 H1-Core)",
        f"Mode: {mode_label} | Symbols: {sym_text}",
        f"Time: {th_str} ({srv_str})",
    ]
    return "\n".join(lines)


def format_strategy_event(
    event: StrategyEvent,
    account_balance: float = 1500.0,
    paper_mode_override: Optional[bool] = None,
) -> str:
    """Route any ``StrategyEvent`` to its matching Telegram alert template."""
    if event.event_type == EVENT_NEW_PENDING:
        return format_new_pending(
            event,
            account_balance=account_balance,
            paper_mode_override=paper_mode_override,
        )
    if event.event_type == EVENT_CANCEL_PENDING:
        return format_cancel_pending(event, paper_mode_override=paper_mode_override)
    if event.event_type in (
        EVENT_ORDER_FILLED,
        EVENT_TRADE_CLOSED_TP,
        EVENT_TRADE_CLOSED_SL,
    ):
        return format_active_or_closed_summary(
            event,
            paper_mode_override=paper_mode_override,
        )
    raise ValueError(f"Unsupported StrategyEvent type: {event.event_type!r}")


class TelegramNotifier:
    """Telegram Bot API sender with secret redaction and transient error retry."""

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        paper_mode: bool = False,
        account_balance: float = 1500.0,
        session: Optional[requests.Session] = None,
        timeout: int = 15,
        max_retries: int = 2,
        retry_backoff_seconds: float = 1.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.bot_token = (
            bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
        ).strip()
        self.chat_id = (
            chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
        ).strip()
        self.paper_mode = bool(paper_mode)
        self.account_balance = float(account_balance)
        self.session = session or requests.Session()
        self.timeout = int(timeout)
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._sleep_fn = sleep_fn

    def _redact_token(self, text: str) -> str:
        if self.bot_token and self.bot_token in text:
            return text.replace(self.bot_token, "***")
        return text

    def _resolve_paper_mode(self, event: StrategyEvent) -> bool:
        order_paper = bool((event.order or {}).get("paper_mode", False))
        return bool(self.paper_mode or event.paper_mode or order_paper)

    def format_event(self, event: StrategyEvent) -> str:
        """Format a ``StrategyEvent`` using this notifier's ``paper_mode`` and ``account_balance``."""
        return format_strategy_event(
            event=event,
            account_balance=self.account_balance,
            paper_mode_override=self._resolve_paper_mode(event),
        )

    def format_test_message(
        self,
        timestamp: Optional[TimestampInput] = None,
        symbols: Optional[Sequence[str]] = None,
    ) -> str:
        """Format a TEST CONNECTION message using this notifier's ``paper_mode``."""
        return format_test_connection(
            paper_mode=self.paper_mode,
            timestamp=timestamp,
            symbols=symbols,
        )

    def send_text(self, text: str) -> dict[str, Any]:
        """Deliver a plain-text message to Telegram ``sendMessage`` with transient retry."""
        if not self.bot_token:
            raise TelegramNotifyError(
                "Missing TELEGRAM_BOT_TOKEN. Set it in environment variables or .env."
            )
        if not self.chat_id:
            raise TelegramNotifyError(
                "Missing TELEGRAM_CHAT_ID. Set it in environment variables or .env."
            )
        if not text or not text.strip():
            raise ValueError("Telegram message text cannot be empty.")

        url = f"{TELEGRAM_API_BASE_URL}/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }

        last_error: Optional[str] = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.post(url, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = self._redact_token(str(exc))
                if attempt < self.max_retries:
                    delay = self.retry_backoff_seconds * (2 ** attempt)
                    if delay > 0:
                        self._sleep_fn(delay)
                    continue
                raise TelegramNotifyError(
                    f"Telegram request failed after {self.max_retries + 1} attempts: {last_error}"
                ) from None

            status_code = getattr(resp, "status_code", 200)
            try:
                body = resp.json()
            except ValueError:
                body = {}

            is_ok = (
                isinstance(status_code, int)
                and 200 <= status_code < 300
                and isinstance(body, dict)
                and body.get("ok") is True
            )
            if is_ok:
                return body

            desc = (
                body.get("description")
                if isinstance(body, dict) and body.get("description")
                else f"HTTP {status_code}"
            )
            last_error = self._redact_token(str(desc))

            is_429 = (isinstance(status_code, int) and status_code == 429) or (
                isinstance(body, dict) and body.get("error_code") == 429
            )
            is_5xx = isinstance(status_code, int) and 500 <= status_code < 600

            if (is_429 or is_5xx) and attempt < self.max_retries:
                delay = self.retry_backoff_seconds * (2 ** attempt)
                if isinstance(body, dict):
                    params = body.get("parameters")
                    if isinstance(params, Mapping) and params.get("retry_after") is not None:
                        try:
                            ra = float(params["retry_after"])
                            if math.isfinite(ra) and ra > 0:
                                delay = min(ra, 60.0)
                        except (ValueError, TypeError):
                            pass
                if delay > 0:
                    self._sleep_fn(delay)
                continue

            raise TelegramNotifyError(f"Telegram API error: {last_error}")

        raise TelegramNotifyError(f"Telegram delivery failed: {last_error or 'unknown error'}")

    def send_event(self, event: StrategyEvent) -> dict[str, Any]:
        """Format and send a ``StrategyEvent`` alert to Telegram."""
        message = self.format_event(event)
        return self.send_text(message)

    def send_test_connection(
        self,
        timestamp: Optional[TimestampInput] = None,
        symbols: Optional[Sequence[str]] = None,
    ) -> dict[str, Any]:
        """Format and send a single TEST CONNECTION alert to Telegram."""
        message = self.format_test_message(timestamp=timestamp, symbols=symbols)
        return self.send_text(message)
