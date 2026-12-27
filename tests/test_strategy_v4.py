"""Comprehensive unit & lifecycle tests for SMC Hybrid London V4 (Phase 1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.data_provider import (
    Bar,
    BarSeries,
    MarketDataBundle,
    TwelveDataError,
    TwelveDataProvider,
    calculate_pdh_pdl,
    should_fetch_market_data,
)
from src.state_manager import (
    BotState,
    StateManager,
    SymbolState,
    load_symbols_config,
)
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
    build_h1_poi_pool,
    calc_atr_wilder,
    compute_position_sizing,
    compute_structure_5bar,
    evaluate_all_symbols,
    evaluate_symbol,
    find_recent_h1_fractals,
    is_fractal_high,
    is_fractal_low,
    normalize_price,
)
from src.time_utils import (
    get_server_date_str,
    is_london_killzone,
    is_rollover_hour,
    is_trading_day,
    should_reset_daily_quota,
    to_server_time,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Synthetic Bar Builders (Chronological oldest -> newest -> closed BarSeries)
# ---------------------------------------------------------------------------

def make_bar(
    server_ts_str: str,
    o: float,
    h: float,
    l: float,
    c: float,
    interval_minutes: int = 15,
) -> Bar:
    """Create a closed Bar given a naive IC Markets Server Time string 'YYYY-MM-DD HH:MM'."""
    # Attach winter +02:00 fixed server offset for deterministic synthetic tests
    server_tz = timezone(timedelta(hours=2), name="ICM_SERVER")
    dt_naive = datetime.strptime(server_ts_str, "%Y-%m-%d %H:%M")
    dt_server = dt_naive.replace(tzinfo=server_tz)
    dt_utc = dt_server.astimezone(timezone.utc)
    return Bar(
        time_utc=dt_utc,
        time_server=dt_server,
        open=float(o),
        high=float(h),
        low=float(l),
        close=float(c),
        interval_minutes=interval_minutes,
    )


def make_series_from_ohlc(
    ohlc_chronological: list[tuple[float, float, float, float]],
    end_open_server: str = "2026-01-13 08:30",
    interval_minutes: int = 15,
) -> BarSeries:
    """Build a closed BarSeries from chronological (oldest -> newest) OHLC tuples."""
    server_tz = timezone(timedelta(hours=2), name="ICM_SERVER")
    end_dt = datetime.strptime(end_open_server, "%Y-%m-%d %H:%M").replace(tzinfo=server_tz)
    step = timedelta(minutes=interval_minutes)
    total = len(ohlc_chronological)
    bars: list[Bar] = []
    for idx, (o, h, l, c) in enumerate(ohlc_chronological):
        bar_dt = end_dt - step * (total - 1 - idx)
        bars.append(
            Bar(
                time_utc=bar_dt.astimezone(timezone.utc),
                time_server=bar_dt,
                open=float(o),
                high=float(h),
                low=float(l),
                close=float(c),
                interval_minutes=interval_minutes,
            )
        )
    return BarSeries.from_closed_bars(bars, interval_minutes=interval_minutes)


def build_bullish_h1_context(end_open_server: str = "2026-01-13 07:00") -> BarSeries:
    """Construct closed H1 series with confirmed Bullish BOS, range [1990, 2030], mid50 = 2010,
    and an unmitigated H1 Discount Bullish FVG [2000, 2005] + paired H1 OB [1996, 2000].
    """
    # 15 chronological H1 bars (oldest -> newest = H1[1])
    # Swing High fractal forms at 2012, Swing Low at 1990, then Bull BOS above 2012 up to 2030
    ohlc = [
        (2002, 2005, 1998, 2003),  # 15
        (2003, 2007, 2001, 2006),  # 14
        (2006, 2012, 2004, 2009),  # 13 -> Fractal High 2012 (p=13 confirmed when i=11 closes)
        (2009, 2010, 2002, 2003),  # 12
        (2003, 2005, 1999, 2000),  # 11
        (2000, 2001, 1990, 1995),  # 10 -> Fractal Low 1990 (minLowInLeg = 1990)
        (1995, 1999, 1993, 1998),  # 9
        (1998, 2000, 1996, 1999),  # 8 -> OB candle (i+2 = 8): [1996, 2000]
        (1999, 2016, 1998, 2015),  # 7 -> Bull BOS! Close 2015 > 2012, impulse middle bar
        (2015, 2022, 2005, 2020),  # 6 -> Completes Bull H1 FVG [2000, 2005] (fTop 2005 <= mid50 2010)
        (2020, 2030, 2018, 2026),  # 5 -> Peak 2030 -> range [1990, 2030], mid50 = 2010.0
        (2026, 2027, 2016, 2018),  # 4 -> Pullback stays > 2005 (unmitigated)
        (2018, 2020, 2012, 2014),  # 3 -> Pullback stays > 2005 (unmitigated)
        (2014, 2016, 2008, 2010),  # 2 -> k=2 low is 2008 > 2005 (unmitigated!)
        (2010, 2012, 2003, 2006),  # 1 -> H1[1] grace bar dipped to 2003 inside FVG [2000, 2005]
    ]
    return make_series_from_ohlc(ohlc, end_open_server=end_open_server, interval_minutes=60)


def build_bearish_h1_context(end_open_server: str = "2026-01-13 07:00") -> BarSeries:
    """Construct closed H1 series with confirmed Bearish BOS, range [1990, 2030], mid50 = 2010,
    and an unmitigated H1 Premium Bearish FVG [2015, 2020] + paired H1 OB [2020, 2024].
    """
    ohlc = [
        (2018, 2022, 2015, 2017),  # 15
        (2017, 2019, 2013, 2014),  # 14
        (2014, 2016, 2008, 2011),  # 13 -> Fractal Low 2008
        (2011, 2018, 2010, 2017),  # 12
        (2017, 2021, 2015, 2020),  # 11
        (2020, 2030, 2019, 2025),  # 10 -> Fractal High 2030 (maxHighInLeg = 2030)
        (2025, 2027, 2021, 2022),  # 9
        (2022, 2024, 2020, 2021),  # 8 -> OB candle (i+2 = 8): [2020, 2024]
        (2021, 2022, 2004, 2005),  # 7 -> Bear BOS! Close 2005 < 2008, impulse middle bar
        (2005, 2015, 1998, 2000),  # 6 -> Completes Bear H1 FVG [2015, 2020] (fBot 2015 >= mid50 2010)
        (2000, 2002, 1990, 1994),  # 5 -> Trough 1990 -> range [1990, 2030], mid50 = 2010.0
        (1994, 2004, 1993, 2002),  # 4 -> Pullback stays < 2015
        (2002, 2008, 2000, 2006),  # 3 -> Pullback stays < 2015
        (2006, 2012, 2004, 2010),  # 2 -> k=2 high is 2012 < 2015 (unmitigated!)
        (2010, 2017, 2008, 2014),  # 1 -> H1[1] grace bar tapped 2017 inside FVG [2015, 2020]
    ]
    return make_series_from_ohlc(ohlc, end_open_server=end_open_server, interval_minutes=60)


@pytest.fixture
def default_configs() -> tuple[dict[str, Any], dict[str, Any]]:
    global_cfg = load_symbols_config(PROJECT_ROOT / "config" / "symbols.json")
    sym_cfg = dict(global_cfg["symbols"][0])
    return global_cfg, sym_cfg


# ===========================================================================
# 1. Config & Stateless Persistence Tests
# ===========================================================================

def test_project_config_and_initial_state_files_valid() -> None:
    cfg = load_symbols_config(PROJECT_ROOT / "config" / "symbols.json")
    assert cfg["paper_mode"] is False
    assert cfg["account_balance"] == 1500
    assert cfg["account_currency"] == "USC"
    assert cfg["fixed_lot_override"] == 0.01
    assert cfg["risk_percent"] == 1.0
    assert len(cfg["symbols"]) == 1

    xau = cfg["symbols"][0]
    assert xau["symbol"] == "XAUUSD"
    assert xau["broker_symbol"] == "XAUUSD.c"
    assert xau["data_symbol"] == "XAU/USD"
    assert xau["digits"] == 2
    assert xau["default_spread"] == 0.25
    assert xau["start_hour_server"] == 8
    assert xau["end_hour_server"] == 11
    assert xau["skip_friday"] is True
    assert xau["target_rr"] == 4.0

    mgr = StateManager(PROJECT_ROOT / "state" / "bot_state.json")
    st = mgr.load()
    assert st.strategy == "V4_London"
    xau_state = st.get_symbol("XAUUSD")
    assert xau_state.watch_state == 0
    assert xau_state.pending_order is None
    assert xau_state.active_trade is None


def test_state_manager_atomic_roundtrip_and_missing_file(tmp_path: Path) -> None:
    state_file = tmp_path / "nested" / "bot_state.json"
    mgr = StateManager(state_file)

    # Non-existent file loads fresh BotState
    state = mgr.load()
    sym = state.get_symbol("XAUUSD")
    sym.daily_trades = 1
    sym.daily_losses = 1
    sym.arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:15:00+02:00", 2000.0)
    sym.mark_m15_bar_processed("2026-01-13T08:00:00+02:00")

    mgr.save(state)
    assert state_file.exists()

    reloaded = mgr.load()
    assert reloaded.updated_at_utc is not None
    r_sym = reloaded.get_symbol("XAUUSD")
    assert r_sym.daily_trades == 1
    assert r_sym.daily_losses == 1
    assert r_sym.watch_state == 1
    assert r_sym.watch_source == "H1_FVG"
    assert r_sym.ref_sweep_price == 2001.5
    assert r_sym.watch_invalid == 2000.0
    assert r_sym.is_duplicate_m15_bar("2026-01-13T08:00:00+02:00") is True
    assert r_sym.is_duplicate_m15_bar("2026-01-13T08:15:00+02:00") is False


# ===========================================================================
# 2. Timezone & IC Markets Server Time Tests (US DST Parity)
# ===========================================================================

def test_server_time_winter_est_and_summer_edt_and_us_uk_dst_gap() -> None:
    # Winter (January: NY is EST = UTC-5 -> IC Markets Server is UTC+2)
    # 17:00 NY = 22:00 UTC -> 00:00 next day Server Time
    dt_winter = to_server_time("2026-01-14 22:00:00", source_tz="UTC")
    assert dt_winter.strftime("%Y-%m-%d %H:%M:%S") == "2026-01-15 00:00:00"
    assert dt_winter.utcoffset() == timedelta(hours=2)

    # Summer (July: NY is EDT = UTC-4 -> IC Markets Server is UTC+3)
    # 17:00 NY = 21:00 UTC -> 00:00 next day Server Time
    dt_summer = to_server_time("2026-07-14 21:00:00", source_tz="UTC")
    assert dt_summer.strftime("%Y-%m-%d %H:%M:%S") == "2026-07-15 00:00:00"
    assert dt_summer.utcoffset() == timedelta(hours=3)

    # Critical US/UK DST gap week: 2026-03-16 (US switched to EDT on Mar 8; UK still GMT until Mar 29)
    # IC Markets follows US DST (NY + 7h = UTC+3), so 05:00 UTC = 08:00 Server Time!
    dt_gap = to_server_time("2026-03-16T05:00:00Z")
    assert dt_gap.hour == 8
    assert dt_gap.utcoffset() == timedelta(hours=3)
    assert is_london_killzone(dt_gap) is True

    # Subtraction across US DST jump preserves exact real UTC elapsed seconds
    before_dst = to_server_time("2026-03-08T06:00:00Z")  # 01:00 EST -> 08:00+02:00
    after_dst = to_server_time("2026-03-08T08:00:00Z")   # 04:00 EDT -> 11:00+03:00
    assert (after_dst - before_dst) == timedelta(hours=2)


def test_killzone_weekday_rollover_and_quota_boundaries() -> None:
    # Killzone boundaries: 08:00 <= hour < 11
    assert is_london_killzone(to_server_time("2026-01-13 05:59:59")) is False  # 07:59:59 Server
    assert is_london_killzone(to_server_time("2026-01-13 06:00:00")) is True   # 08:00:00 Server
    assert is_london_killzone(to_server_time("2026-01-13 08:59:59")) is True   # 10:59:59 Server
    assert is_london_killzone(to_server_time("2026-01-13 09:00:00")) is False  # 11:00:00 Server

    # Trading days (2026-01-12 Mon .. 2026-01-18 Sun in Server Time)
    mon = to_server_time("2026-01-12 08:00:00")
    thu = to_server_time("2026-01-15 08:00:00")
    fri = to_server_time("2026-01-16 08:00:00")
    sat = to_server_time("2026-01-17 08:00:00")
    assert is_trading_day(mon, skip_friday=True) is True
    assert is_trading_day(thu, skip_friday=True) is True
    assert is_trading_day(fri, skip_friday=True) is False
    assert is_trading_day(fri, skip_friday=False) is True
    assert is_trading_day(sat, skip_friday=False) is False

    # Rollover 23:00 Server Time (21:00 UTC in winter)
    assert is_rollover_hour(to_server_time("2026-01-13 20:59:00")) is False
    assert is_rollover_hour(to_server_time("2026-01-13 21:00:00")) is True

    # Daily quota reset at 00:00 Server Time
    d1 = to_server_time("2026-01-13 21:59:00")  # 23:59 Jan 13 Server
    d2 = to_server_time("2026-01-13 22:00:00")  # 00:00 Jan 14 Server
    assert get_server_date_str(d1) == "2026-01-13"
    assert get_server_date_str(d2) == "2026-01-14"
    assert should_reset_daily_quota("2026-01-13", d1) is False
    assert should_reset_daily_quota("2026-01-13", d2) is True

    with pytest.raises(ValueError):
        to_server_time("")


# ===========================================================================
# 3. Data Provider, Zero-Lookahead MQL5 Series, PDH/PDL & H1 Cache Tests
# ===========================================================================

def test_bar_series_drops_forming_bar_and_blocks_index_zero() -> None:
    raw = [
        {"datetime": "2026-01-13 06:15:00", "open": 2010, "high": 2015, "low": 2009, "close": 2014},  # Forming at 08:20 Server
        {"datetime": "2026-01-13 06:00:00", "open": 2005, "high": 2011, "low": 2004, "close": 2010},  # Closed 08:00-08:15 Server
        {"datetime": "2026-01-13 05:45:00", "open": 2002, "high": 2006, "low": 2001, "close": 2005},  # Closed 07:45-08:00 Server
    ]
    now_srv = to_server_time("2026-01-13 06:20:00")  # 08:20 Server Time
    series = BarSeries.from_raw_records(raw, interval_minutes=15, now_server=now_srv, drop_forming=True)

    assert len(series) == 2
    assert series[1].close == 2010.0  # Latest closed bar = 08:00 Server
    assert series[2].close == 2005.0  # Previous closed bar = 07:45 Server

    with pytest.raises(IndexError):
        _ = series[0]
    with pytest.raises(IndexError):
        _ = series[-1]
    with pytest.raises(IndexError):
        _ = series[3]


def test_pdh_pdl_from_server_h1_weekday_and_monday() -> None:
    # Monday Jan 12 (22:00 UTC Jan 11 = 00:00 Mon Jan 12 Server Time!)
    # Friday Jan 9 bars vs Monday Jan 12 bars vs Tuesday Jan 13 bars
    bars = [
        make_bar("2026-01-09 10:00", 1980, 1995, 1970, 1990, interval_minutes=60),  # Fri
        make_bar("2026-01-09 16:00", 1990, 2002, 1965, 1985, interval_minutes=60),  # Fri (Hi=2002, Lo=1965)
        make_bar("2026-01-11 23:00", 1985, 2050, 1920, 1986, interval_minutes=60),  # Stray Sunday OTC glitch bar!
        make_bar("2026-01-12 00:00", 1986, 2010, 1982, 2005, interval_minutes=60),  # Mon 00:00 Server (22:00 Sun UTC)
        make_bar("2026-01-12 15:00", 2005, 2025, 1978, 2015, interval_minutes=60),  # Mon (Hi=2025, Lo=1978)
        make_bar("2026-01-13 07:00", 2015, 2040, 1960, 2020, interval_minutes=60),  # Tue today (must be excluded!)
    ]
    h1_series = BarSeries.from_closed_bars(bars, interval_minutes=60)

    # On Tuesday Jan 13 -> PDH/PDL must be Monday Jan 12 (2025 / 1978), excluding Tue 2040/1960
    tue_dt = to_server_time("2026-01-13 06:15:00")  # 08:15 Tue Server
    pdh_tue, pdl_tue = calculate_pdh_pdl(h1_series, current_server_dt=tue_dt)
    assert pdh_tue == 2025.0
    assert pdl_tue == 1978.0

    # On Monday Jan 12 -> PDH/PDL must be Friday Jan 9 (2002 / 1965), ignoring stray Sunday OTC bar!
    mon_bars = [b for b in bars if b.time_server.date() <= datetime(2026, 1, 12).date()]
    mon_series = BarSeries.from_closed_bars(mon_bars, interval_minutes=60)
    mon_dt = to_server_time("2026-01-12 06:15:00")  # 08:15 Mon Server
    pdh_mon, pdl_mon = calculate_pdh_pdl(mon_series, current_server_dt=mon_dt)
    assert pdh_mon == 2002.0
    assert pdl_mon == 1965.0


def test_twelve_data_h1_cache_saves_quota_and_throttles_rate(tmp_path: Path) -> None:
    cache_file = tmp_path / "h1_cache.json"
    mock_session = MagicMock()

    def fake_get(url: str, params: dict[str, Any], timeout: int) -> MagicMock:
        interval = params["interval"]
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if interval == "1h":
            resp.json.return_value = {
                "values": [
                    {"datetime": "2026-01-13 06:00:00", "open": "2010", "high": "2015", "low": "2008", "close": "2012"},  # 08:00 Server (forming)
                    {"datetime": "2026-01-13 05:00:00", "open": "2005", "high": "2012", "low": "2003", "close": "2010"},  # 07:00 Server (closed H1[1])
                    {"datetime": "2026-01-12 14:00:00", "open": "1990", "high": "2020", "low": "1985", "close": "2005"},  # Prev day Mon
                ]
            }
        else:
            resp.json.return_value = {
                "values": [
                    {"datetime": "2026-01-13 06:15:00", "open": "2011", "high": "2013", "low": "2010", "close": "2012"},
                    {"datetime": "2026-01-13 06:00:00", "open": "2010", "high": "2012", "low": "2009", "close": "2011"},
                ]
            }
        return resp

    mock_session.get.side_effect = fake_get
    sleeps: list[float] = []
    fake_clock = [100.0]

    provider = TwelveDataProvider(
        api_key="test_key",
        session=mock_session,
        cache_path=cache_file,
        max_requests_per_minute=8,
        sleep_fn=lambda s: (sleeps.append(s), fake_clock.__setitem__(0, fake_clock[0] + s)),
        clock_fn=lambda: fake_clock[0],
    )
    sym_cfg = {"symbol": "XAUUSD", "data_symbol": "XAU/USD"}

    # Run 1 at 08:05 Server (06:05 UTC): fetches H1 (miss) + M15 = 2 calls
    b1 = provider.fetch_market_data(sym_cfg, now_utc=datetime(2026, 1, 13, 6, 5, tzinfo=timezone.utc))
    assert b1.h1_from_cache is False
    assert b1.pdh == 2020.0 and b1.pdl == 1985.0
    assert mock_session.get.call_count == 2

    # Run 2 at 08:16 Server (06:16 UTC) on a FRESH provider instance (stateless cron simulation!):
    # Must load disk cache -> 0 H1 calls + 1 M15 call!
    provider2 = TwelveDataProvider(
        api_key="test_key",
        session=mock_session,
        cache_path=cache_file,
    )
    b2 = provider2.fetch_market_data(sym_cfg, now_utc=datetime(2026, 1, 13, 6, 16, tzinfo=timezone.utc))
    assert b2.h1_from_cache is True
    assert mock_session.get.call_count == 3  # Only +1 M15 request!

    # Test 8 req/min sliding window throttle on provider
    for _ in range(7):
        provider.fetch_m15("XAU/USD", now_utc=datetime(2026, 1, 13, 6, 16, tzinfo=timezone.utc))
    # Total calls on `provider` is now 2 + 7 = 9 within 60s -> must have throttled once!
    assert len(sleeps) == 1
    assert sleeps[0] > 59.0


def test_twelve_data_error_payload_raises(tmp_path: Path) -> None:
    mock_session = MagicMock()
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"status": "error", "code": 429, "message": "API credits exhausted"}
    mock_session.get.return_value = resp

    provider = TwelveDataProvider(api_key="bad_key", session=mock_session, cache_path=tmp_path / "c.json")
    with pytest.raises(TwelveDataError, match="429"):
        provider.fetch_m15("XAU/USD")


# ===========================================================================
# 4. Wilder's ATR(14) Exact MT5 Parity Test
# ===========================================================================

def test_wilder_atr14_matches_mt5_smma_formula() -> None:
    # 17 chronological closed bars -> 16 True Ranges with prev_close:
    # First 14 TRs = 2.0 each -> seed SMA(14) = 2.0
    # 15th TR = 16.0 -> ATR = (2.0 * 13 + 16.0) / 14 = 42.0 / 14 = 3.0
    # 16th TR (gap up from close 100 to high 117, low 110 -> TR = 17.0) -> ATR = (3.0 * 13 + 17.0) / 14 = 56.0 / 14 = 4.0
    ohlc: list[tuple[float, float, float, float]] = [(100.0, 102.0, 100.0, 101.0)]
    for _ in range(14):
        ohlc.append((101.0, 102.0, 100.0, 101.0))  # TR = max(2, |102-101|, |100-101|) = 2.0
    ohlc.append((101.0, 116.0, 100.0, 100.0))      # TR = 16.0 -> Wilder ATR = 3.0
    ohlc.append((110.0, 117.0, 110.0, 115.0))      # Gap from prev_close=100 -> TR = |117 - 100| = 17.0 -> Wilder ATR = 4.0

    series = make_series_from_ohlc(ohlc)
    atr = calc_atr_wilder(series, period=14)
    assert atr == pytest.approx(4.0, abs=1e-9)

    # Fewer than 14 bars returns 0.0 safely
    short_series = make_series_from_ohlc(ohlc[:10])
    assert calc_atr_wilder(short_series, period=14) == 0.0


# ===========================================================================
# 5. STATE 1: Zero-Lookahead 5-Bar Fractal Structure & Grade A/B BOS
# ===========================================================================

def test_zero_lookahead_fractal_does_not_confirm_at_p2_until_p3() -> None:
    # Spike at bar index 2 (only 1 newer bar at index 1!) -> must NOT confirm fractal high yet!
    ohlc_unconfirmed = [
        (100, 102, 99, 101),   # index 5
        (101, 103, 100, 102),  # index 4 (p+2 if p=2)
        (102, 104, 101, 103),  # index 3 (p+1 if p=2)
        (103, 120, 102, 105),  # index 2 -> HUGE spike 120, only 1 bar to its right!
        (105, 106, 101, 102),  # index 1
    ]
    s_unconfirmed = make_series_from_ohlc(ohlc_unconfirmed, interval_minutes=60)
    assert is_fractal_high(s_unconfirmed, 2) is False
    fh, _ = find_recent_h1_fractals(s_unconfirmed)
    assert fh is None

    # After ONE more closed bar arrives, spike shifts to index 3 (2 bars to its right: 2 and 1) -> CONFIRMED!
    ohlc_confirmed = ohlc_unconfirmed + [(102, 104, 100, 101)]
    s_confirmed = make_series_from_ohlc(ohlc_confirmed, interval_minutes=60)
    assert is_fractal_high(s_confirmed, 3) is True
    fh_after, _ = find_recent_h1_fractals(s_confirmed)
    assert fh_after == 120.0


def test_structure_5bar_wick_does_not_bos_and_grade_a_vs_grade_b() -> None:
    # Build sequence:
    # 1. Initial FH at 110, initial FL at 100
    # 2. GradeB_BOS: Close at 112 > 110 with minLowInLeg=100 -> extSL = 100, trend = +1
    # 3. New FH forms at 120
    # 4. Pullback wick sweeps below prev extSL (98 < 100) WITH Close=102 >= 100 (NO Bear CHoCH!)
    # 5. Wick pokes above 120 (High=122, Close=119 <= 120) -> must NOT BOS on wick!
    # 6. Body closes at 123 > 120 -> GradeA_SweepBOS! extSL = 98
    ohlc = [
        (102, 104, 101, 103),
        (103, 106, 102, 105),
        (105, 110, 104, 106),  # FH = 110
        (106, 107, 103, 104),
        (104, 105, 102, 103),
        (103, 104, 100, 102),  # FL = 100
        (102, 106, 101, 105),
        (105, 108, 104, 107),
        (107, 113, 106, 112),  # Bull BOS #1 (Grade B), extSL = 100
        (112, 116, 111, 115),
        (115, 120, 114, 117),  # FH = 120
        (117, 118, 112, 113),
        (113, 114, 108, 109),  # Confirms FH = 120
        (109, 110, 98, 102),   # Wick sweeps 98 < 100, Close 102 >= 100 (holds bullish!)
        (102, 122, 101, 119),  # Wick above 120 (122), Close 119 <= 120 (NOT BOS yet!)
    ]
    s_before_body_bos = make_series_from_ohlc(ohlc, interval_minutes=60)
    st_before = compute_structure_5bar(s_before_body_bos)
    assert st_before.trend == 1
    assert st_before.ext_sl == 100.0  # Not updated to 98 yet because 120 hasn't broken on body close!

    # Next candle body-closes above 120 -> triggers GradeA_SweepBOS and anchors ext_sl = 98!
    s_after_body_bos = make_series_from_ohlc(ohlc + [(119, 125, 118, 123)], interval_minutes=60)
    st_after = compute_structure_5bar(s_after_body_bos)
    assert st_after.trend == 1
    assert st_after.grade == "GradeA_SweepBOS"
    assert st_after.ext_sl == 98.0
    assert st_after.range_lo == 98.0
    assert st_after.range_hi == 125.0
    assert st_after.mid50 == (125.0 + 98.0) / 2.0


# ===========================================================================
# 6. STATE 2: H1 POI Mitigation Grace Window (index 1) & Paired OB Survival
# ===========================================================================

def test_h1_poi_grace_window_index1_and_paired_ob_survival() -> None:
    # In build_bullish_h1_context, FVG is [2000, 2005], OB is [1996, 2000], mid50 = 2010.
    # H1[2].low = 2008 (> 2005), H1[1].low = 2003 (inside FVG on index 1 grace bar!).
    h1_grace = build_bullish_h1_context()
    st = compute_structure_5bar(h1_grace)
    assert st.trend == 1
    assert st.mid50 == 2010.0

    fvgs, obs = build_h1_poi_pool(h1_grace, h1_trend=st.trend, h1_mid50=st.mid50)
    assert any(z.bot == 2000.0 and z.top == 2005.0 for z in fvgs), "Index 1 grace window must keep FVG alive!"
    assert any(z.bot == 1996.0 and z.top == 2000.0 for z in obs)

    # Now append one more H1 bar that stays at 2009: the previous H1[1] (low=2003) shifts to H1[2] (k=2)!
    # FVG [2000, 2005] is NOW mitigated (2003 <= 2005 at k=2), while paired OB [1996, 2000] SURVIVES (2003 > 2000)!
    aged_bars = list(h1_grace.chronological()) + [
        make_bar("2026-01-13 08:00", 2006, 2011, 2007, 2009, interval_minutes=60)
    ]
    h1_aged = BarSeries.from_closed_bars(aged_bars, interval_minutes=60)
    fvgs_after, obs_after = build_h1_poi_pool(h1_aged, h1_trend=1, h1_mid50=2010.0)
    assert not any(z.bot == 2000.0 and z.top == 2005.0 for z in fvgs_after), "FVG tapped at k=2 must be mitigated!"
    assert any(z.bot == 1996.0 and z.top == 2000.0 for z in obs_after), "Untouched paired H1_OB must survive!"


# ===========================================================================
# 7. STATE 2 -> STATE 3 -> STATE 4 Full End-to-End Signal & Guard Tests
# ===========================================================================

def _make_base_m15_history(
    count: int = 20,
    base_price: float = 2012.0,
    bar_range: float = 4.0,
    end_open_server: str = "2026-01-13 07:30",
) -> list[tuple[float, float, float, float]]:
    """Generate steady M15 history with controlled ATR ~= bar_range."""
    rows: list[tuple[float, float, float, float]] = []
    for k in range(count):
        # Slight downward drift to establish M15 bearish pullback structure
        p = base_price + (count - k) * 0.4
        rows.append((p + 1.0, p + bar_range / 2.0, p - bar_range / 2.0, p - 1.0))
    return rows


def test_end_to_end_buy_signal_h1_fvg_cisd_and_priority_pullback(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context("2026-01-13 07:00")
    sym_state = SymbolState()

    # Step 1 (08:00 Server = close of 07:45 M15 bar): M15 dips into H1_FVG [2000, 2005] -> arms watch!
    # Include a recent M15 fractal low broken downward so m15_trend == -1 ([PRIORITY PULLBACK])
    m15_step1_ohlc = [
        (2024, 2026, 2020, 2022),
        (2022, 2024, 2018, 2020),
        (2020, 2022, 2014, 2016),  # M15 Fractal Low = 2014
        (2016, 2020, 2015, 2019),
        (2019, 2023, 2017, 2021),
        (2021, 2025, 2019, 2022),  # M15 Peak = 2025
        (2022, 2023, 2017, 2018),
        (2018, 2020, 2015, 2016),
        (2016, 2018, 2011, 2012),  # Bear BOS on M15 (Close 2012 < 2014 -> m15_trend = -1!)
        (2012, 2015, 2010, 2013),
        (2013, 2016, 2011, 2014),
        (2014, 2017, 2012, 2013),
        (2013, 2015, 2010, 2011),
        (2011, 2013, 2008, 2009),
        (2009, 2011, 2006, 2007),
        (2007, 2008, 2001.5, 2002.5),  # 07:45 bar sweeps into H1_FVG [2000, 2005], bearish close
    ]
    m15_step1 = make_series_from_ohlc(m15_step1_ohlc, end_open_server="2026-01-13 07:45")
    res1 = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1, m15_step1, pdh=2035.0, pdl=1985.0)
    assert res1.watch_state_after == 1
    assert res1.watch_source_after == "H1_FVG"
    assert sym_state.ref_sweep_price == 2001.5
    assert res1.events == []  # swIdx == 1 on arming bar -> must wait for swIdx >= 2!

    # Step 2 (08:15 Server = close of 08:00 M15 bar): middle displacement bar
    m15_step2_ohlc = m15_step1_ohlc + [(2002.5, 2008.0, 2002.0, 2007.5)]
    m15_step2 = make_series_from_ohlc(m15_step2_ohlc, end_open_server="2026-01-13 08:00")
    res2 = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1, m15_step2, pdh=2035.0, pdl=1985.0)
    assert res2.watch_state_after == 1  # Still watching (Close 2007.5 < cisdLvl 2014.0)

    # Step 3 (08:30 Server = close of 08:15 M15 bar):
    # Bullish candle closes at 2015.0 > cisdLvl (2014.0) AND leaves M15 Bullish FVG:
    # bar 3 (07:45) high = 2008.0, bar 1 (08:15) low = 2010.0 -> FVG [2008.0, 2010.0] (gap 2.0 >= 0.25*ATR)!
    m15_step3_ohlc = m15_step2_ohlc + [(2007.5, 2015.5, 2010.0, 2015.0)]
    m15_step3 = make_series_from_ohlc(m15_step3_ohlc, end_open_server="2026-01-13 08:15")
    res3 = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1, m15_step3, pdh=2035.0, pdl=1985.0)

    assert len(res3.events) == 1
    ev = res3.events[0]
    assert ev.event_type == EVENT_NEW_PENDING
    assert ev.tag == STRATEGY_TAG
    assert sym_state.watch_state == 0  # Reset once order placed
    assert sym_state.pending_order is not None

    order = ev.order
    assert order is not None
    # FVG_50 = (2010.0 + 2008.0) / 2 = 2009.0; buf = 1.2 * 0.25 = 0.30
    # BUY entry = 2009.0 + 0.30 = 2009.30; sl = 2001.50 - 0.30 = 2001.20; risk_dist = 8.10
    # TP = 2009.30 + 4.0 * 8.10 = 2041.70
    assert order["direction"] == "BUY"
    assert order["order_type"] == "BUY LIMIT"
    assert order["entry"] == 2009.30
    assert order["sl"] == 2001.20
    assert order["risk_dist"] == 8.10
    assert order["tp"] == 2041.70
    assert order["actual_rr"] == 4.0
    assert order["lot_size"] == 0.01
    assert order["planned_risk_usc"] == 8.10
    assert order["planned_reward_usc"] == 32.40
    assert order["priority_pullback"] is True
    assert "[PRIORITY PULLBACK]" in order["badges"]
    assert order["mt5_comment"] == MT5_COMMENT
    assert order["news_guard"] == NEWS_GUARD_TEXT


def test_ifvg_only_trigger_emits_ifvg_edge_badge_on_sell_pd_sweep(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    # Bearish H1 context, move H1 FVGs out of reach (or use PDH sweep at 2013.5 below H1 FVG [2015, 2020])
    h1 = build_bearish_h1_context("2026-01-13 07:00")
    sym_state = SymbolState()
    pdh = 2013.0  # Below H1_FVG [2015, 2020] so PD_Sweep triggers cleanly!

    # Build M15 bars where a tall consecutive bullish leg started at 1995.0 (so cisdLvl = 1995.0!),
    # creating a Bullish opposing M15 FVG [2010.0, 2011.5], then sweeping PDH=2013.0 (high=2014.0, close=2012.5).
    base = _make_base_m15_history(count=14, base_price=2000.0, bar_range=4.0)
    # Consecutive bullish leg starting at open=1995.0:
    bull_leg = [
        (1995.0, 2010.0, 1994.5, 2009.5),  # idx 5 (oldest bull bar -> cisdLvl = 1995.0, High = 2010.0)
        (2009.5, 2012.5, 2009.0, 2012.0),  # idx 4 (middle bull impulse)
        (2012.0, 2014.0, 2011.5, 2012.8),  # idx 3 (07:45): completes opposing Bull FVG [2010.0, 2011.5] AND sweeps PDH=2013.0!
    ]
    m15_arm = make_series_from_ohlc(base + bull_leg, end_open_server="2026-01-13 07:45")
    res_arm = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1, m15_arm, pdh=pdh, pdl=1980.0)
    assert res_arm.watch_state_after == -1
    assert res_arm.watch_source_after == "PD_Sweep"
    assert sym_state.ref_sweep_price == 2014.0

    # Now add 2 bearish bars that close at 2004.0:
    # - Close 2004.0 is NOT < cisdLvl (1995.0) -> CISD is FALSE!
    # - Close 2004.0 IS < opposing Bull FVG bottom (2010.0) -> IFVG is TRUE! ([IFVG EDGE]!)
    # - Directional Bearish M15 FVG between bar 3 (low=2011.5) and bar 1 (high=2009.5) -> [2009.5, 2011.5], gap=2.0!
    reversal = [
        (2012.8, 2013.0, 2008.0, 2008.5),  # idx 2 (08:00)
        (2008.5, 2009.5, 2003.5, 2004.0),  # idx 1 (08:15)
    ]
    m15_trig = make_series_from_ohlc(base + bull_leg + reversal, end_open_server="2026-01-13 08:15")
    res_trig = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1, m15_trig, pdh=pdh, pdl=1980.0)

    assert len(res_trig.events) == 1
    ev = res_trig.events[0]
    assert ev.event_type == EVENT_NEW_PENDING
    assert ev.direction == "SELL"
    assert ev.order["watch_source"] == "PD_Sweep"
    assert ev.order["trigger_type"] == "IFVG"
    assert ev.order["ifvg_edge"] is True
    assert "[IFVG EDGE]" in ev.order["badges"]


def test_state4_manual_gap_guard_and_sl_bounds_rejections(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context("2026-01-13 07:00")

    # Case A: Manual Gap Guard rejection -> Close[1] barely above FVG midpoint so (ask - entry) < 0.15 * ATR
    st_gap = SymbolState()
    st_gap.arm_watch(1, "H1_FVG", 2002.0, "2026-01-13T08:00:00+02:00", 2000.0)
    base = _make_base_m15_history(count=15, base_price=2008.0, bar_range=6.0)
    # swIdx=3 touches 2002.0 (bullish hammer so cisdLvl = High[3] = 2004.0), FVG [2004.0, 2006.0] -> rawEntry=2005.0, entry=2005.30
    # Close[1] = 2005.20 (> 2004.0 CISD!), ask = 2005.45 -> ask - entry = 0.15 < 0.15 * ATR (~0.90)!
    tail_gap = [
        (2003.0, 2004.0, 2002.0, 2003.8),  # idx 3 (swIdx)
        (2003.8, 2007.0, 2003.5, 2006.5),  # idx 2
        (2006.5, 2007.0, 2006.0, 2005.2),  # idx 1: FVG [2004, 2006] valid, CISD > 2004 valid, gap too small!
    ]
    m15_gap = make_series_from_ohlc(base + tail_gap, end_open_server="2026-01-13 08:15")
    res_gap = evaluate_symbol(sym_cfg, global_cfg, st_gap, h1, m15_gap, pdh=2035.0, pdl=1985.0)
    assert res_gap.events == []
    assert res_gap.guard_rejected_reason == "MANUAL_GAP_GUARD_FAILED"

    # Case B: SL Bounds rejection (> 3.50 * ATR) -> ref_sweep_price way too deep (e.g. 1970 -> risk_dist ~35 > 3.5*ATR)
    st_sl = SymbolState()
    st_sl.arm_watch(1, "PD_Sweep", 1970.0, "2026-01-13T08:00:00+02:00", None)
    tail_wide_sl = [
        (2003.0, 2004.0, 1970.0, 2003.5),  # idx 3 (swIdx touches 1970)
        (2003.5, 2008.0, 2003.0, 2007.5),  # idx 2
        (2007.5, 2014.0, 2006.5, 2013.0),  # idx 1: plenty of gap above entry, SL=1969.70 -> risk_dist > 35!
    ]
    m15_sl = make_series_from_ohlc(base + tail_wide_sl, end_open_server="2026-01-13 08:15")
    res_sl = evaluate_symbol(sym_cfg, global_cfg, st_sl, h1, m15_sl, pdh=2035.0, pdl=1985.0)
    assert res_sl.events == []
    assert res_sl.guard_rejected_reason == "SL_BOUNDS_REJECTED"


# ===========================================================================
# 8. Order Lifecycle: Fill -> Active SL/TP & Auto-Cancel C1, C2, C3, C4
# ===========================================================================

def _seed_pending_buy(sym_state: SymbolState, created_at: str = "2026-01-13T09:00:00+02:00") -> None:
    sym_state.pending_order = {
        "status": "PENDING",
        "symbol": "XAUUSD",
        "broker_symbol": "XAUUSD.c",
        "direction": "BUY",
        "order_type": "BUY LIMIT",
        "entry": 2000.00,
        "sl": 1995.00,
        "tp": 2020.00,
        "risk_dist": 5.00,
        "target_rr": 4.0,
        "actual_rr": 4.0,
        "created_at_server": created_at,
    }


def test_lifecycle_c1_missed_boat(default_configs: tuple[dict[str, Any], dict[str, Any]]) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context()
    st = SymbolState()
    _seed_pending_buy(st)  # entry=2000, risk_dist=5 -> +2.5R = 2012.50

    # Bar stays above entry (low=2003 > 2000, unfilled) and rallies to high=2012.60 >= 2012.50!
    m15 = make_series_from_ohlc([(2004, 2012.60, 2003.0, 2012.0)], end_open_server="2026-01-13 09:15")
    res = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15, pdh=2035.0, pdl=1985.0)
    assert len(res.events) == 1
    assert res.events[0].event_type == EVENT_CANCEL_PENDING
    assert res.events[0].reason == CANCEL_C1_MISSED_BOAT
    assert st.pending_order is None


def test_lifecycle_c2_invalid_sl(default_configs: tuple[dict[str, Any], dict[str, Any]]) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context()
    st = SymbolState()
    _seed_pending_buy(st)  # entry=2000, sl=1995

    # Unfilled gap below entry (high=1999.0 < 2000.0) closing below SL (close=1994.50 < 1995.0)
    m15 = make_series_from_ohlc([(1998.5, 1999.0, 1994.0, 1994.5)], end_open_server="2026-01-13 09:15")
    res = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15, pdh=2035.0, pdl=1985.0)
    assert len(res.events) == 1
    assert res.events[0].event_type == EVENT_CANCEL_PENDING
    assert res.events[0].reason == CANCEL_C2_INVALID_SL
    assert st.pending_order is None


def test_lifecycle_c3_expired_4_hours(default_configs: tuple[dict[str, Any], dict[str, Any]]) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context()
    st = SymbolState()
    _seed_pending_buy(st, created_at="2026-01-13T09:00:00+02:00")

    # At 12:45 close_time (open 12:30 -> 3h45m elapsed < 4h): still active pending!
    m15_3h45 = make_series_from_ohlc([(2005, 2008, 2002, 2006)], end_open_server="2026-01-13 12:30")
    res_before = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_3h45, pdh=2035.0, pdl=1985.0)
    assert res_before.events == []
    assert st.pending_order is not None

    # At 13:00 close_time (open 12:45 -> exactly 4h00m elapsed!): C3_EXPIRED triggers!
    m15_4h = make_series_from_ohlc([(2005, 2008, 2002, 2006)], end_open_server="2026-01-13 12:45")
    res_after = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_4h, pdh=2035.0, pdl=1985.0)
    assert len(res_after.events) == 1
    assert res_after.events[0].event_type == EVENT_CANCEL_PENDING
    assert res_after.events[0].reason == CANCEL_C3_EXPIRED
    assert st.pending_order is None


def test_lifecycle_c4_rollover_2300(default_configs: tuple[dict[str, Any], dict[str, Any]]) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context()
    st = SymbolState()
    # Created < 4 hours before 23:00 so C4 specifically fires rather than C3
    _seed_pending_buy(st, created_at="2026-01-13T20:30:00+02:00")

    # 22:45 M15 bar closes at 23:00 Server Time -> C4_ROLLOVER!
    m15_2300 = make_series_from_ohlc([(2005, 2008, 2002, 2006)], end_open_server="2026-01-13 22:45")
    res = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_2300, pdh=2035.0, pdl=1985.0)
    assert len(res.events) == 1
    assert res.events[0].event_type == EVENT_CANCEL_PENDING
    assert res.events[0].reason == CANCEL_C4_ROLLOVER
    assert st.pending_order is None


def test_lifecycle_fill_then_tp_and_sl_daily_counters(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context()
    st = SymbolState()
    _seed_pending_buy(st, created_at="2026-01-13T09:00:00+02:00")

    # 1. Bar touches entry=2000.00 (low=1999.00 > sl=1995.00, high=2004.00) -> PENDING -> ACTIVE!
    m15_fill = make_series_from_ohlc([(2003, 2004, 1999.0, 2002.0)], end_open_server="2026-01-13 09:15")
    res_fill = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_fill, pdh=2035.0, pdl=1985.0)
    assert len(res_fill.events) == 1
    assert res_fill.events[0].event_type == EVENT_ORDER_FILLED
    assert st.pending_order is None
    assert st.active_trade is not None
    assert st.daily_trades == 1
    assert st.daily_losses == 0

    # 2. Even past 23:00 rollover, ACTIVE trade is NOT cancelled — it tracks TP/SL!
    m15_hold = make_series_from_ohlc([(2005, 2018, 2001, 2015)], end_open_server="2026-01-13 22:45")
    res_hold = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_hold, pdh=2035.0, pdl=1985.0)
    assert res_hold.events == []
    assert st.active_trade is not None

    # 3. Next bar hits TP = 2020.00 -> TRADE_CLOSED_TP (+4.0R)!
    m15_tp = make_series_from_ohlc([(2015, 2021.5, 2014, 2020.5)], end_open_server="2026-01-13 23:00")
    res_tp = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_tp, pdh=2035.0, pdl=1985.0)
    assert len(res_tp.events) == 1
    assert res_tp.events[0].event_type == EVENT_TRADE_CLOSED_TP
    assert res_tp.events[0].result_r == 4.0
    assert st.active_trade is None
    assert st.daily_losses == 0

    # 4. Verify SL hit increments daily_losses (including same-bar fill + SL plunge!)
    _seed_pending_buy(st, created_at="2026-01-14T08:30:00+02:00")
    m15_plunge = make_series_from_ohlc([(2002, 2003, 1993.0, 1994.0)], end_open_server="2026-01-14 08:45")
    res_plunge = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_plunge, pdh=2035.0, pdl=1985.0)
    assert [e.event_type for e in res_plunge.events] == [EVENT_ORDER_FILLED, EVENT_TRADE_CLOSED_SL]
    assert res_plunge.events[1].result_r == -1.0
    assert st.daily_trades == 1  # Reset on new Server day Jan 14 + 1 new fill
    assert st.daily_losses == 1


# ===========================================================================
# 9. State 0 Gates, Idempotency & Multi-Symbol Isolation Tests
# ===========================================================================

def test_duplicate_m15_bar_idempotency_and_outside_killzone_watch_reset(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context()
    st = SymbolState()
    st.arm_watch(1, "H1_FVG", 2002.0, "2026-01-13T10:30:00+02:00", 2000.0)

    # 10:45 M15 bar closes at 11:00 Server Time -> OUTSIDE Killzone -> watch_state MUST reset to 0!
    m15_1100 = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2006.0),
        end_open_server="2026-01-13 10:45",
    )
    res1 = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_1100, pdh=2035.0, pdl=1985.0)
    assert res1.gate_blocked_reason == "OUTSIDE_LONDON_KILLZONE"
    assert st.watch_state == 0

    # Re-running cron on the exact same 10:45 closed M15 candle is skipped as duplicate
    res_dup = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_1100, pdh=2035.0, pdl=1985.0)
    assert res_dup.skipped_duplicate_bar is True
    assert res_dup.events == []


def test_multi_symbol_isolation_and_should_fetch_helper(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, xau_cfg = default_configs
    gbp_cfg = {
        "symbol": "GBPJPY",
        "broker_symbol": "GBPJPY.c",
        "data_symbol": "GBP/JPY",
        "enabled": True,
        "digits": 3,
        "default_spread": 0.025,
        "usc_per_dollar_per_001_lot": 0.65,
        "start_hour_server": 8,
        "end_hour_server": 11,
        "skip_friday": True,
        "target_rr": 4.0,
    }
    multi_cfg = dict(global_cfg)
    multi_cfg["symbols"] = [xau_cfg, gbp_cfg]

    bot_state = BotState()
    # Block XAUUSD with max daily losses = 2 on 2026-01-13
    xau_st = bot_state.get_symbol("XAUUSD")
    xau_st.trading_date_server = "2026-01-13"
    xau_st.daily_losses = 2

    h1 = build_bullish_h1_context("2026-01-13 07:00")
    m15_arm = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(2006, 2007, 2002.0, 2003.0)],
        end_open_server="2026-01-13 07:45",
    )
    eval_dt = to_server_time("2026-01-13 06:00:00")  # 08:00 Server Time

    bundles = {
        "XAUUSD": MarketDataBundle("XAUUSD", "XAU/USD", h1, m15_arm, 2035.0, 1985.0, False, eval_dt),
        "GBPJPY": MarketDataBundle("GBPJPY", "GBP/JPY", h1, m15_arm, 2035.0, 1985.0, True, eval_dt),
    }

    results = evaluate_all_symbols(multi_cfg, bot_state, bundles, eval_server_time=eval_dt)
    assert len(results) == 2
    assert results[0].symbol == "XAUUSD"
    assert results[0].gate_blocked_reason == "MAX_DAILY_LOSSES_REACHED"
    assert results[1].symbol == "GBPJPY"
    assert results[1].gate_blocked_reason is None
    assert bot_state.get_symbol("GBPJPY").watch_state == 1  # GBPJPY armed independently!

    # Quota helper: outside Killzone at 15:00 Server Time, flat symbol needs NO API fetch,
    # whereas symbol with PENDING order DOES need API fetch!
    outside_dt = to_server_time("2026-01-13 13:00:00")  # 15:00 Server
    assert should_fetch_market_data(SymbolState(), xau_cfg, outside_dt) is False
    st_with_pending = SymbolState()
    _seed_pending_buy(st_with_pending)
    assert should_fetch_market_data(st_with_pending, xau_cfg, outside_dt) is True


def test_dynamic_position_sizing_vs_fixed_lot_override(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    # Locked fixed_lot_override = 0.01 -> lot = 0.01, risk = 10.00 USC on $10 SL
    s_fixed = compute_position_sizing(10.0, global_cfg, sym_cfg, actual_rr=4.0)
    assert s_fixed["lot_size"] == 0.01
    assert s_fixed["planned_risk_usc"] == 10.00
    assert s_fixed["planned_reward_usc"] == 40.00

    # Dynamic mode (fixed_lot_override = None): 1% of 1500 USC = 15 USC; $5 SL -> 0.03 lot!
    dyn_cfg = dict(global_cfg, fixed_lot_override=None)
    s_dyn = compute_position_sizing(5.0, dyn_cfg, sym_cfg, actual_rr=4.0)
    assert s_dyn["lot_size"] == 0.03
    assert s_dyn["planned_risk_usc"] == 15.00
    assert s_dyn["planned_reward_usc"] == 60.00
    assert normalize_price(2005.125, 2) == 2005.13


# ===========================================================================
# 10. Additional Adversarial Edge Cases (H1_OB, H1_Sweep, Lifecycle & Guards)
# ===========================================================================

def test_h1_ob_arms_when_fvg_mitigated_and_watch_invalid_breaks_on_close(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    # Age the H1 context by 1 bar so FVG [2000, 2005] is mitigated at k=2, leaving H1_OB [1996, 2000] alive!
    base_h1 = build_bullish_h1_context("2026-01-13 07:00")
    h1_ob_only = BarSeries.from_closed_bars(
        list(base_h1.chronological())
        + [make_bar("2026-01-13 08:00", 2006, 2011, 2007, 2009, interval_minutes=60)],
        interval_minutes=60,
    )

    st = SymbolState()
    # 1. M15 dips to 2002 (inside mitigated FVG, above OB [1996, 2000]) -> must NOT arm!
    m15_fvg_tap = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(2006, 2007, 2002.0, 2004.0)],
        end_open_server="2026-01-13 08:45",
    )
    res_no = evaluate_symbol(sym_cfg, global_cfg, st, h1_ob_only, m15_fvg_tap, pdh=2035.0, pdl=1980.0)
    assert res_no.watch_state_after == 0

    # 2. M15 dips into surviving H1_OB [1996, 2000] (low=1998.0, close=1999.0 >= 1996.0) -> arms H1_OB!
    m15_ob_tap = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(2004, 2005, 1998.0, 1999.0)],
        end_open_server="2026-01-13 09:00",
    )
    res_ob = evaluate_symbol(sym_cfg, global_cfg, st, h1_ob_only, m15_ob_tap, pdh=2035.0, pdl=1980.0)
    assert res_ob.watch_state_after == 1
    assert res_ob.watch_source_after == "H1_OB"
    assert st.watch_invalid == 1996.0
    assert st.ref_sweep_price == 1998.0

    # 3. Deeper wick inside H1_OB (low=1996.5, close=1997.5 >= 1996.0) -> updates ref_sweep_price!
    m15_deeper = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(1999, 2000, 1996.5, 1997.5)],
        end_open_server="2026-01-13 09:15",
    )
    evaluate_symbol(sym_cfg, global_cfg, st, h1_ob_only, m15_deeper, pdh=2035.0, pdl=1980.0)
    assert st.watch_state == 1
    assert st.ref_sweep_price == 1996.5

    # 4. M15 closes below watch_invalid=1996.0 (close=1995.2 < 1996.0) -> invalidates watch back to 0!
    m15_break = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(1997.5, 1998.0, 1994.8, 1995.2)],
        end_open_server="2026-01-13 09:30",
    )
    res_break = evaluate_symbol(sym_cfg, global_cfg, st, h1_ob_only, m15_break, pdh=2035.0, pdl=1980.0)
    assert res_break.watch_state_after == 0
    assert st.watch_source is None


def test_h1_sweep_source_and_watch_age_3h_expiry(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    # Build bullish H1 where the ONLY Bullish FVG + OB are in Premium (above mid50=2010 -> ignored!)
    # and recentH1FL is at 2004.0
    ohlc_h1 = [
        (1995, 1998, 1990, 1997),
        (1997, 2002, 1996, 2001),
        (2001, 2008, 1999, 2005),  # FH = 2008
        (2005, 2006, 2000, 2001),
        (2001, 2007, 1992, 2006),  # minLowInLeg = 1992 (high=2007 overlaps next bar low=2005 -> no Discount FVG)
        (2006, 2013, 2005, 2012),  # Bull BOS > 2008! (ob_top=2013 > mid50=2010 -> Premium OB!)
        (2012, 2022, 2006.5, 2021),  # Overlaps 2007 so no Discount FVG; middle bar of Premium FVG [2013, 2016]
        (2021, 2028, 2016, 2026),  # Premium Bull FVG [2013, 2016] > mid50=2010! Range [1992, 2028], mid50=2010
        (2026, 2027, 2015, 2016),
        (2016, 2018, 2004, 2007),  # p=4 -> recentH1FL = 2004.0!
        (2007, 2012, 2006, 2011),
        (2011, 2015, 2008, 2013),
        (2013, 2016, 2010, 2014),
    ]
    h1 = make_series_from_ohlc(ohlc_h1, end_open_server="2026-01-13 07:00", interval_minutes=60)
    _, recent_fl = find_recent_h1_fractals(h1)
    assert recent_fl == 2004.0

    # Confirm no Discount H1 FVG/OB exists
    st_h1 = compute_structure_5bar(h1)
    fvgs, obs = build_h1_poi_pool(h1, st_h1.trend, st_h1.mid50)
    assert fvgs == [] and obs == []

    # M15 sweeps recentH1FL=2004.0 (low=2003.2 < 2004.0 and close=2004.5 >= 2004.0) with PDL far away at 1980
    sym_state = SymbolState()
    m15_sweep = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2010.0) + [(2006, 2007, 2003.2, 2004.5)],
        end_open_server="2026-01-13 07:45",
    )
    res = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1, m15_sweep, pdh=2040.0, pdl=1980.0)
    assert res.watch_state_after == 1
    assert res.watch_source_after == "H1_Sweep"

    # Simulate stale watch > 3 hours old inside extended custom session (start=6, end=12)
    ext_sym_cfg = dict(sym_cfg, start_hour_server=6, end_hour_server=12)
    sym_state.ref_sweep_time = "2026-01-13T06:00:00+02:00"
    m15_later = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2010.0) + [(2008, 2009, 2007, 2008.5)],
        end_open_server="2026-01-13 09:00",  # closes at 09:15 -> 3h15m > 3h!
    )
    res_exp = evaluate_symbol(ext_sym_cfg, global_cfg, sym_state, h1, m15_later, pdh=2040.0, pdl=1980.0)
    assert res_exp.watch_state_after == 0


def test_displacement_fvg_too_small_and_tight_sl_rejected(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context("2026-01-13 07:00")

    # 1. Displacement FVG gap < 0.25 * ATR (~1.0 required for ATR ~4.0; provide tiny gap 0.20)
    st_tiny_fvg = SymbolState()
    st_tiny_fvg.arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T08:00:00+02:00", 2000.0)
    base = _make_base_m15_history(count=15, base_price=2008.0, bar_range=4.0)
    tail_tiny_fvg = [
        (2002.0, 2005.0, 2001.5, 2004.5),  # idx 3: High = 2005.0
        (2004.5, 2006.0, 2004.0, 2005.5),  # idx 2
        (2005.5, 2010.0, 2005.2, 2009.5),  # idx 1: FVG [2005.0, 2005.2] -> gap 0.20 < 0.25*ATR!
    ]
    m15_tiny = make_series_from_ohlc(base + tail_tiny_fvg, end_open_server="2026-01-13 08:15")
    res_tiny = evaluate_symbol(sym_cfg, global_cfg, st_tiny_fvg, h1, m15_tiny, pdh=2035.0, pdl=1985.0)
    assert res_tiny.events == []
    assert res_tiny.guard_rejected_reason is None  # Blocked inside State 3 (no valid displacement FVG)

    # 2. Tight SL < max(0.50 * ATR, 5.0 * spread): ATR ~10.0 -> 0.50 * ATR = 5.0; risk_dist ~2.5 -> rejected!
    st_tight = SymbolState()
    st_tight.arm_watch(1, "H1_FVG", 2003.5, "2026-01-13T08:00:00+02:00", 2000.0)
    big_atr_base = _make_base_m15_history(count=15, base_price=2010.0, bar_range=12.0)
    tail_tight = [
        (2003.6, 2004.0, 2003.5, 2003.9),  # idx 3: High = 2004.0, ref_sweep = 2003.5
        (2003.9, 2007.5, 2003.8, 2007.2),  # idx 2
        (2007.2, 2012.0, 2007.0, 2011.5),  # idx 1: FVG [2004.0, 2007.0] (gap 3.0 >= 0.25*ATR), entry=2005.80, sl=2003.20 -> risk_dist=2.60 < 0.5*ATR!
    ]
    m15_tight = make_series_from_ohlc(big_atr_base + tail_tight, end_open_server="2026-01-13 08:15")
    res_tight = evaluate_symbol(sym_cfg, global_cfg, st_tight, h1, m15_tight, pdh=2035.0, pdl=1985.0)
    assert res_tight.events == []
    assert res_tight.guard_rejected_reason == "SL_BOUNDS_REJECTED"


def test_friday_manages_thursday_active_trade_while_blocking_new_setups(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context("2026-01-16 07:00")  # Friday Jan 16, 2026
    st = SymbolState()
    st.active_trade = {
        "status": "ACTIVE",
        "symbol": "XAUUSD",
        "broker_symbol": "XAUUSD.c",
        "direction": "BUY",
        "entry": 2000.0,
        "sl": 1995.0,
        "tp": 2020.0,
        "actual_rr": 4.0,
    }

    # Friday 08:30 Server Time: Thursday's active trade hits TP=2020.0 AND Friday blocks new setup scan!
    m15_fri = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2010.0) + [(2016, 2021.0, 2002.0, 2020.5)],
        end_open_server="2026-01-16 08:15",
    )
    res = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15_fri, pdh=2035.0, pdl=1985.0)
    assert len(res.events) == 1
    assert res.events[0].event_type == EVENT_TRADE_CLOSED_TP
    assert st.active_trade is None
    assert res.gate_blocked_reason == "NON_TRADING_DAY"
    assert st.watch_state == 0


def test_exclusivity_blocks_new_scan_and_invalid_bar_nan_rejected(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    h1 = build_bullish_h1_context("2026-01-13 07:00")
    st = SymbolState()
    _seed_pending_buy(st, created_at="2026-01-13T08:15:00+02:00")

    # Inside Killzone (08:30 Server), pending order stays unfilled (low=2002 > 2000) -> Exclusivity blocks scan!
    m15 = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(2004, 2006, 2002.0, 2003.0)],
        end_open_server="2026-01-13 08:15",
    )
    res = evaluate_symbol(sym_cfg, global_cfg, st, h1, m15, pdh=2035.0, pdl=1985.0)
    assert res.gate_blocked_reason == "EXCLUSIVITY_ACTIVE_OR_PENDING"
    assert st.watch_state == 0

    # Empty M15 series handled gracefully without raising
    empty_res = evaluate_symbol(sym_cfg, global_cfg, SymbolState(), h1, BarSeries([]), pdh=None, pdl=None)
    assert empty_res.gate_blocked_reason == "EMPTY_M15_DATA"

    # Non-finite NaN or inverted High < Low rejected by Bar validation
    with pytest.raises(ValueError):
        make_bar("2026-01-13 08:00", 2000.0, float("nan"), 1998.0, 1999.0)
    with pytest.raises(ValueError):
        make_bar("2026-01-13 08:00", 2000.0, 1995.0, 1998.0, 1997.0)


# ===========================================================================
# 11. Reviewer Regression & Adversarial Edge-Case Suite
# ===========================================================================

def test_live_now_utc_omitted_does_not_drop_closed_bars_or_cache_stale_h1(tmp_path: Path) -> None:
    cache_file = tmp_path / "h1_live_cache.json"
    mock_session = MagicMock()
    # Start at 08:00:03 Server Time (06:00:03 UTC in winter) with now_utc=None!
    live_clock_utc = [datetime(2026, 1, 13, 6, 0, 3, tzinfo=timezone.utc)]
    h1_mode = ["stale_0600"]

    def fake_get(url: str, params: dict[str, Any], timeout: int) -> MagicMock:
        interval = params["interval"]
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if interval == "1h":
            if h1_mode[0] == "stale_0600":
                # Twelve Data delayed: missing 07:00 Server (05:00 UTC), latest is 06:00 Server (04:00 UTC)
                resp.json.return_value = {
                    "values": [
                        {"datetime": "2026-01-13 04:00:00", "open": "2000", "high": "2008", "low": "1998", "close": "2005"},
                        {"datetime": "2026-01-12 15:00:00", "open": "1990", "high": "2018", "low": "1986", "close": "2000"},
                    ]
                }
            elif h1_mode[0] == "closed_0700_no_forming_0800":
                # 07:00 Server (05:00 UTC) closed, but 08:00 forming bar not opened yet at 08:00:03!
                resp.json.return_value = {
                    "values": [
                        {"datetime": "2026-01-13 05:00:00", "open": "2005", "high": "2012", "low": "2003", "close": "2010"},
                        {"datetime": "2026-01-13 04:00:00", "open": "2000", "high": "2008", "low": "1998", "close": "2005"},
                        {"datetime": "2026-01-12 15:00:00", "open": "1990", "high": "2018", "low": "1986", "close": "2000"},
                    ]
                }
            else:
                # Normal: 08:00 forming (06:00 UTC) + 07:00 closed (05:00 UTC)
                resp.json.return_value = {
                    "values": [
                        {"datetime": "2026-01-13 06:00:00", "open": "2010", "high": "2014", "low": "2009", "close": "2013"},
                        {"datetime": "2026-01-13 05:00:00", "open": "2005", "high": "2012", "low": "2003", "close": "2010"},
                        {"datetime": "2026-01-13 04:00:00", "open": "2000", "high": "2008", "low": "1998", "close": "2005"},
                        {"datetime": "2026-01-12 15:00:00", "open": "1990", "high": "2018", "low": "1986", "close": "2000"},
                    ]
                }
        else:
            # M15 at 08:00:03 with NO 08:00 forming bar yet: top bar is 07:45 Server (05:45 UTC, closed!)
            resp.json.return_value = {
                "values": [
                    {"datetime": "2026-01-13 05:45:00", "open": "2008", "high": "2012", "low": "2007", "close": "2010"},
                    {"datetime": "2026-01-13 05:30:00", "open": "2006", "high": "2009", "low": "2005", "close": "2008"},
                ]
            }
        return resp

    mock_session.get.side_effect = fake_get
    provider = TwelveDataProvider(
        api_key="live_key",
        session=mock_session,
        cache_path=cache_file,
        now_fn=lambda: live_clock_utc[0],
    )
    sym_cfg = {"symbol": "XAUUSD", "data_symbol": "XAU/USD"}

    # 1. Stale 06:00 H1 at 08:00:03 with now_utc=None MUST NOT lock stale 06:00 into disk cache!
    b_stale = provider.fetch_market_data(sym_cfg)  # now_utc=None!
    assert b_stale.h1[1].time_server.hour == 6
    assert b_stale.m15[1].time_server.hour == 7 and b_stale.m15[1].time_server.minute == 45
    assert not cache_file.exists(), "Stale 06:00 H1 data must NEVER be cached for the 08:00 hour!"

    # 2. Still 08:00:03, Twelve Data returns 07:00 closed H1 without 08:00 forming bar:
    # Must KEEP 07:00 as H1[1] (not drop it!), and wait for 08:00 bar or >=2m before locking cache
    h1_mode[0] = "closed_0700_no_forming_0800"
    b_no_forming = provider.fetch_market_data(sym_cfg)  # now_utc=None!
    assert b_no_forming.h1[1].time_server.hour == 7
    assert b_no_forming.h1[1].close == 2010.0
    assert not cache_file.exists()

    # 3. At 08:15:05 Server Time (06:15:05 UTC), 08:00 forming bar is present -> caches finalized 07:00 H1,
    # and subsequent 08:30:05 call hits disk cache with 0 H1 requests!
    live_clock_utc[0] = datetime(2026, 1, 13, 6, 15, 5, tzinfo=timezone.utc)
    h1_mode[0] = "normal_with_forming_0800"
    b_settled = provider.fetch_market_data(sym_cfg)
    assert b_settled.h1_from_cache is False
    assert b_settled.h1[1].time_server.hour == 7
    assert cache_file.exists()

    calls_before_0830 = mock_session.get.call_count
    live_clock_utc[0] = datetime(2026, 1, 13, 6, 30, 5, tzinfo=timezone.utc)
    provider_next_cron = TwelveDataProvider(
        api_key="live_key",
        session=mock_session,
        cache_path=cache_file,
        now_fn=lambda: live_clock_utc[0],
    )
    b_cached = provider_next_cron.fetch_market_data(sym_cfg)
    assert b_cached.h1_from_cache is True
    assert b_cached.h1[1].time_server.hour == 7
    assert mock_session.get.call_count == calls_before_0830 + 1  # Only M15 fetched!


def test_evaluate_all_symbols_resets_watch_and_quota_when_bundle_skipped_outside_killzone(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    bot_state = BotState()
    st = bot_state.get_symbol("XAUUSD")
    st.trading_date_server = "2026-01-13"
    st.daily_trades = 2
    st.daily_losses = 1
    st.arm_watch(1, "H1_FVG", 2001.5, "2026-01-13T10:45:00+02:00", 2000.0)

    # At 11:00:05 Server Time (09:00:05 UTC), should_fetch_market_data is False (saves API quota!)
    dt_1100 = to_server_time("2026-01-13 09:00:05")
    assert should_fetch_market_data(st, sym_cfg, dt_1100) is False

    # Passing empty market_bundles={} to evaluate_all_symbols MUST still reset watch_state = 0!
    evaluate_all_symbols(global_cfg, bot_state, market_bundles={}, eval_server_time=dt_1100)
    assert st.watch_state == 0
    assert st.watch_source is None
    assert st.daily_trades == 2  # Same trading day Jan 13

    # At 00:05 Server Time next day (22:05 UTC Jan 13 -> 00:05 Jan 14 Server), quota resets to 0/0!
    dt_0005_next = to_server_time("2026-01-13 22:05:00")
    evaluate_all_symbols(global_cfg, bot_state, market_bundles={}, eval_server_time=dt_0005_next)
    assert st.trading_date_server == "2026-01-14"
    assert st.daily_trades == 0
    assert st.daily_losses == 0


def test_cron_jitter_does_not_break_c3_4h_expiry_or_3h_watch_age_and_holiday_stall_cancels(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    ext_cfg = dict(sym_cfg, start_hour_server=6, end_hour_server=13)
    h1 = build_bullish_h1_context("2026-01-13 07:00")
    st = SymbolState()

    # 1. Watch armed on 07:45 bar (closes 08:00:00) when cron ran at 08:00:02 Server Time
    m15_0800 = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(2006, 2007, 2002.0, 2003.0)],
        end_open_server="2026-01-13 07:45",
    )
    evaluate_symbol(
        ext_cfg,
        global_cfg,
        st,
        h1,
        m15_0800,
        pdh=2035.0,
        pdl=1985.0,
        eval_server_time=to_server_time("2026-01-13 06:00:02"),  # 08:00:02 Server
    )
    assert st.watch_state == 1

    # Exactly 12 bars (3.00 hours) later on 10:45 bar (closes 11:00:00), cron runs slightly slower at 11:00:45:
    # Watch age is 3h00m (NOT > 3h), so watch MUST survive cron jitter!
    m15_1100 = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2008.0) + [(2005, 2007, 2004.0, 2006.0)],
        end_open_server="2026-01-13 10:45",
    )
    res_3h = evaluate_symbol(
        ext_cfg,
        global_cfg,
        st,
        h1,
        m15_1100,
        pdh=2035.0,
        pdl=1985.0,
        eval_server_time=to_server_time("2026-01-13 09:00:45"),  # 11:00:45 Server
    )
    assert res_3h.watch_state_after == 1

    # 2. Pending order created on 07:45 bar (08:00:00 close) when runner started slow at 08:00:50 Server,
    # then evaluated 16 bars later on 11:45 bar (12:00:00 close) when runner started fast at 12:00:03 Server:
    # Must expire cleanly at 12:00 via C3_EXPIRED!
    st_c3 = SymbolState()
    _seed_pending_buy(st_c3, created_at="2026-01-13T08:00:00+02:00")
    m15_1200 = make_series_from_ohlc([(2005, 2008, 2002, 2006)], end_open_server="2026-01-13 11:45")
    res_c3 = evaluate_symbol(
        sym_cfg,
        global_cfg,
        st_c3,
        h1,
        m15_1200,
        pdh=2035.0,
        pdl=1985.0,
        eval_server_time=to_server_time("2026-01-13 10:00:03"),  # 12:00:03 Server
    )
    assert len(res_c3.events) == 1
    assert res_c3.events[0].reason == CANCEL_C3_EXPIRED

    # 3. Early US holiday close at 20:00 Server Time (no new M15 bars after 19:45):
    # When 23:00:05 Server Time arrives with the same 19:45 bar, C4_ROLLOVER still cancels dangling pending order!
    st_hol = SymbolState()
    _seed_pending_buy(st_hol, created_at="2026-01-13T19:30:00+02:00")
    m15_1945 = make_series_from_ohlc([(2005, 2008, 2002, 2006)], end_open_server="2026-01-13 19:45")
    # First processed at 20:00
    res_2000 = evaluate_symbol(sym_cfg, global_cfg, st_hol, h1, m15_1945, pdh=2035.0, pdl=1985.0)
    assert res_2000.events == []
    assert st_hol.pending_order is not None
    # At 23:00:05 Server (21:00:05 UTC), market still halted on 19:45 bar -> C4_ROLLOVER fires once!
    res_2300 = evaluate_symbol(
        sym_cfg,
        global_cfg,
        st_hol,
        h1,
        m15_1945,
        pdh=2035.0,
        pdl=1985.0,
        eval_server_time=to_server_time("2026-01-13 21:00:05"),
    )
    assert res_2300.skipped_duplicate_bar is True
    assert len(res_2300.events) == 1
    assert res_2300.events[0].reason == CANCEL_C4_ROLLOVER
    assert st_hol.pending_order is None


def test_h1_poi_broken_on_h1_bar1_close_excluded_from_retest_underneath(
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs
    base_h1_bars = list(build_bullish_h1_context("2026-01-13 07:00").chronological())
    # Replace H1[1] with a bearish smash candle closing at 1995.0 (breaking below FVG [2000, 2005] AND OB [1996, 2000]!)
    base_h1_bars[-1] = make_bar("2026-01-13 07:00", 2010.0, 2011.0, 1994.5, 1995.0, interval_minutes=60)
    h1_smashed = BarSeries.from_closed_bars(base_h1_bars, interval_minutes=60)

    st_h1 = compute_structure_5bar(h1_smashed)
    assert st_h1.trend == 1  # H1 extSL is 1990.0 so H1 structure is still +1
    fvgs, obs = build_h1_poi_pool(h1_smashed, st_h1.trend, st_h1.mid50)
    assert fvgs == [], "Bullish H1_FVG closed below on H1[1] must be excluded!"
    assert obs == [], "Bullish H1_OB closed below on H1[1] must be excluded!"

    # Retest from underneath on M15 (low=1995.0, close=2001.0) must NOT arm a Buy watch!
    sym_state = SymbolState()
    m15_retest_under = make_series_from_ohlc(
        _make_base_m15_history(count=15, base_price=2006.0) + [(1995.0, 2001.5, 1995.0, 2001.0)],
        end_open_server="2026-01-13 08:00",
    )
    res = evaluate_symbol(sym_cfg, global_cfg, sym_state, h1_smashed, m15_retest_under, pdh=2035.0, pdl=1980.0)
    assert res.watch_state_after == 0


def test_normalize_price_odd_fvg_midpoint_ieee754_half_up_exact() -> None:
    # Exact math: (2000.21 + 1999.20)/2 + 1.2*0.25 = 1999.705 + 0.30 = 2000.005 -> rounds HALF_UP to 2000.01
    # (Raw binary64 float is 2000.0049999999999)
    raw_val = ((2000.21 + 1999.20) / 2.0) + 1.2 * 0.25
    assert normalize_price(raw_val, 2) == 2000.01
    with pytest.raises(ValueError):
        normalize_price(float("inf"), 2)


def test_structure_5bar_multi_swing_choch_grade_a_reversal_and_130_lookback_boundary() -> None:
    # 1. Bull BOS -> Bear CHoCH -> Sweep of Bear Fractal Low (without Bear BOS) -> Bull CHoCH == GradeA_SweepBOS!
    ohlc = [
        (100, 103, 99, 102),
        (102, 105, 101, 104),
        (104, 110, 103, 106),  # FH = 110
        (106, 107, 102, 103),
        (103, 104, 100, 101),  # confirms FH = 110
        (101, 102, 96, 98),    # minLow = 96
        (98, 106, 97, 105),
        (105, 114, 104, 113),  # Bull BOS (+1)! extSL = 96
        (113, 120, 112, 118),  # Peak = 120
        (118, 119, 108, 109),
        (109, 110, 93, 94),    # Bear CHoCH (-1)! Close 94 < 96, anchors extSH = 120
        (94, 96, 90, 92),      # Bear trough FL = 90
        (92, 98, 91, 97),
        (97, 102, 94, 100),    # confirms FL = 90 (extSL = 90)
        (100, 101, 88, 92),    # Wicks to 88 < 90 WITH Close 92 >= 90 (Liquidity Sweep, NO Bear BOS!)
        (92, 105, 91, 104),
        (104, 115, 103, 114),  # confirms swept FL = 88 while preserving prevExtSL = 90!
        (114, 124, 113, 122),  # Bull CHoCH (+1)! Close 122 > 120 after sweeping 88 < 90 -> GradeA_SweepBOS!
    ]
    st_rev = compute_structure_5bar(make_series_from_ohlc(ohlc, interval_minutes=60))
    assert st_rev.trend == 1
    assert st_rev.grade == "GradeA_SweepBOS"
    assert st_rev.ext_sl == 88.0
    assert st_rev.mid50 == (124.0 + 88.0) / 2.0

    # 2. 130-bar lookback boundary stability: prepending >10 old bars beyond bar 134 does not alter active 130-bar result
    padding = [(95.0, 97.0, 93.0, 96.0)] * 125
    s_143 = make_series_from_ohlc(padding + ohlc, interval_minutes=60)
    s_160 = make_series_from_ohlc([(50.0, 300.0, 10.0, 50.0)] * 17 + padding + ohlc, interval_minutes=60)
    st_143 = compute_structure_5bar(s_143, lookback=130)
    st_160 = compute_structure_5bar(s_160, lookback=130)
    assert st_143 == st_160


def test_us_dst_november_fallback_h1_cache_buckets_out_of_order_cdn_and_fill_bar_wick(
    tmp_path: Path,
    default_configs: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    global_cfg, sym_cfg = default_configs

    # 1. US DST Fall-Back Sunday (2026-11-01): 05:30 UTC = 08:30+03:00 Server vs 06:30 UTC = 08:30+02:00 Server!
    # Both have Server wall-clock hour 08:00, so H1 cache MUST NOT collide across the DST offset shift!
    mock_session = MagicMock()
    call_counter = [0]

    def dst_get(url: str, params: dict[str, Any], timeout: int) -> MagicMock:
        call_counter[0] += 1
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if call_counter[0] == 1:
            resp.json.return_value = {
                "values": [
                    {"datetime": "2026-11-01 05:00:00", "open": "2000", "high": "2005", "low": "1999", "close": "2002"},
                    {"datetime": "2026-11-01 04:00:00", "open": "1995", "high": "2001", "low": "1994", "close": "2000"},
                ]
            }
        else:
            resp.json.return_value = {
                "values": [
                    {"datetime": "2026-11-01 06:00:00", "open": "2002", "high": "2010", "low": "2001", "close": "2008"},
                    {"datetime": "2026-11-01 05:00:00", "open": "2000", "high": "2005", "low": "1999", "close": "2002"},
                ]
            }
        return resp

    mock_session.get.side_effect = dst_get
    provider = TwelveDataProvider(api_key="k", session=mock_session, cache_path=tmp_path / "dst_h1.json")
    h1_edt, cached_edt = provider.fetch_h1("XAU/USD", now_utc=datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc))
    h1_est, cached_est = provider.fetch_h1("XAU/USD", now_utc=datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc))
    assert cached_edt is False
    assert cached_est is False  # Must NOT falsely hit the 08:00+0300 cache during 08:00+0200!
    assert h1_edt[1].close == 2000.0
    assert h1_est[1].close == 2002.0

    # 2. Out-of-order stale CDN M15 bar (07:45 arriving after 08:00 already processed) is skipped as duplicate
    st_cdn = SymbolState()
    st_cdn.mark_m15_bar_processed("2026-01-13T08:00:00+02:00")
    assert st_cdn.is_duplicate_m15_bar("2026-01-13T07:45:00+02:00") is True
    assert st_cdn.is_duplicate_m15_bar("2026-01-13T06:00:00Z") is True  # Same instant in UTC ISO
    assert st_cdn.is_duplicate_m15_bar("2026-01-13T08:15:00+02:00") is False

    # 3. Same-bar fill on bearish plunge candle (Open=2004 -> High=2021 >= TP 2020 -> Low=1999.5 fills 2000 -> Close=2000.5)
    # must NOT falsely credit +4.0R TP on the pre-fill upper wick!
    st_wick = SymbolState()
    _seed_pending_buy(st_wick, created_at="2026-01-13T09:00:00+02:00")
    h1 = build_bullish_h1_context()
    m15_bear_fill = make_series_from_ohlc(
        [(2004.0, 2021.0, 1999.5, 2000.5)],
        end_open_server="2026-01-13 09:15",
    )
    res_wick = evaluate_symbol(sym_cfg, global_cfg, st_wick, h1, m15_bear_fill, pdh=2035.0, pdl=1985.0)
    assert [e.event_type for e in res_wick.events] == [EVENT_ORDER_FILLED]
    assert st_wick.active_trade is not None


