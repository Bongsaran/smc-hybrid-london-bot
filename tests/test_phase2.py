"""Comprehensive Phase 2 unit & integration tests:
- src/telegram_notifier.py (all 4 alert formats, [V4-LDN] vs [V4-PAPER], badges, TH/Server time, HTTP retry & redaction)
- src/data_provider.py (429 JSON & HTTP status short-backoff retries, Retry-After, persist_cache=False)
- main.py (.env loader, --dry-run, --test-telegram, full multi-cycle orchestration, idle no-op state preservation)
- .github/workflows/signal_bot.yml & .gitignore (structure validation + real git commit/rebase simulation)
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

import main as orchestrator
from main import (
    ConfigurationError,
    load_dotenv_file,
    run_orchestrator,
)
from src.data_provider import (
    BarSeries,
    MarketDataBundle,
    TwelveDataError,
    TwelveDataProvider,
    TwelveDataRateLimitError,
)
from src.state_manager import StateManager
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
    NEWS_GUARD_TEXT,
    StrategyEvent,
)
from src.telegram_notifier import (
    LIVE_TAG,
    PAPER_TAG,
    TelegramNotifier,
    TelegramNotifyError,
    format_active_or_closed_summary,
    format_cancel_pending,
    format_new_pending,
    format_strategy_event,
    format_test_connection,
    get_strategy_tag,
)
from tests.test_strategy_v4 import build_bullish_h1_context, make_series_from_ohlc


PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Helpers for Synthetic Payloads & Strategy Events
# ---------------------------------------------------------------------------

def make_sample_order(
    *,
    direction: str = "BUY",
    paper_mode: bool = False,
    symbol: str = "XAUUSD",
    broker_symbol: str = "XAUUSD.c",
    digits: int = 2,
    entry: float = 2004.30,
    sl: float = 2000.70,
    tp: float = 2018.70,
    risk_dist: float = 3.60,
    watch_source: str = "H1_FVG",
    trigger_type: str = "CISD",
    struct_grade: str = "GradeA_SweepBOS",
    priority_pullback: bool = True,
    ifvg_edge: bool = False,
    created_at_server: str = "2026-01-13T08:45:00+02:00",
) -> dict[str, Any]:
    badges: list[str] = []
    if priority_pullback:
        badges.append("[PRIORITY PULLBACK]")
    if ifvg_edge:
        badges.append("[IFVG EDGE]")

    planned_risk = round(risk_dist * 1.0, 2)
    planned_reward = round(planned_risk * 4.0, 2)
    return {
        "status": "PENDING",
        "tag": "[V4-LDN]",
        "paper_mode": paper_mode,
        "symbol": symbol,
        "broker_symbol": broker_symbol,
        "direction": direction,
        "order_type": f"{direction} LIMIT",
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "digits": digits,
        "risk_dist": risk_dist,
        "target_rr": 4.0,
        "actual_rr": 4.0,
        "lot_size": 0.01,
        "planned_risk_usc": planned_risk,
        "planned_reward_usc": planned_reward,
        "risk_percent_actual": round((planned_risk / 1500.0) * 100.0, 2),
        "account_currency": "USC",
        "watch_source": watch_source,
        "trigger_type": trigger_type,
        "struct_grade": struct_grade,
        "priority_pullback": priority_pullback,
        "ifvg_edge": ifvg_edge,
        "badges": badges,
        "mt5_comment": "V4",
        "news_guard": NEWS_GUARD_TEXT,
        "created_at_server": created_at_server,
    }


def build_arm_and_trigger_bundles() -> tuple[MarketDataBundle, MarketDataBundle]:
    """Build realistic 2-step (08:00 arm watch -> 08:30 trigger NEW_PENDING) bundles."""
    h1 = build_bullish_h1_context(end_open_server="2026-01-13 07:00")
    m15_arm_ohlc = [
        (2024.0, 2026.0, 2020.0, 2022.0),
        (2022.0, 2024.0, 2018.0, 2020.0),
        (2020.0, 2022.0, 2014.0, 2016.0),  # M15 Fractal Low = 2014
        (2016.0, 2020.0, 2015.0, 2019.0),
        (2019.0, 2023.0, 2017.0, 2021.0),
        (2021.0, 2025.0, 2019.0, 2022.0),
        (2022.0, 2023.0, 2017.0, 2018.0),
        (2018.0, 2020.0, 2015.0, 2016.0),
        (2016.0, 2018.0, 2011.0, 2012.0),  # Bear BOS on M15 -> [PRIORITY PULLBACK]
        (2012.0, 2015.0, 2010.0, 2013.0),
        (2013.0, 2016.0, 2011.0, 2014.0),
        (2014.0, 2017.0, 2012.0, 2013.0),
        (2013.0, 2015.0, 2010.0, 2011.0),
        (2011.0, 2013.0, 2008.0, 2009.0),
        (2009.0, 2011.0, 2006.0, 2007.0),
        (2007.0, 2008.0, 2001.5, 2002.5),  # 07:45 bar taps H1_FVG [2000, 2005] -> arms watch
    ]
    m15_arm = make_series_from_ohlc(m15_arm_ohlc, end_open_server="2026-01-13 07:45", interval_minutes=15)
    bundle_arm = MarketDataBundle(
        symbol="XAUUSD",
        data_symbol="XAU/USD",
        h1=h1,
        m15=m15_arm,
        pdh=2035.0,
        pdl=1985.0,
        h1_from_cache=False,
        fetched_at_server=m15_arm[1].close_time_server,
    )

    m15_trig_ohlc = m15_arm_ohlc + [
        (2002.5, 2008.0, 2002.0, 2007.5),  # 08:00 middle displacement bar
        (2007.5, 2015.5, 2010.0, 2015.0),  # 08:15 CISD break > 2014.0 + FVG [2008.0, 2010.0]
    ]
    m15_trig = make_series_from_ohlc(m15_trig_ohlc, end_open_server="2026-01-13 08:15", interval_minutes=15)
    bundle_trig = MarketDataBundle(
        symbol="XAUUSD",
        data_symbol="XAU/USD",
        h1=h1,
        m15=m15_trig,
        pdh=2035.0,
        pdl=1985.0,
        h1_from_cache=True,
        fetched_at_server=m15_trig[1].close_time_server,
    )
    return bundle_arm, bundle_trig


# ===========================================================================
# 1. Telegram Message Formatter Tests (4 Alert Types + Live/Paper + Badges)
# ===========================================================================

def test_format_new_pending_live_and_paper_tags_and_all_required_fields() -> None:
    order_buy = make_sample_order(
        direction="BUY",
        paper_mode=False,
        struct_grade="GradeA_SweepBOS",
        priority_pullback=True,
        ifvg_edge=True,
        trigger_type="IFVG",
        created_at_server="2026-01-13T08:45:00+02:00",  # Winter UTC+2 -> 13:45 TH (UTC+7)
    )
    ev_live = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T08:45:00+02:00",
        paper_mode=False,
        direction="BUY",
        order=order_buy,
    )

    msg = format_new_pending(ev_live, account_balance=1500.0)
    assert msg.startswith("[V4-LDN] NEW PENDING — XAUUSD (XAUUSD.c)")
    assert "[V4-PAPER]" not in msg
    assert "Direction: BUY LIMIT" in msg
    assert "Context: H1_FVG | Trigger: IFVG" in msg
    assert "[PRIORITY PULLBACK]" in msg
    assert "[IFVG EDGE]" in msg
    assert "[H1 Grade A]" in msg
    # Winter: 08:45 Server (UTC+2) == 06:45 UTC == 13:45 TH (UTC+7)
    assert "2026-01-13 13:45 TH (2026-01-13 08:45 Server)" in msg
    assert "Entry: 2004.30" in msg
    assert "SL: 2000.70 ($3.60 / 360 pts)" in msg
    assert "TP 4.0R (No BE): 2018.70" in msg
    assert "Suggested Lot: 0.01 | Planned Risk: 3.60 USC (0.24% of 1,500 USC)" in msg
    assert "MT5 Comment: V4" in msg
    # 4h expiry: 08:45 + 4h = 12:45 Server / 17:45 TH; MissedBoat BUY = 2004.30 + 2.5*3.60 = 2013.30
    assert "Auto-Cancel: 4h (17:45 TH / 12:45 Server) or MissedBoat > 2.5R (@ 2013.30)" in msg
    assert NEWS_GUARD_TEXT in msg

    # SELL in Paper Mode during US Summer DST (Server UTC+3 -> TH UTC+7 is +4h) with GradeB (no H1 Grade A badge)
    order_sell_paper = make_sample_order(
        direction="SELL",
        paper_mode=True,
        entry=2020.00,
        sl=2025.00,
        tp=2000.00,
        risk_dist=5.00,
        watch_source="PD_Sweep",
        trigger_type="CISD",
        struct_grade="GradeB_BOS",
        priority_pullback=False,
        ifvg_edge=False,
        created_at_server="2026-07-14T09:15:00+03:00",  # Summer UTC+3 -> 13:15 TH
    )
    ev_paper = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-07-14T09:15:00+03:00",
        paper_mode=True,
        direction="SELL",
        order=order_sell_paper,
    )
    msg_paper = format_strategy_event(ev_paper, account_balance=1500.0)
    assert msg_paper.startswith("[V4-PAPER] NEW PENDING — XAUUSD (XAUUSD.c)")
    assert "Direction: SELL LIMIT" in msg_paper
    assert "Context: PD_Sweep | Trigger: CISD" in msg_paper
    assert "[H1 Grade A]" not in msg_paper
    assert "[PRIORITY PULLBACK]" not in msg_paper
    assert "[IFVG EDGE]" not in msg_paper
    assert "2026-07-14 13:15 TH (2026-07-14 09:15 Server)" in msg_paper
    assert "SL: 2025.00 ($5.00 / 500 pts)" in msg_paper
    # MissedBoat SELL = 2020.00 - 2.5 * 5.00 = 2007.50
    assert "MissedBoat > 2.5R (@ 2007.50)" in msg_paper

    # Asset-agnostic 3-digit non-USD pair formatting check (e.g., GBPJPY digits=3)
    order_fx = make_sample_order(
        symbol="GBPJPY",
        broker_symbol="GBPJPY",
        digits=3,
        entry=191.500,
        sl=191.050,
        tp=193.300,
        risk_dist=0.450,
    )
    ev_fx = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="GBPJPY",
        broker_symbol="GBPJPY",
        timestamp_server="2026-01-13T08:45:00+02:00",
        order=order_fx,
    )
    msg_fx = format_new_pending(ev_fx)
    assert "[V4-LDN] NEW PENDING — GBPJPY\n" in msg_fx
    assert "SL: 191.050 (0.450 / 450 pts)" in msg_fx


@pytest.mark.parametrize(
    "reason_code,expected_code_prefix,paper_mode",
    [
        (CANCEL_C1_MISSED_BOAT, "C1 (MissedBoat", False),
        (CANCEL_C2_INVALID_SL, "C2 (InvalidSL", False),
        (CANCEL_C3_EXPIRED, "C3 (Expired", True),
        (CANCEL_C4_ROLLOVER, "C4 (Rollover", True),
    ],
)
def test_format_cancel_pending_all_reasons_c1_to_c4_and_paper_mode(
    reason_code: str,
    expected_code_prefix: str,
    paper_mode: bool,
) -> None:
    order = make_sample_order(paper_mode=paper_mode, entry=2004.30)
    order["cancel_reason"] = reason_code
    ev = StrategyEvent(
        event_type=EVENT_CANCEL_PENDING,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T12:45:00+02:00",
        paper_mode=paper_mode,
        direction="BUY",
        order=order,
        reason=reason_code,
    )
    msg = format_cancel_pending(ev)
    expected_tag = PAPER_TAG if paper_mode else LIVE_TAG
    assert msg.startswith(f"{expected_tag} CANCEL PENDING — XAUUSD (XAUUSD.c)")
    assert "Order: BUY LIMIT | Original Entry: 2004.30" in msg
    assert expected_code_prefix in msg
    assert "2026-01-13 17:45 TH (2026-01-13 12:45 Server)" in msg
    assert "DELETE LIMIT ORDER IN MT5 IMMEDIATELY" in msg


def test_format_active_and_closed_summaries_fill_tp_sl() -> None:
    order = make_sample_order(entry=2004.30, sl=2000.70, tp=2018.70, risk_dist=3.60)

    # 1. ACTIVE (Order Filled)
    ev_fill = StrategyEvent(
        event_type=EVENT_ORDER_FILLED,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T09:15:00+02:00",
        paper_mode=False,
        direction="BUY",
        order=order,
        reason="ENTRY_TOUCHED",
    )
    msg_fill = format_active_or_closed_summary(ev_fill)
    assert msg_fill.startswith("[V4-LDN] ACTIVE (ORDER FILLED) — XAUUSD (XAUUSD.c)")
    assert "Trade: BUY @ 2004.30 (Lot 0.01)" in msg_fill
    assert "SL: 2000.70 | TP: 2018.70 (4.0R, No BE)" in msg_fill
    assert "Journal:" in msg_fill

    # 2. CLOSED TP (+4.00R)
    ev_tp = StrategyEvent(
        event_type=EVENT_TRADE_CLOSED_TP,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T14:00:00+02:00",
        paper_mode=False,
        direction="BUY",
        order=order,
        reason="TP_HIT",
        result_r=4.0,
    )
    msg_tp = format_strategy_event(ev_tp)
    assert msg_tp.startswith("[V4-LDN] CLOSED SUMMARY (TP HIT +4.00R) — XAUUSD (XAUUSD.c)")
    assert "Entry: 2004.30 -> Exit: 2018.70" in msg_tp
    assert "Result: +4.00R (+14.40 USC)" in msg_tp
    assert "Journal:" in msg_tp

    # 3. CLOSED SL (-1.00R) in Paper Mode
    ev_sl = StrategyEvent(
        event_type=EVENT_TRADE_CLOSED_SL,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T11:30:00+02:00",
        paper_mode=True,
        direction="BUY",
        order=order,
        reason="SL_HIT",
        result_r=-1.0,
    )
    msg_sl = format_strategy_event(ev_sl)
    assert msg_sl.startswith("[V4-PAPER] CLOSED SUMMARY (SL HIT -1.00R) — XAUUSD (XAUUSD.c)")
    assert "Entry: 2004.30 -> Exit: 2000.70" in msg_sl
    assert "Result: -1.00R (-3.60 USC)" in msg_sl
    assert "Journal:" in msg_sl


def test_format_test_connection_live_and_paper() -> None:
    assert get_strategy_tag(False) == "[V4-LDN]"
    assert get_strategy_tag(True) == "[V4-PAPER]"

    live_test = format_test_connection(
        paper_mode=False,
        timestamp="2026-01-13T08:00:00+02:00",
        symbols=["XAUUSD", "GBPJPY"],
    )
    assert live_test.startswith("[V4-LDN] TEST CONNECTION OK")
    assert "Mode: LIVE FORWARD TEST | Symbols: XAUUSD, GBPJPY" in live_test
    assert "2026-01-13 13:00 TH (2026-01-13 08:00 Server)" in live_test

    paper_test = format_test_connection(
        paper_mode=True,
        timestamp="2026-01-13T08:00:00+02:00",
    )
    assert paper_test.startswith("[V4-PAPER] TEST CONNECTION OK")
    assert "Mode: PAPER MODE | Symbols: XAUUSD" in paper_test


def test_formatter_validation_errors_empty_order_nan_unknown_event() -> None:
    empty_ev = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T08:00:00+02:00",
        order=None,
    )
    with pytest.raises(ValueError, match="order"):
        format_new_pending(empty_ev)

    bad_nan_order = make_sample_order(entry=float("nan"))
    nan_ev = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T08:00:00+02:00",
        order=bad_nan_order,
    )
    with pytest.raises(ValueError, match="finite"):
        format_new_pending(nan_ev)

    unknown_ev = StrategyEvent(
        event_type="UNKNOWN_EVENT",
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T08:00:00+02:00",
        order=make_sample_order(),
    )
    with pytest.raises(ValueError, match="Unsupported StrategyEvent"):
        format_strategy_event(unknown_ev)


# ===========================================================================
# 2. TelegramNotifier HTTP Client Tests (Delivery, 429/5xx Retry, Redaction)
# ===========================================================================

def test_telegram_notifier_send_success_and_retries_429_and_5xx() -> None:
    mock_session = MagicMock()
    sleeps: list[float] = []

    resp_429 = MagicMock()
    resp_429.status_code = 429
    resp_429.json.return_value = {
        "ok": False,
        "error_code": 429,
        "description": "Too Many Requests: retry after 4",
        "parameters": {"retry_after": 4},
    }

    resp_502 = MagicMock()
    resp_502.status_code = 502
    resp_502.json.side_effect = ValueError("Bad Gateway HTML")

    resp_ok = MagicMock()
    resp_ok.status_code = 200
    resp_ok.json.return_value = {"ok": True, "result": {"message_id": 101}}

    mock_session.post.side_effect = [resp_429, resp_502, resp_ok]

    notifier = TelegramNotifier(
        bot_token="123456:SUPER_SECRET_BOT_TOKEN",
        chat_id="-100987654321",
        paper_mode=False,
        session=mock_session,
        max_retries=2,
        retry_backoff_seconds=1.5,
        sleep_fn=lambda s: sleeps.append(s),
    )

    result = notifier.send_test_connection(
        timestamp="2026-01-13T08:00:00+02:00",
        symbols=["XAUUSD"],
    )
    assert result["ok"] is True
    assert mock_session.post.call_count == 3
    # Attempt 0 -> retry_after=4.0s; Attempt 1 (502) -> 1.5 * 2^1 = 3.0s
    assert sleeps == [4.0, 3.0]

    called_url = mock_session.post.call_args.args[0]
    called_json = mock_session.post.call_args.kwargs["json"]
    assert called_url == "https://api.telegram.org/bot123456:SUPER_SECRET_BOT_TOKEN/sendMessage"
    assert called_json["chat_id"] == "-100987654321"
    assert called_json["text"].startswith("[V4-LDN] TEST CONNECTION OK")
    assert called_json["disable_web_page_preview"] is True


def test_telegram_notifier_missing_credentials_and_secret_token_redaction() -> None:
    no_token = TelegramNotifier(bot_token="", chat_id="123")
    with pytest.raises(TelegramNotifyError, match="TELEGRAM_BOT_TOKEN"):
        no_token.send_text("hello")

    no_chat = TelegramNotifier(bot_token="tok", chat_id="")
    with pytest.raises(TelegramNotifyError, match="TELEGRAM_CHAT_ID"):
        no_chat.send_text("hello")

    valid = TelegramNotifier(bot_token="tok", chat_id="123")
    with pytest.raises(ValueError, match="empty"):
        valid.send_text("   ")

    # Verify token never leaks when requests raises ConnectionError containing full bot URL
    secret_token = "999888:ULTRA_SECRET_TELEGRAM_TOKEN"
    mock_session = MagicMock()
    mock_session.post.side_effect = requests.ConnectionError(
        f"HTTPSConnectionPool: Max retries exceeded with url: /bot{secret_token}/sendMessage"
    )
    notifier = TelegramNotifier(
        bot_token=secret_token,
        chat_id="12345",
        session=mock_session,
        max_retries=1,
        retry_backoff_seconds=0.25,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(TelegramNotifyError) as exc_info:
        notifier.send_text("Test alert")
    assert secret_token not in str(exc_info.value)
    assert "***" in str(exc_info.value)


# ===========================================================================
# 3. Twelve Data 429 Short-Backoff Retry & Read-Only Cache Tests
# ===========================================================================

def test_twelve_data_429_json_payload_retries_with_short_backoff_and_recovers(
    tmp_path: Path,
) -> None:
    mock_session = MagicMock()
    sleeps: list[float] = []

    resp_429_json = MagicMock()
    resp_429_json.status_code = 200  # Twelve Data commonly returns HTTP 200 with JSON code 429
    resp_429_json.headers = {}
    resp_429_json.raise_for_status.return_value = None
    resp_429_json.json.return_value = {
        "code": 429,
        "message": "You have run out of API credits for the current minute.",
        "status": "error",
    }

    resp_ok = MagicMock()
    resp_ok.status_code = 200
    resp_ok.headers = {}
    resp_ok.raise_for_status.return_value = None
    resp_ok.json.return_value = {
        "values": [
            {"datetime": "2026-01-13 06:30:00", "open": "2010", "high": "2014", "low": "2009", "close": "2012"},
            {"datetime": "2026-01-13 06:15:00", "open": "2008", "high": "2011", "low": "2007", "close": "2010"},
            {"datetime": "2026-01-13 06:00:00", "open": "2005", "high": "2009", "low": "2004", "close": "2008"},
        ]
    }

    mock_session.get.side_effect = [resp_429_json, resp_429_json, resp_ok]

    provider = TwelveDataProvider(
        api_key="shared_td_key",
        session=mock_session,
        cache_path=tmp_path / "h1_cache.json",
        max_429_retries=3,
        retry_backoff_seconds=5.0,
        sleep_fn=lambda s: sleeps.append(s),
    )

    m15 = provider.fetch_m15(
        "XAU/USD",
        now_utc=datetime(2026, 1, 13, 6, 31, tzinfo=timezone.utc),
    )
    assert len(m15) == 2  # 06:30 forming bar dropped; 06:15 and 06:00 closed bars returned
    assert mock_session.get.call_count == 3
    assert sleeps == [5.0, 10.0]


def test_twelve_data_http_429_status_retry_after_header_and_exhaustion(
    tmp_path: Path,
) -> None:
    mock_session = MagicMock()
    sleeps: list[float] = []

    resp_http_429 = MagicMock()
    resp_http_429.status_code = 429
    resp_http_429.headers = {"Retry-After": "7"}

    mock_session.get.return_value = resp_http_429

    provider = TwelveDataProvider(
        api_key="shared_td_key",
        session=mock_session,
        cache_path=tmp_path / "h1_cache.json",
        max_429_retries=2,
        retry_backoff_seconds=3.0,
        sleep_fn=lambda s: sleeps.append(s),
    )

    with pytest.raises(TwelveDataRateLimitError, match="429"):
        provider.fetch_m15("XAU/USD", now_utc=datetime(2026, 1, 13, 6, 31, tzinfo=timezone.utc))

    assert mock_session.get.call_count == 3  # 1 initial + 2 retries
    assert sleeps == [7.0, 7.0]


def test_twelve_data_non_429_error_fails_immediately_and_redacts_key(
    tmp_path: Path,
) -> None:
    secret_api_key = "TD_SECRET_KEY_ABC123"
    mock_session = MagicMock()
    sleeps: list[float] = []

    # 1. JSON 401 Invalid API key -> must NOT retry
    resp_401 = MagicMock()
    resp_401.status_code = 200
    resp_401.headers = {}
    resp_401.raise_for_status.return_value = None
    resp_401.json.return_value = {
        "code": 401,
        "message": f"Invalid apikey {secret_api_key}",
        "status": "error",
    }
    mock_session.get.return_value = resp_401

    provider = TwelveDataProvider(
        api_key=secret_api_key,
        session=mock_session,
        cache_path=tmp_path / "h1_cache.json",
        max_429_retries=3,
        retry_backoff_seconds=5.0,
        sleep_fn=lambda s: sleeps.append(s),
    )
    with pytest.raises(TwelveDataError) as exc_info:
        provider.fetch_m15("XAU/USD")
    assert mock_session.get.call_count == 1
    assert sleeps == []
    assert secret_api_key not in str(exc_info.value)

    # 2. Network exception containing raw URL with apikey -> redacted & wrapped in TwelveDataError
    mock_session.get.side_effect = requests.Timeout(
        f"Read timed out for url https://api.twelvedata.com/time_series?apikey={secret_api_key}"
    )
    with pytest.raises(TwelveDataError) as net_exc:
        provider.fetch_m15("XAU/USD")
    assert secret_api_key not in str(net_exc.value)
    assert "***" in str(net_exc.value)


def test_twelve_data_persist_cache_false_never_writes_h1_cache_file(
    tmp_path: Path,
) -> None:
    cache_file = tmp_path / "h1_cache.json"
    mock_session = MagicMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "values": [
            {"datetime": "2026-01-13 06:00:00", "open": "2010", "high": "2015", "low": "2008", "close": "2012"},
            {"datetime": "2026-01-13 05:00:00", "open": "2005", "high": "2012", "low": "2003", "close": "2010"},
        ]
    }
    mock_session.get.return_value = resp

    provider = TwelveDataProvider(
        api_key="test_key",
        session=mock_session,
        cache_path=cache_file,
        persist_cache=False,
    )
    h1, from_cache = provider.fetch_h1(
        "XAU/USD",
        now_utc=datetime(2026, 1, 13, 6, 5, tzinfo=timezone.utc),
    )
    assert len(h1) == 1
    assert from_cache is False
    assert not cache_file.exists()


# ===========================================================================
# 4. main.py Orchestrator, .env Loader, --dry-run & --test-telegram Tests
# ===========================================================================

def test_dotenv_loader_quotes_comments_export_crlf_and_env_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_text = (
        "\ufeff# Local V4 Signal Bot Secrets\r\n"
        "TWELVEDATA_API_KEY = td_from_dotenv_123 # inline comment\r\n"
        'export TELEGRAM_BOT_TOKEN="777888:ABC_DEF#NOT_A_COMMENT"\r\n'
        "TELEGRAM_CHAT_ID='-100555666=777' # trailing comment\r\n"
        "EXISTING_VAR=from_dotenv\r\n"
    )
    env_file.write_bytes(env_text.encode("utf-8"))

    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setenv("EXISTING_VAR", "already_in_environ")

    loaded = load_dotenv_file(env_file, override=False)
    assert loaded["TWELVEDATA_API_KEY"] == "td_from_dotenv_123"
    assert loaded["TELEGRAM_BOT_TOKEN"] == "777888:ABC_DEF#NOT_A_COMMENT"
    assert loaded["TELEGRAM_CHAT_ID"] == "-100555666=777"

    import os
    assert os.environ["TWELVEDATA_API_KEY"] == "td_from_dotenv_123"
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "777888:ABC_DEF#NOT_A_COMMENT"
    assert os.environ["TELEGRAM_CHAT_ID"] == "-100555666=777"
    assert os.environ["EXISTING_VAR"] == "already_in_environ"


def test_main_cli_test_telegram_flag_sends_once_without_twelvedata_or_state_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    monkeypatch.delenv("TWELVE_DATA_API_KEY", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=111222:TEST_TOKEN\nTELEGRAM_CHAT_ID=-100999\n",
        encoding="utf-8",
    )
    cfg_file = tmp_path / "symbols.json"
    cfg_file.write_text(
        (PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    state_file = tmp_path / "bot_state.json"

    sent_payloads: list[dict[str, Any]] = []

    def fake_post(url: str, json: dict[str, Any], timeout: int) -> MagicMock:
        sent_payloads.append({"url": url, "json": json})
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
        return resp

    monkeypatch.setattr("requests.Session.post", lambda self, url, json, timeout: fake_post(url, json, timeout))

    exit_code = orchestrator.main(
        [
            "--test-telegram",
            "--config",
            str(cfg_file),
            "--state",
            str(state_file),
            "--env-file",
            str(env_file),
        ]
    )
    assert exit_code == 0
    assert len(sent_payloads) == 1
    assert "[V4-LDN] TEST CONNECTION OK" in sent_payloads[0]["json"]["text"]
    assert not state_file.exists()


def test_main_dry_run_evaluates_signal_without_sending_telegram_or_writing_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # --dry-run should succeed even without TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td_live_key")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    cfg_file = tmp_path / "symbols.json"
    cfg_file.write_text(
        (PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    state_file = tmp_path / "bot_state.json"
    # Pre-seed armed watch state on disk and snapshot exact bytes to verify --dry-run does not touch disk
    mgr = StateManager(state_file)
    seeded = mgr.load()
    seeded.get_symbol("XAUUSD").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    mgr.save(seeded)
    initial_state_bytes = state_file.read_bytes()
    h1_cache_file = tmp_path / "h1_cache.json"

    _, bundle_trig = build_arm_and_trigger_bundles()
    mock_provider = MagicMock()
    mock_provider.api_key = "td_live_key"
    mock_provider.fetch_market_data.return_value = bundle_trig

    mock_tg_session = MagicMock()
    notifier = TelegramNotifier(bot_token="", chat_id="", session=mock_tg_session)

    # 2026-01-13 08:30:05 Server (UTC+2) == 2026-01-13 06:30:05 UTC (London Killzone Tuesday)
    now_utc = datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc)

    res = run_orchestrator(
        dry_run=True,
        config_path=cfg_file,
        state_path=state_file,
        h1_cache_path=h1_cache_file,
        dotenv_path=tmp_path / "missing.env",
        provider=mock_provider,
        notifier=notifier,
        now_utc=now_utc,
    )

    assert res.mode == "dry_run"
    assert res.fetched_symbols == ["XAUUSD"]
    assert len(res.events) == 1
    assert res.events[0].event_type == EVENT_NEW_PENDING
    assert len(res.formatted_messages) == 1
    assert res.formatted_messages[0].startswith("[V4-LDN] NEW PENDING — XAUUSD (XAUUSD.c)")
    assert res.telegram_sent_count == 0
    assert res.state_saved is False

    # Crucial dry-run invariants: NO Telegram HTTP call, NO state overwrite, NO h1_cache write
    mock_tg_session.post.assert_not_called()
    assert state_file.read_bytes() == initial_state_bytes
    assert not h1_cache_file.exists()


def test_main_live_full_lifecycle_pending_fill_tp_and_idle_outside_killzone_skips_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td_key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TG_TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123")

    cfg_file = tmp_path / "symbols.json"
    cfg_file.write_text(
        (PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    state_file = tmp_path / "bot_state.json"
    state_file.write_bytes((PROJECT_ROOT / "state" / "bot_state.json").read_bytes())

    sent_texts: list[str] = []
    mock_tg_session = MagicMock()

    def fake_tg_post(url: str, json: dict[str, Any], timeout: int) -> MagicMock:
        sent_texts.append(json["text"])
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        return resp

    mock_tg_session.post.side_effect = fake_tg_post
    notifier = TelegramNotifier(
        bot_token="999:TG_TOK",
        chat_id="-100123",
        session=mock_tg_session,
    )

    bundle_arm, bundle_signal = build_arm_and_trigger_bundles()
    mock_provider = MagicMock()
    mock_provider.api_key = "td_key"

    # Cycle 0 (08:00 Server = 06:00 UTC): Arms H1_FVG watch, 0 Telegram alerts, saves armed watch to disk
    mock_provider.fetch_market_data.return_value = bundle_arm
    r0 = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 6, 0, 5, tzinfo=timezone.utc),
    )
    assert r0.telegram_sent_count == 0
    assert r0.state_saved is True
    assert StateManager(state_file).load().get_symbol("XAUUSD").watch_state == 1

    # Cycle 1 (08:30 Server = 06:30 UTC): Reloads armed watch from disk, emits NEW_PENDING, sends Telegram, saves state
    mock_provider.fetch_market_data.return_value = bundle_signal
    r1 = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc),
    )
    assert r1.telegram_sent_count == 1
    assert r1.state_saved is True
    assert "[V4-LDN] NEW PENDING" in sent_texts[-1]

    saved_state_1 = StateManager(state_file).load().get_symbol("XAUUSD")
    assert saved_state_1.pending_order is not None
    entry_price = float(saved_state_1.pending_order["entry"])
    tp_price = float(saved_state_1.pending_order["tp"])

    # Cycle 2 (09:00 Server = 07:00 UTC): Next closed M15 candle dips to entry -> ORDER_FILLED
    m15_fill = make_series_from_ohlc(
        [
            *[
                (b.open, b.high, b.low, b.close)
                for b in bundle_signal.m15.chronological()
            ],
            (entry_price + 2.0, entry_price + 3.0, entry_price - 0.20, entry_price + 1.5),
        ],
        end_open_server="2026-01-13 08:45",
        interval_minutes=15,
    )
    bundle_fill = MarketDataBundle(
        symbol="XAUUSD",
        data_symbol="XAU/USD",
        h1=bundle_signal.h1,
        m15=m15_fill,
        pdh=bundle_signal.pdh,
        pdl=bundle_signal.pdl,
        h1_from_cache=True,
        fetched_at_server=m15_fill[1].close_time_server,
    )
    mock_provider.fetch_market_data.return_value = bundle_fill

    r2 = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 7, 0, 5, tzinfo=timezone.utc),
    )
    assert r2.telegram_sent_count == 1
    assert r2.state_saved is True
    assert "[V4-LDN] ACTIVE (ORDER FILLED)" in sent_texts[-1]

    saved_state_2 = StateManager(state_file).load().get_symbol("XAUUSD")
    assert saved_state_2.pending_order is None
    assert saved_state_2.active_trade is not None
    assert saved_state_2.daily_trades == 1

    # Cycle 3 (13:15 Server = 11:15 UTC, OUTSIDE London Killzone!):
    # Because an active_trade is tracked, data MUST still be fetched and TP HIT detected!
    m15_tp = make_series_from_ohlc(
        [
            *[
                (b.open, b.high, b.low, b.close)
                for b in m15_fill.chronological()
            ],
            (entry_price + 1.5, tp_price + 1.0, entry_price + 1.0, tp_price + 0.5),
        ],
        end_open_server="2026-01-13 13:00",
        interval_minutes=15,
    )
    bundle_tp = MarketDataBundle(
        symbol="XAUUSD",
        data_symbol="XAU/USD",
        h1=bundle_signal.h1,
        m15=m15_tp,
        pdh=bundle_signal.pdh,
        pdl=bundle_signal.pdl,
        h1_from_cache=True,
        fetched_at_server=m15_tp[1].close_time_server,
    )
    mock_provider.fetch_market_data.return_value = bundle_tp

    r3 = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 11, 15, 5, tzinfo=timezone.utc),
    )
    assert r3.fetched_symbols == ["XAUUSD"]
    assert r3.telegram_sent_count == 1
    assert r3.state_saved is True
    assert "[V4-LDN] CLOSED SUMMARY (TP HIT +4.00R)" in sent_texts[-1]

    saved_state_3 = StateManager(state_file).load().get_symbol("XAUUSD")
    assert saved_state_3.active_trade is None

    # Cycle 4 (13:30 Server = 11:30 UTC, OUTSIDE Killzone, NO active/pending trade):
    # Must skip Twelve Data API fetch (0 API calls) AND skip rewriting bot_state.json!
    mock_provider.fetch_market_data.reset_mock()
    bytes_before_idle = state_file.read_bytes()

    r4 = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 11, 30, 5, tzinfo=timezone.utc),
    )
    mock_provider.fetch_market_data.assert_not_called()
    assert r4.skipped_fetch_symbols == ["XAUUSD"]
    assert r4.telegram_sent_count == 0
    assert r4.state_saved is False
    assert state_file.read_bytes() == bytes_before_idle


def test_main_error_paths_missing_secrets_and_telegram_failure_preserves_pre_signal_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "symbols.json"
    cfg_file.write_text(
        (PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    state_file = tmp_path / "bot_state.json"
    initial_bytes = (PROJECT_ROOT / "state" / "bot_state.json").read_bytes()
    state_file.write_bytes(initial_bytes)
    no_env = tmp_path / "empty.env"

    # 1. Missing TWELVEDATA_API_KEY -> main() returns exit code 1
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    monkeypatch.delenv("TWELVE_DATA_API_KEY", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")

    code_no_td = orchestrator.main(
        ["--config", str(cfg_file), "--state", str(state_file), "--env-file", str(no_env)]
    )
    assert code_no_td == 1

    # 2. Missing TELEGRAM_BOT_TOKEN in live mode -> main() returns exit code 1
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td_key")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    code_no_tg = orchestrator.main(
        ["--config", str(cfg_file), "--state", str(state_file), "--env-file", str(no_env)]
    )
    assert code_no_tg == 1

    # 3. Mutually exclusive flags in run_orchestrator & CLI
    with pytest.raises(ConfigurationError):
        run_orchestrator(dry_run=True, test_telegram=True, config_path=cfg_file, dotenv_path=None)
    with pytest.raises(SystemExit):
        orchestrator.main(["--dry-run", "--test-telegram"])

    # 4. If Telegram fails on NEW_PENDING delivery, bot_state.json MUST NOT record phantom pending order
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bad_tok")
    mgr = StateManager(state_file)
    armed_st = mgr.load()
    armed_st.get_symbol("XAUUSD").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    mgr.save(armed_st)
    armed_bytes = state_file.read_bytes()

    _, bundle = build_arm_and_trigger_bundles()
    mock_provider = MagicMock()
    mock_provider.api_key = "td_key"
    mock_provider.fetch_market_data.return_value = bundle

    failing_session = MagicMock()
    resp_401 = MagicMock()
    resp_401.status_code = 401
    resp_401.json.return_value = {"ok": False, "error_code": 401, "description": "Unauthorized"}
    failing_session.post.return_value = resp_401

    failing_notifier = TelegramNotifier(
        bot_token="bad_tok",
        chat_id="chat",
        session=failing_session,
        max_retries=0,
    )

    with pytest.raises(TelegramNotifyError, match="Unauthorized"):
        run_orchestrator(
            config_path=cfg_file,
            state_path=state_file,
            dotenv_path=None,
            provider=mock_provider,
            notifier=failing_notifier,
            now_utc=datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc),
        )
    assert state_file.read_bytes() == armed_bytes


# ===========================================================================
# 5. GitHub Workflow YAML, .gitignore & Real Git Commit/Rebase Simulation
# ===========================================================================

def test_gitignore_and_workflow_yaml_and_real_git_commit_rebase_simulation(
    tmp_path: Path,
) -> None:
    gitignore_path = PROJECT_ROOT / ".gitignore"
    workflow_path = PROJECT_ROOT / ".github" / "workflows" / "signal_bot.yml"

    assert gitignore_path.exists()
    assert workflow_path.exists()

    gitignore_text = gitignore_path.read_text(encoding="utf-8")
    for required_pattern in (".venv/", ".env", "__pycache__/", ".pytest_cache/", ".DS_Store"):
        assert required_pattern in gitignore_text
    assert "state/h1_cache.json" not in gitignore_text
    assert "state/bot_state.json" not in gitignore_text

    wf_text = workflow_path.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in wf_text
    assert "schedule:" not in wf_text
    assert 'python-version: "3.11"' in wf_text
    assert "pip install -r requirements.txt" in wf_text
    assert "python main.py" in wf_text
    assert "TWELVEDATA_API_KEY: ${{ secrets.TWELVEDATA_API_KEY }}" in wf_text
    assert "TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}" in wf_text
    assert "TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}" in wf_text
    assert "state/bot_state.json" in wf_text
    assert "state/h1_cache.json" in wf_text
    assert "[skip ci]" in wf_text
    assert "git pull --rebase" in wf_text

    # Real Git simulation under `bash -eo pipefail` against a bare remote repository!
    origin_dir = tmp_path / "origin.git"
    work_dir = tmp_path / "work"
    other_dir = tmp_path / "other_clone"

    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_dir)], check=True)
    subprocess.run(["git", "clone", str(origin_dir), str(work_dir)], check=True)
    subprocess.run(["git", "-C", str(work_dir), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(work_dir), "config", "user.email", "test@example.com"], check=True)

    # Copy actual .gitignore and initial state/bot_state.json into test repo
    (work_dir / ".gitignore").write_text(gitignore_text, encoding="utf-8")
    (work_dir / "state").mkdir(parents=True, exist_ok=True)
    (work_dir / "state" / "bot_state.json").write_text('{"updated_at_utc": null}\n', encoding="utf-8")
    (work_dir / "README.md").write_text("# V4 Bot\n", encoding="utf-8")

    # Verify `git check-ignore` ignores .env/.venv/.DS_Store and NEVER ignores state JSON files
    for ignored_candidate in (".env", ".venv/bin/python", "__pycache__/x.pyc", ".pytest_cache/v", ".DS_Store"):
        res_ig = subprocess.run(
            ["git", "-C", str(work_dir), "check-ignore", ignored_candidate],
            capture_output=True,
            text=True,
        )
        assert res_ig.returncode == 0, f"Expected {ignored_candidate} to be ignored by .gitignore"

    for tracked_state in ("state/bot_state.json", "state/h1_cache.json"):
        res_st = subprocess.run(
            ["git", "-C", str(work_dir), "check-ignore", tracked_state],
            capture_output=True,
            text=True,
        )
        assert res_st.returncode == 1, f"{tracked_state} must NOT be ignored by .gitignore"

    subprocess.run(["git", "-C", str(work_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work_dir), "commit", "-m", "initial"], check=True)
    subprocess.run(["git", "-C", str(work_dir), "push", "-u", "origin", "main"], check=True)

    marker = "- name: Commit and push updated state files"
    run_idx = wf_text.index("run: |", wf_text.index(marker))
    commit_step_lines = ["set -eo pipefail"]
    for raw_line in wf_text[run_idx + len("run: |"):].splitlines():
        if not raw_line.strip():
            commit_step_lines.append("")
        elif raw_line.startswith("          "):
            commit_step_lines.append(raw_line[10:])
    commit_step_script = "\n".join(commit_step_lines)

    env_git = {"PATH": subprocess.os.environ.get("PATH", ""), "GITHUB_REF_NAME": "main"}

    # Case A: No state changes (even if an unrelated file README.md is modified) -> 0 commits!
    (work_dir / "README.md").write_text("# Unrelated dirty edit\n", encoding="utf-8")
    subprocess.run(["bash", "-c", commit_step_script], cwd=work_dir, env=env_git, check=True)
    log_a = subprocess.run(
        ["git", "-C", str(origin_dir), "rev-list", "--count", "main"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert int(log_a.stdout.strip()) == 1

    # Case B: bot_state.json modified while h1_cache.json does NOT exist yet -> commits ONLY bot_state.json!
    (work_dir / "state" / "bot_state.json").write_text('{"updated_at_utc": "2026-01-13T08:15:00Z"}\n', encoding="utf-8")
    subprocess.run(["bash", "-c", commit_step_script], cwd=work_dir, env=env_git, check=True)
    log_b = subprocess.run(
        ["git", "-C", str(origin_dir), "log", "-1", "--name-only", "--pretty=format:%s"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[skip ci]" in log_b.stdout
    assert "state/bot_state.json" in log_b.stdout
    assert "README.md" not in log_b.stdout

    # Case C: Concurrent commit pushed to origin/main while bot creates h1_cache.json & updates bot_state.json
    subprocess.run(["git", "clone", str(origin_dir), str(other_dir)], check=True)
    subprocess.run(["git", "-C", str(other_dir), "config", "user.name", "Other"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "config", "user.email", "other@example.com"], check=True)
    (other_dir / "NOTES.txt").write_text("concurrent push\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other_dir), "add", "NOTES.txt"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "commit", "-m", "concurrent commit"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "push", "origin", "main"], check=True)

    (work_dir / "state" / "bot_state.json").write_text('{"updated_at_utc": "2026-01-13T08:30:00Z"}\n', encoding="utf-8")
    (work_dir / "state" / "h1_cache.json").write_text(json.dumps({"XAU/USD": {"hour_bucket": "08"}}) + "\n", encoding="utf-8")
    subprocess.run(["bash", "-c", commit_step_script], cwd=work_dir, env=env_git, check=True)

    log_c = subprocess.run(
        ["git", "-C", str(origin_dir), "rev-list", "--count", "main"],
        capture_output=True,
        text=True,
        check=True,
    )
    # 1 initial + 1 Case B + 1 concurrent + 1 Case C rebased = 4 commits on origin/main!
    assert int(log_c.stdout.strip()) == 4

    # Case D: Conflicting edit on the EXACT SAME LINE of state/bot_state.json in origin/main
    subprocess.run(["git", "-C", str(other_dir), "pull", "--rebase", "origin", "main"], check=True)
    (other_dir / "state" / "bot_state.json").write_text('{"updated_at_utc": "CONCURRENT_OLDER_RUN"}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(other_dir), "add", "state/bot_state.json"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "commit", "-m", "older conflicting state"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "push", "origin", "main"], check=True)

    (work_dir / "state" / "bot_state.json").write_text('{"updated_at_utc": "LATEST_BOT_RUN_WINS"}\n', encoding="utf-8")
    subprocess.run(["bash", "-c", commit_step_script], cwd=work_dir, env=env_git, check=True)

    latest_blob = subprocess.run(
        ["git", "-C", str(origin_dir), "show", "main:state/bot_state.json"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "LATEST_BOT_RUN_WINS" in latest_blob.stdout


def test_main_default_provider_wiring_429_recovery_paper_mode_and_same_bar_fill_sl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise main.py default TwelveDataProvider wiring (with 5s/10s 429 backoff),
    paper_mode=true end-to-end alerts, and same-bar ORDER_FILLED + TRADE_CLOSED_SL ordering.
    """
    monkeypatch.setenv("TWELVEDATA_API_KEY", "shared_live_td_key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "555:PAPER_TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100777")

    raw_cfg = json.loads((PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"))
    raw_cfg["paper_mode"] = True
    cfg_file = tmp_path / "symbols_paper.json"
    cfg_file.write_text(json.dumps(raw_cfg, indent=2), encoding="utf-8")

    state_file = tmp_path / "bot_state.json"
    h1_cache_file = tmp_path / "h1_cache.json"

    # Seed an armed watch so the next M15 close triggers NEW_PENDING via real TwelveDataProvider HTTP parsing
    _, bundle_trig = build_arm_and_trigger_bundles()
    mgr = StateManager(state_file)
    st = mgr.load()
    st.get_symbol("XAUUSD").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    mgr.save(st)

    # Build raw Twelve Data JSON payloads (including forming index-0 bars so drop_forming strips them)
    h1_records = [
        {"datetime": "2026-01-13 06:00:00", "open": "2010", "high": "2013", "low": "2008", "close": "2011"},
        *[b.to_cache_dict() for b in bundle_trig.h1],
    ]
    m15_records = [
        {"datetime": "2026-01-13 06:30:00", "open": "2015", "high": "2016", "low": "2014", "close": "2015"},
        *[b.to_cache_dict() for b in bundle_trig.m15],
    ]

    td_calls: list[str] = []
    sleeps: list[float] = []

    def fake_td_get(self_sess: Any, url: str, params: dict[str, Any], timeout: int) -> MagicMock:
        interval = params["interval"]
        td_calls.append(interval)
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {}
        resp.raise_for_status.return_value = None
        # First M15 call hits Twelve Data 429 (shared key collision with legacy bot!)
        if interval == "15min" and td_calls.count("15min") == 1:
            resp.json.return_value = {
                "status": "error",
                "code": 429,
                "message": "You have run out of API credits for the current minute.",
            }
            return resp
        resp.json.return_value = {"values": h1_records if interval == "1h" else m15_records}
        return resp

    tg_messages: list[str] = []

    def fake_tg_post(self_sess: Any, url: str, json: dict[str, Any], timeout: int) -> MagicMock:
        tg_messages.append(json["text"])
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        return resp

    monkeypatch.setattr("requests.Session.get", fake_td_get)
    monkeypatch.setattr("requests.Session.post", fake_tg_post)

    # 1. Run with dry_run=True via default TwelveDataProvider: recovers from 429, does NOT write h1_cache or state
    res_dry = run_orchestrator(
        dry_run=True,
        config_path=cfg_file,
        state_path=state_file,
        h1_cache_path=h1_cache_file,
        dotenv_path=None,
        now_utc=datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc),
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert sleeps == [5.0]  # DEFAULT_429_BACKOFF_SECONDS = 5.0
    assert res_dry.paper_mode is True
    assert res_dry.formatted_messages[0].startswith("[V4-PAPER] NEW PENDING")
    assert tg_messages == []
    assert not h1_cache_file.exists()

    # 2. Run live (paper_mode=True): writes h1_cache.json, sends [V4-PAPER] NEW PENDING, saves pending_order
    res_live = run_orchestrator(
        dry_run=False,
        config_path=cfg_file,
        state_path=state_file,
        h1_cache_path=h1_cache_file,
        dotenv_path=None,
        now_utc=datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc),
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert res_live.telegram_sent_count == 1
    assert tg_messages[-1].startswith("[V4-PAPER] NEW PENDING")
    assert h1_cache_file.exists()

    pending = StateManager(state_file).load().get_symbol("XAUUSD").pending_order
    assert pending is not None
    entry_p = float(pending["entry"])
    sl_p = float(pending["sl"])

    # 3. Same-candle Fill + SL Hit -> must emit & send BOTH [V4-PAPER] ACTIVE and [V4-PAPER] CLOSED SUMMARY (SL HIT)
    m15_whipsaw = make_series_from_ohlc(
        [
            *[(b.open, b.high, b.low, b.close) for b in bundle_trig.m15.chronological()],
            (entry_p + 1.0, entry_p + 1.5, sl_p - 0.50, sl_p - 0.20),
        ],
        end_open_server="2026-01-13 08:30",
        interval_minutes=15,
    )
    bundle_whipsaw = MarketDataBundle(
        symbol="XAUUSD",
        data_symbol="XAU/USD",
        h1=bundle_trig.h1,
        m15=m15_whipsaw,
        pdh=bundle_trig.pdh,
        pdl=bundle_trig.pdl,
        h1_from_cache=True,
        fetched_at_server=m15_whipsaw[1].close_time_server,
    )
    mock_prov = MagicMock()
    mock_prov.api_key = "shared_live_td_key"
    mock_prov.fetch_market_data.return_value = bundle_whipsaw

    res_whipsaw = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_prov,
        now_utc=datetime(2026, 1, 13, 6, 45, 5, tzinfo=timezone.utc),
        sleep_fn=lambda _: None,
    )
    assert res_whipsaw.telegram_sent_count == 2
    assert tg_messages[-2].startswith("[V4-PAPER] ACTIVE (ORDER FILLED)")
    assert tg_messages[-1].startswith("[V4-PAPER] CLOSED SUMMARY (SL HIT -1.00R)")
    sym_after = StateManager(state_file).load().get_symbol("XAUUSD")
    assert sym_after.pending_order is None
    assert sym_after.active_trade is None
    assert sym_after.daily_trades == 1
    assert sym_after.daily_losses == 1


def test_main_cli_help_subprocess() -> None:
    proc = subprocess.run(
        [str(PROJECT_ROOT / ".venv" / "bin" / "python"), str(PROJECT_ROOT / "main.py"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--dry-run" in proc.stdout
    assert "--test-telegram" in proc.stdout


# ===========================================================================
# 6. Adversarial & Multi-Symbol Fault-Isolation Regression Tests
# ===========================================================================

def _make_multi_symbol_config(tmp_path: Path) -> Path:
    cfg = json.loads((PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"))
    xau_template = dict(cfg["symbols"][0])
    gbp_entry = dict(xau_template)
    gbp_entry.update(
        {
            "symbol": "GBPJPY",
            "broker_symbol": "GBPJPY.c",
            "data_symbol": "GBP/JPY",
            "digits": 2,
            "default_spread": 0.25,
        }
    )
    cfg["symbols"] = [xau_template, gbp_entry]
    out = tmp_path / "symbols_multi.json"
    out.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return out


def test_multi_symbol_partial_fetch_failure_evaluates_healthy_symbol_and_preserves_failed_symbol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td_key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TG_TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123")

    cfg_file = _make_multi_symbol_config(tmp_path)
    state_file = tmp_path / "bot_state.json"

    mgr = StateManager(state_file)
    st = mgr.load()
    st.get_symbol("XAUUSD").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    st.get_symbol("GBPJPY").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    mgr.save(st)

    _, bundle_trig = build_arm_and_trigger_bundles()
    bundle_gbp = MarketDataBundle(
        symbol="GBPJPY",
        data_symbol="GBP/JPY",
        h1=bundle_trig.h1,
        m15=bundle_trig.m15,
        pdh=bundle_trig.pdh,
        pdl=bundle_trig.pdl,
        h1_from_cache=True,
        fetched_at_server=bundle_trig.fetched_at_server,
    )

    def fake_fetch(sym_cfg: dict[str, Any], now_utc: Any = None, use_h1_cache: bool = True) -> MarketDataBundle:
        if sym_cfg["symbol"] == "XAUUSD":
            raise TwelveDataRateLimitError("Twelve Data 429 retries exhausted for XAU/USD")
        return bundle_gbp

    mock_provider = MagicMock()
    mock_provider.api_key = "td_key"
    mock_provider.fetch_market_data.side_effect = fake_fetch

    sent_texts: list[str] = []
    mock_tg_session = MagicMock()

    def fake_post(url: str, json: dict[str, Any], timeout: int) -> MagicMock:
        sent_texts.append(json["text"])
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        return resp

    mock_tg_session.post.side_effect = fake_post
    notifier = TelegramNotifier(bot_token="999:TG_TOK", chat_id="-100123", session=mock_tg_session)

    with pytest.raises(TwelveDataRateLimitError, match="XAU/USD"):
        run_orchestrator(
            config_path=cfg_file,
            state_path=state_file,
            dotenv_path=None,
            provider=mock_provider,
            notifier=notifier,
            now_utc=datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc),
        )

    # Healthy symbol #2 (GBPJPY) MUST have sent its Telegram alert & persisted its pending order!
    assert len(sent_texts) == 1
    assert "[V4-LDN] NEW PENDING — GBPJPY (GBPJPY.c)" in sent_texts[0]

    reloaded = StateManager(state_file).load()
    assert reloaded.get_symbol("GBPJPY").pending_order is not None
    # Failed symbol #1 (XAUUSD) MUST preserve its exact pre-failure armed watch state!
    assert reloaded.get_symbol("XAUUSD").pending_order is None
    assert reloaded.get_symbol("XAUUSD").watch_state == 1
    assert reloaded.get_symbol("XAUUSD").ref_sweep_price == 2001.5


def test_multi_symbol_partial_telegram_failure_rolls_back_unsent_symbol_without_phantom_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td_key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TG_TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123")

    cfg_file = _make_multi_symbol_config(tmp_path)
    state_file = tmp_path / "bot_state.json"

    mgr = StateManager(state_file)
    st = mgr.load()
    st.get_symbol("XAUUSD").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    st.get_symbol("GBPJPY").arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    mgr.save(st)

    _, bundle_trig = build_arm_and_trigger_bundles()

    def fake_fetch(sym_cfg: dict[str, Any], now_utc: Any = None, use_h1_cache: bool = True) -> MarketDataBundle:
        return MarketDataBundle(
            symbol=sym_cfg["symbol"],
            data_symbol=sym_cfg["data_symbol"],
            h1=bundle_trig.h1,
            m15=bundle_trig.m15,
            pdh=bundle_trig.pdh,
            pdl=bundle_trig.pdl,
            h1_from_cache=True,
            fetched_at_server=bundle_trig.fetched_at_server,
        )

    mock_provider = MagicMock()
    mock_provider.api_key = "td_key"
    mock_provider.fetch_market_data.side_effect = fake_fetch

    call_idx = [0]
    mock_tg_session = MagicMock()

    def fake_post(url: str, json: dict[str, Any], timeout: int) -> MagicMock:
        call_idx[0] += 1
        resp = MagicMock()
        if call_idx[0] == 1:
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
        else:
            resp.status_code = 500
            resp.json.return_value = {"ok": False, "description": "Telegram outage on 2nd symbol"}
        return resp

    mock_tg_session.post.side_effect = fake_post
    notifier = TelegramNotifier(
        bot_token="999:TG_TOK",
        chat_id="-100123",
        session=mock_tg_session,
        max_retries=0,
    )

    with pytest.raises(TelegramNotifyError, match="Telegram outage on 2nd symbol"):
        run_orchestrator(
            config_path=cfg_file,
            state_path=state_file,
            dotenv_path=None,
            provider=mock_provider,
            notifier=notifier,
            now_utc=datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc),
        )

    reloaded = StateManager(state_file).load()
    # Symbol #1 (XAUUSD) alert was delivered -> persisted!
    assert reloaded.get_symbol("XAUUSD").pending_order is not None
    # Symbol #2 (GBPJPY) alert failed -> MUST be rolled back (NO phantom pending order, bar not marked processed)!
    assert reloaded.get_symbol("GBPJPY").pending_order is None
    assert reloaded.get_symbol("GBPJPY").watch_state == 1
    assert reloaded.get_symbol("GBPJPY").last_m15_bar_time is None


def test_same_bar_fill_and_sl_partial_telegram_failure_queues_and_flushes_retry_notification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td_key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TG_TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123")

    cfg_file = tmp_path / "symbols.json"
    cfg_file.write_text((PROJECT_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"), encoding="utf-8")
    state_file = tmp_path / "bot_state.json"

    _, bundle_trig = build_arm_and_trigger_bundles()
    entry_p = 2009.30
    sl_p = 2001.20
    mgr = StateManager(state_file)
    st = mgr.load()
    st.get_symbol("XAUUSD").pending_order = make_sample_order(
        entry=entry_p,
        sl=sl_p,
        tp=2041.70,
        risk_dist=8.10,
        created_at_server="2026-01-13T08:30:00+02:00",
    )
    mgr.save(st)

    m15_whipsaw = make_series_from_ohlc(
        [
            *[(b.open, b.high, b.low, b.close) for b in bundle_trig.m15.chronological()],
            (entry_p + 1.0, entry_p + 1.5, sl_p - 0.50, sl_p - 0.20),
        ],
        end_open_server="2026-01-13 08:30",
        interval_minutes=15,
    )
    bundle_whipsaw = MarketDataBundle(
        symbol="XAUUSD",
        data_symbol="XAU/USD",
        h1=bundle_trig.h1,
        m15=m15_whipsaw,
        pdh=bundle_trig.pdh,
        pdl=bundle_trig.pdl,
        h1_from_cache=True,
        fetched_at_server=m15_whipsaw[1].close_time_server,
    )

    mock_provider = MagicMock()
    mock_provider.api_key = "td_key"
    mock_provider.fetch_market_data.return_value = bundle_whipsaw

    sent_texts: list[str] = []
    fail_second = [True]
    mock_tg_session = MagicMock()

    def fake_post(url: str, json: dict[str, Any], timeout: int) -> MagicMock:
        resp = MagicMock()
        if fail_second[0] and len(sent_texts) == 1:
            resp.status_code = 502
            resp.json.return_value = {"ok": False, "description": "Bad Gateway on 2nd event"}
            return resp
        sent_texts.append(json["text"])
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        return resp

    mock_tg_session.post.side_effect = fake_post
    notifier = TelegramNotifier(
        bot_token="999:TG_TOK",
        chat_id="-100123",
        session=mock_tg_session,
        max_retries=0,
    )

    # Run 1: ORDER_FILLED succeeds, TRADE_CLOSED_SL fails -> state saved + 2nd alert queued!
    with pytest.raises(TelegramNotifyError, match="Bad Gateway on 2nd event"):
        run_orchestrator(
            config_path=cfg_file,
            state_path=state_file,
            dotenv_path=None,
            provider=mock_provider,
            notifier=notifier,
            now_utc=datetime(2026, 1, 13, 6, 45, 5, tzinfo=timezone.utc),
        )

    assert len(sent_texts) == 1
    assert sent_texts[0].startswith("[V4-LDN] ACTIVE (ORDER FILLED)")

    saved_mid = StateManager(state_file).load()
    assert saved_mid.get_symbol("XAUUSD").pending_order is None
    assert saved_mid.get_symbol("XAUUSD").active_trade is None
    assert len(saved_mid.pending_notifications) == 1
    assert saved_mid.pending_notifications[0].startswith("[V4-LDN] CLOSED SUMMARY (SL HIT -1.00R)")

    # Dry-run previews queued alert without sending or clearing disk queue
    dry_res = run_orchestrator(
        dry_run=True,
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 6, 46, 0, tzinfo=timezone.utc),
    )
    assert len(dry_res.formatted_messages) == 1
    assert len(StateManager(state_file).load().pending_notifications) == 1

    # Run 2: Next cron run flushes queued CLOSED SUMMARY without duplicating ORDER_FILLED!
    fail_second[0] = False
    res_flush = run_orchestrator(
        config_path=cfg_file,
        state_path=state_file,
        dotenv_path=None,
        provider=mock_provider,
        notifier=notifier,
        now_utc=datetime(2026, 1, 13, 6, 46, 5, tzinfo=timezone.utc),
    )
    assert res_flush.telegram_sent_count == 1
    assert len(sent_texts) == 2
    assert sent_texts[1].startswith("[V4-LDN] CLOSED SUMMARY (SL HIT -1.00R)")

    raw_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert "pending_notifications" not in raw_after


def test_twelve_data_429_full_minute_schedule_no_double_throttle_and_post_sleep_candle_boundary(
    tmp_path: Path,
) -> None:
    # 1. Verify 4 retries (5s, 10s, 20s, 30s = 65s > 60s) across 2 symbols (10 HTTP attempts)
    # never triggers double-throttling from rejected 429 responses!
    mock_session = MagicMock()
    sleeps: list[float] = []
    # Start 4s BEFORE 08:15:00 Server Time (06:14:56 UTC); 429 retries advance live clock past 08:15:00!
    live_clock = [datetime(2026, 1, 13, 6, 14, 56, tzinfo=timezone.utc)]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        live_clock[0] = live_clock[0] + timedelta(seconds=sec)

    resp_429 = MagicMock()
    resp_429.status_code = 200
    resp_429.headers = {}
    resp_429.raise_for_status.return_value = None
    resp_429.json.return_value = {"status": "error", "code": 429, "message": "Minute quota exceeded"}

    resp_h1_ok = MagicMock()
    resp_h1_ok.status_code = 200
    resp_h1_ok.headers = {}
    resp_h1_ok.raise_for_status.return_value = None
    resp_h1_ok.json.return_value = {
        "values": [
            {"datetime": "2026-01-13 06:00:00", "open": "2010", "high": "2015", "low": "2008", "close": "2012"},
            {"datetime": "2026-01-13 05:00:00", "open": "2005", "high": "2012", "low": "2003", "close": "2010"},
            {"datetime": "2026-01-12 15:00:00", "open": "1990", "high": "2020", "low": "1985", "close": "2005"},
        ]
    }

    # M15 response arrives AFTER clock crossed 06:15:00 UTC (08:15:00 Server):
    # 06:15:00 UTC (08:15 Server) is forming; 06:00:00 UTC (08:00 Server, close=08:15) is NEWLY CLOSED!
    resp_m15_ok = MagicMock()
    resp_m15_ok.status_code = 200
    resp_m15_ok.headers = {}
    resp_m15_ok.raise_for_status.return_value = None
    resp_m15_ok.json.return_value = {
        "values": [
            {"datetime": "2026-01-13 06:15:00", "open": "2012", "high": "2014", "low": "2011", "close": "2013"},
            {"datetime": "2026-01-13 06:00:00", "open": "2008", "high": "2013", "low": "2007", "close": "2012"},
            {"datetime": "2026-01-13 05:45:00", "open": "2006", "high": "2009", "low": "2005", "close": "2008"},
        ]
    }

    # 4 failed 429s on H1 (5+10+20+30 = 65s!) + 1 H1 OK + 4 failed 429s on M15 + 1 M15 OK = 10 total HTTP calls!
    mock_session.get.side_effect = [
        resp_429,
        resp_429,
        resp_429,
        resp_429,
        resp_h1_ok,
        resp_429,
        resp_429,
        resp_429,
        resp_429,
        resp_m15_ok,
    ]

    provider = TwelveDataProvider(
        api_key="shared_key",
        session=mock_session,
        cache_path=tmp_path / "h1_cache.json",
        max_requests_per_minute=8,
        max_429_retries=orchestrator.DEFAULT_429_MAX_RETRIES,
        retry_backoff_seconds=orchestrator.DEFAULT_429_BACKOFF_SECONDS,
        max_retry_delay_seconds=orchestrator.DEFAULT_429_MAX_DELAY_SECONDS,
        sleep_fn=fake_sleep,
        now_fn=lambda: live_clock[0],
    )

    bundle = provider.fetch_market_data({"symbol": "XAUUSD", "data_symbol": "XAU/USD"}, now_utc=None)
    assert sleeps == [5.0, 10.0, 20.0, 30.0, 5.0, 10.0, 20.0, 30.0]
    assert sum(sleeps[:4]) == 65.0  # Crosses full 60-second minute boundary!
    # Newly closed 08:00 Server candle MUST NOT be dropped using stale pre-sleep 08:14:56 timestamp!
    assert bundle.m15[1].time_server.hour == 8 and bundle.m15[1].time_server.minute == 0
    assert bundle.m15[1].close == 2012.0


def test_workflow_actual_script_prevents_json_splicing_and_runs_on_partial_failure(
    tmp_path: Path,
) -> None:
    wf_text = (PROJECT_ROOT / ".github" / "workflows" / "signal_bot.yml").read_text(encoding="utf-8")
    assert "(success() || failure())" in wf_text

    # Extract the EXACT bash script under `Commit and push updated state files` -> `run: |`
    marker = "- name: Commit and push updated state files"
    idx = wf_text.index(marker)
    run_idx = wf_text.index("run: |", idx)
    raw_block = wf_text[run_idx + len("run: |"):].splitlines()
    script_lines = ["set -eo pipefail"]
    for line in raw_block:
        if not line.strip():
            script_lines.append("")
        elif line.startswith("          "):
            script_lines.append(line[10:])
    actual_workflow_script = "\n".join(script_lines)

    origin_dir = tmp_path / "origin.git"
    work_dir = tmp_path / "work"
    other_dir = tmp_path / "other"

    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin_dir)], check=True)
    subprocess.run(["git", "clone", str(origin_dir), str(work_dir)], check=True)
    subprocess.run(["git", "-C", str(work_dir), "config", "user.name", "Init"], check=True)
    subprocess.run(["git", "-C", str(work_dir), "config", "user.email", "init@test.com"], check=True)

    base_state = {
        "schema_version": 1,
        "strategy": "V4_London",
        "updated_at_utc": "2026-01-13T08:00:00Z",
        "symbols": {
            "XAUUSD": {
                "trading_date_server": "2026-01-13",
                "daily_trades": 0,
                "daily_losses": 0,
                "last_m15_bar_time": "2026-01-13T07:45:00+02:00",
                "watch_state": 1,
                "watch_source": "H1_FVG",
                "ref_sweep_price": 2001.5,
                "ref_sweep_time": "2026-01-13T08:00:00+02:00",
                "watch_invalid": 2000.0,
                "pending_order": None,
                "active_trade": None,
            }
        },
    }
    (work_dir / "state").mkdir()
    (work_dir / "state" / "bot_state.json").write_text(json.dumps(base_state, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work_dir), "commit", "-m", "base"], check=True)
    subprocess.run(["git", "-C", str(work_dir), "push", "-u", "origin", "main"], check=True)

    # Concurrent clone pushes BOTH a docs file AND non-overlapping bot_state.json lines (pending_order dict)
    subprocess.run(["git", "clone", str(origin_dir), str(other_dir)], check=True)
    subprocess.run(["git", "-C", str(other_dir), "config", "user.name", "Other"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "config", "user.email", "other@test.com"], check=True)
    older_state = json.loads(json.dumps(base_state))
    older_state["updated_at_utc"] = "2026-01-13T08:15:00Z"
    older_state["symbols"]["XAUUSD"]["watch_state"] = 0
    older_state["symbols"]["XAUUSD"]["pending_order"] = {"entry": 2005.0, "sl": 2000.0}
    (other_dir / "state" / "bot_state.json").write_text(json.dumps(older_state, indent=2) + "\n", encoding="utf-8")
    (other_dir / "JOURNAL_NOTE.md").write_text("concurrent journal note\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(other_dir), "commit", "-m", "concurrent edit"], check=True)
    subprocess.run(["git", "-C", str(other_dir), "push", "origin", "main"], check=True)

    # Newer bot run updates watch_state=1 & ref_sweep_price=1999.5 while pending_order MUST remain None!
    newer_state = json.loads(json.dumps(base_state))
    newer_state["updated_at_utc"] = "2026-01-13T08:30:00Z"
    newer_state["symbols"]["XAUUSD"]["last_m15_bar_time"] = "2026-01-13T08:15:00+02:00"
    newer_state["symbols"]["XAUUSD"]["ref_sweep_price"] = 1999.5
    (work_dir / "state" / "bot_state.json").write_text(json.dumps(newer_state, indent=2) + "\n", encoding="utf-8")

    env_git = {"PATH": subprocess.os.environ.get("PATH", ""), "GITHUB_REF_NAME": "main"}
    subprocess.run(["bash", "-c", actual_workflow_script], cwd=work_dir, env=env_git, check=True)

    pushed_raw = subprocess.run(
        ["git", "-C", str(origin_dir), "show", "main:state/bot_state.json"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pushed_json = json.loads(pushed_raw)
    # Exact atomic snapshot preserved (NO spliced pending_order from older_state!)
    assert pushed_json == newer_state
    assert pushed_json["symbols"]["XAUUSD"]["watch_state"] == 1
    assert pushed_json["symbols"]["XAUUSD"]["pending_order"] is None

    # Concurrent JOURNAL_NOTE.md commit on origin/main is ALSO preserved via rebase!
    journal_blob = subprocess.run(
        ["git", "-C", str(origin_dir), "show", "main:JOURNAL_NOTE.md"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert journal_blob == "concurrent journal note\n"


def test_empty_env_var_populated_by_dotenv_and_half_up_price_and_3digit_usd_commodity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Empty string env var in shell should be populated from .env
    env_file = tmp_path / ".env"
    env_file.write_text("TWELVEDATA_API_KEY=real_dotenv_key\n", encoding="utf-8")
    monkeypatch.setenv("TWELVEDATA_API_KEY", "   ")
    load_dotenv_file(env_file, override=False)
    import os
    assert os.environ["TWELVEDATA_API_KEY"] == "real_dotenv_key"

    # 2. 3-digit USOIL ($ prefix) & half-up MissedBoat rounding (2000.00 + 2.5 * 3.65 = 2009.125 -> 2009.13)
    oil_order = make_sample_order(
        symbol="USOIL",
        broker_symbol="USOIL.c",
        digits=3,
        entry=75.000,
        sl=74.645,
        tp=76.420,
        risk_dist=0.355,
    )
    ev_oil = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="USOIL",
        broker_symbol="USOIL.c",
        timestamp_server="2026-01-13T08:45:00+02:00",
        order=oil_order,
    )
    msg_oil = format_new_pending(ev_oil)
    assert "SL: 74.645 ($0.355 / 355 pts)" in msg_oil

    half_order = make_sample_order(
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        digits=2,
        entry=2000.00,
        sl=1996.35,
        tp=2014.60,
        risk_dist=3.65,
    )
    ev_half = StrategyEvent(
        event_type=EVENT_NEW_PENDING,
        symbol="XAUUSD",
        broker_symbol="XAUUSD.c",
        timestamp_server="2026-01-13T08:45:00+02:00",
        order=half_order,
    )
    msg_half = format_new_pending(ev_half)
    assert "MissedBoat > 2.5R (@ 2009.13)" in msg_half


