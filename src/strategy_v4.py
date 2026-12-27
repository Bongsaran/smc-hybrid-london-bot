"""SMC Hybrid London (V4 H1-Core — H1Only Edition) Mechanical Strategy Engine.

Implements 100% zero-lookahead MQL5 parity across:
- Order Lifecycle: PENDING -> ACTIVE fill detection, Auto-Cancel C1-C4, Set-and-Forget SL/TP
- STATE 0: London Killzone (08:00-10:59 Server), Mon-Thu gate, Exclusivity, Daily Limits (2/2)
- STATE 1: 5-Bar Fractal H1 Primary Structure (Zero Lookahead, p = i + 2), Grade A/B BOS,
           H1 Equilibrium mid50, Recent H1 Fractals (3..28), M15 [PRIORITY PULLBACK] badge
- STATE 2: H1Only Location Watch (H1_FVG, H1_OB, PD_Sweep, H1_Sweep) with k = i-1..2
           mitigation check (index 1 grace window) and 3-hour / close-invalidation lifecycle
- STATE 3: M15 Execution Trigger Variant A (swIdx >= 2, CISD OR IFVG with [IFVG EDGE],
           Displacement FVG >= 0.25 * ATR(14))
- STATE 4: FVG_50 Entry, 1.2x Spread Buffer, Manual Gap Guard (0.15 * ATR), SL Bounds
           [max(0.50*ATR, 5.0*spread) .. 3.50*ATR], Fixed 4.0R TP verification, USC Risk/Lot calc
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from src.data_provider import BarSeries, MarketDataBundle
from src.state_manager import BotState, SymbolState
from src.time_utils import (
    is_london_killzone,
    is_rollover_hour,
    is_trading_day,
    now_server_time,
    to_server_time,
)


STRATEGY_TAG = "[V4-LDN]"
MT5_COMMENT = "V4"
NEWS_GUARD_TEXT = (
    "NEWS GUARD: Check USD Red News (19:30/20:30 TH). Close/reduce 30m prior if still open!"
)

ALLOWED_WATCH_SOURCES: frozenset[str] = frozenset(
    {"H1_FVG", "H1_OB", "PD_Sweep", "H1_Sweep"}
)

# Event type constants
EVENT_NEW_PENDING = "NEW_PENDING"
EVENT_ORDER_FILLED = "ORDER_FILLED"
EVENT_CANCEL_PENDING = "CANCEL_PENDING"
EVENT_TRADE_CLOSED_TP = "TRADE_CLOSED_TP"
EVENT_TRADE_CLOSED_SL = "TRADE_CLOSED_SL"

# Cancel reason codes
CANCEL_C1_MISSED_BOAT = "C1_MISSED_BOAT"
CANCEL_C2_INVALID_SL = "C2_INVALID_SL"
CANCEL_C3_EXPIRED = "C3_EXPIRED"
CANCEL_C4_ROLLOVER = "C4_ROLLOVER"


def normalize_price(price: float, digits: int) -> float:
    """Round price half-away-from-zero to ``digits`` decimals (matching MQL5 NormalizeDouble)."""
    if digits < 0:
        raise ValueError(f"digits must be >= 0, got {digits}")
    if not math.isfinite(price):
        raise ValueError(f"price must be finite, got {price!r}")
    quant = Decimal(10) ** (-digits)
    clean_digits = max(12, digits + 4)
    cleaned = Decimal(f"{price:.{clean_digits}f}")
    return float(cleaned.quantize(quant, rounding=ROUND_HALF_UP))


def calc_atr_wilder(series: BarSeries, period: int = 14) -> float:
    """Compute MT5-identical Wilder's SMMA iATR(period) on closed bar index 1.

    Formula:
    - Seed ATR on first ``period`` True Ranges using simple average: ``SMA(TR, period)``
    - Smooth subsequent closed bars: ``atr = (prev_atr * (period - 1) + tr) / period``
    - Return final value corresponding to ``series[1]`` (most recent closed bar).
    """
    if period <= 0:
        raise ValueError(f"ATR period must be > 0, got {period}")
    chron = series.chronological()
    n = len(chron)
    if n < period:
        return 0.0

    if n >= period + 1:
        trs: list[float] = []
        for idx in range(1, n):
            cur = chron[idx]
            prev_close = chron[idx - 1].close
            tr = max(
                cur.high - cur.low,
                abs(cur.high - prev_close),
                abs(cur.low - prev_close),
            )
            trs.append(tr)
        atr = sum(trs[:period]) / float(period)
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / float(period)
        return atr

    # Minimal exact-period fallback (n == period)
    trs_exact: list[float] = [chron[0].high - chron[0].low]
    for idx in range(1, n):
        cur = chron[idx]
        prev_close = chron[idx - 1].close
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev_close),
            abs(cur.low - prev_close),
        )
        trs_exact.append(tr)
    return sum(trs_exact) / float(period)


def is_fractal_high(series: BarSeries, p: int) -> bool:
    """Zero-lookahead 5-bar Fractal High centered at closed bar ``p`` (requires ``p >= 3``).

    MQL5 rule: ``H[p] > H[p-1] and H[p] > H[p-2] and H[p] >= H[p+1] and H[p] >= H[p+2]``
    where ``p-1, p-2`` are newer closed bars and ``p+1, p+2`` are older closed bars.
    """
    if p < 3 or (p + 2) > len(series):
        return False
    hp = series[p].high
    return (
        hp > series[p - 1].high
        and hp > series[p - 2].high
        and hp >= series[p + 1].high
        and hp >= series[p + 2].high
    )


def is_fractal_low(series: BarSeries, p: int) -> bool:
    """Zero-lookahead 5-bar Fractal Low centered at closed bar ``p`` (requires ``p >= 3``).

    MQL5 rule: ``L[p] < L[p-1] and L[p] < L[p-2] and L[p] <= L[p+1] and L[p] <= L[p+2]``
    where ``p-1, p-2`` are newer closed bars and ``p+1, p+2`` are older closed bars.
    """
    if p < 3 or (p + 2) > len(series):
        return False
    lp = series[p].low
    return (
        lp < series[p - 1].low
        and lp < series[p - 2].low
        and lp <= series[p + 1].low
        and lp <= series[p + 2].low
    )


@dataclass
class StructureResult:
    """Output of 5-Bar Fractal structure scan (State 1)."""

    trend: int = 0  # +1 Bullish, -1 Bearish, 0 Neutral/Uninitialized
    grade: Optional[str] = None  # "GradeA_SweepBOS" or "GradeB_BOS"
    ext_sh: Optional[float] = None
    ext_sl: Optional[float] = None
    range_hi: Optional[float] = None
    range_lo: Optional[float] = None
    mid50: Optional[float] = None
    has_confirmed_sh: bool = False
    has_confirmed_sl: bool = False


def compute_structure_5bar(series: BarSeries, lookback: int = 130) -> StructureResult:
    """Scan closed candles oldest -> newest (i = startIdx-1 down to 1) with zero lookahead.

    When closed bar ``i`` finishes, bar ``p = i + 2`` becomes newly confirmed as a 5-bar
    fractal using only bars ``[i+4, i+3, i+2, i+1, i]`` (never peering beyond bar ``i``).
    """
    n = len(series)
    if n < 5:
        return StructureResult()

    start_i = min(lookback - 1, n - 4)
    if start_i < 1:
        return StructureResult()

    trend = 0
    grade: Optional[str] = None
    ext_sh: Optional[float] = None
    ext_sl: Optional[float] = None
    prev_ext_sh: Optional[float] = None
    prev_ext_sl: Optional[float] = None
    has_confirmed_sh = False
    has_confirmed_sl = False

    # Seed running leg extremes from the initial 4 lookback-context candles prior to start_i
    seed_bars = [series[k] for k in range(start_i + 1, start_i + 5)]
    min_low_in_leg = min(b.low for b in seed_bars)
    max_high_in_leg = max(b.high for b in seed_bars)

    for i in range(start_i, 0, -1):
        p = i + 2
        bar_i = series[i]

        # 1. Confirm newly matured 5-bar fractals at p = i + 2
        # In trend == -1, ext_sh is the protected structural high anchored by Bear BOS (only updated on Bear BOS).
        if is_fractal_high(series, p) and trend != -1:
            hp = series[p].high
            if not has_confirmed_sh or trend == 0 or hp > (ext_sh if ext_sh is not None else -math.inf):
                if not has_confirmed_sh or trend == 0:
                    min_low_in_leg = min(series[p].low, series[i + 1].low, bar_i.low)
                else:
                    min_low_in_leg = min(min_low_in_leg, series[p].low, series[i + 1].low, bar_i.low)
                prev_ext_sh = ext_sh if ext_sh is not None else hp
                ext_sh = hp
                has_confirmed_sh = True

        # In trend == +1, ext_sl is the protected structural low anchored by Bull BOS (only updated on Bull BOS).
        if is_fractal_low(series, p) and trend != 1:
            lp = series[p].low
            if not has_confirmed_sl or trend == 0 or lp < (ext_sl if ext_sl is not None else math.inf):
                if not has_confirmed_sl or trend == 0:
                    max_high_in_leg = max(series[p].high, series[i + 1].high, bar_i.high)
                else:
                    max_high_in_leg = max(max_high_in_leg, series[p].high, series[i + 1].high, bar_i.high)
                prev_ext_sl = ext_sl if ext_sl is not None else lp
                ext_sl = lp
                has_confirmed_sl = True

        # 2. Update leg extremes with current closed bar i
        if bar_i.low < min_low_in_leg:
            min_low_in_leg = bar_i.low
        if bar_i.high > max_high_in_leg:
            max_high_in_leg = bar_i.high

        # 3. Body-close BOS / CHoCH evaluation
        if has_confirmed_sh and ext_sh is not None and bar_i.close > ext_sh:
            if prev_ext_sl is not None and min_low_in_leg < prev_ext_sl:
                grade = "GradeA_SweepBOS"
            else:
                grade = "GradeB_BOS"
            prev_ext_sh = ext_sh
            ext_sl = min_low_in_leg
            prev_ext_sl = ext_sl
            has_confirmed_sl = True
            has_confirmed_sh = False
            trend = 1
            max_high_in_leg = bar_i.high
            min_low_in_leg = bar_i.low

        elif has_confirmed_sl and ext_sl is not None and bar_i.close < ext_sl:
            if prev_ext_sh is not None and max_high_in_leg > prev_ext_sh:
                grade = "GradeA_SweepBOS"
            else:
                grade = "GradeB_BOS"
            prev_ext_sl = ext_sl
            ext_sh = max_high_in_leg
            prev_ext_sh = ext_sh
            has_confirmed_sh = True
            has_confirmed_sl = False
            trend = -1
            min_low_in_leg = bar_i.low
            max_high_in_leg = bar_i.high

    range_hi: Optional[float] = None
    range_lo: Optional[float] = None
    mid50: Optional[float] = None

    if trend == 1 and ext_sl is not None:
        range_lo = ext_sl
        range_hi = max(ext_sh, max_high_in_leg) if (has_confirmed_sh and ext_sh is not None) else max_high_in_leg
        mid50 = (range_hi + range_lo) / 2.0
    elif trend == -1 and ext_sh is not None:
        range_hi = ext_sh
        range_lo = min(ext_sl, min_low_in_leg) if (has_confirmed_sl and ext_sl is not None) else min_low_in_leg
        mid50 = (range_hi + range_lo) / 2.0
    elif has_confirmed_sh and has_confirmed_sl and ext_sh is not None and ext_sl is not None:
        range_hi = ext_sh
        range_lo = ext_sl
        mid50 = (range_hi + range_lo) / 2.0

    return StructureResult(
        trend=trend,
        grade=grade,
        ext_sh=ext_sh,
        ext_sl=ext_sl,
        range_hi=range_hi,
        range_lo=range_lo,
        mid50=mid50,
        has_confirmed_sh=has_confirmed_sh,
        has_confirmed_sl=has_confirmed_sl,
    )


def find_recent_h1_fractals(
    h1_series: BarSeries,
    min_p: int = 3,
    max_p: int = 28,
) -> tuple[Optional[float], Optional[float]]:
    """Scan closed H1 bars ``p = 3..28`` for most recent confirmed ``(recentH1FH, recentH1FL)``."""
    n = len(h1_series)
    if n < 5:
        return None, None

    upper_p = min(max_p, n - 2)
    recent_fh: Optional[float] = None
    recent_fl: Optional[float] = None

    for p in range(max(3, min_p), upper_p + 1):
        if recent_fh is None and is_fractal_high(h1_series, p):
            recent_fh = h1_series[p].high
        if recent_fl is None and is_fractal_low(h1_series, p):
            recent_fl = h1_series[p].low
        if recent_fh is not None and recent_fl is not None:
            break

    return recent_fh, recent_fl


@dataclass(frozen=True)
class POIZone:
    """Unmitigated H1 FVG or paired H1 Order Block in H1 Discount/Premium."""

    source: str  # "H1_FVG" or "H1_OB"
    direction: int  # +1 Buy, -1 Sell
    top: float
    bot: float
    invalid: float
    bar_index: int


def build_h1_poi_pool(
    h1_series: BarSeries,
    h1_trend: int,
    h1_mid50: Optional[float],
    max_scan: int = 35,
    max_fvgs: int = 4,
) -> tuple[list[POIZone], list[POIZone]]:
    """Rebuild H1 POI pool (bars 1..35, max 4 FVGs + paired OBs).

    Mitigation check runs from ``k = i - 1`` down to ``2``, intentionally leaving
    ``index 1`` as a 1-bar grace window so a newly tapped H1 zone can still arm watch
    (matching MQL5 V4). Zones already invalidated on ``H1[1].close`` are excluded.
    """
    if h1_trend not in (1, -1) or h1_mid50 is None or len(h1_series) < 3:
        return [], []

    limit_i = min(max_scan, len(h1_series) - 2)
    h1_bar1 = h1_series[1]
    fvg_zones: list[POIZone] = []
    ob_zones: list[POIZone] = []

    for i in range(1, limit_i + 1):
        if len(fvg_zones) >= max_fvgs and len(ob_zones) >= max_fvgs:
            break

        c_new = h1_series[i]
        c_old = h1_series[i + 2]  # Preceding OB candle i+2

        if h1_trend == 1:
            # Bullish 3-bar FVG: Low[i] > High[i+2]
            if c_new.low <= c_old.high:
                continue

            f_bot = c_old.high
            f_top = c_new.low
            # 1. H1_FVG in Discount (fTop <= h1_mid50), mitigation k = i-1 down to 2 (index 1 = grace)
            if len(fvg_zones) < max_fvgs and f_top <= h1_mid50:
                fvg_mitigated = any(
                    h1_series[k].low <= f_top for k in range(i - 1, 1, -1)
                )
                fvg_broken_on_h1_close = i >= 2 and h1_bar1.close < f_bot
                if not fvg_mitigated and not fvg_broken_on_h1_close:
                    fvg_zones.append(
                        POIZone(
                            source="H1_FVG",
                            direction=1,
                            top=f_top,
                            bot=f_bot,
                            invalid=f_bot,
                            bar_index=i,
                        )
                    )

            # 2. Paired H1_OB (candle i+2) in Discount, mitigation k = i-1 down to 2 (index 1 = grace)
            ob_top = c_old.high
            ob_bot = c_old.low
            if len(ob_zones) < max_fvgs and ob_top <= h1_mid50:
                ob_mitigated = any(
                    h1_series[k].low <= ob_top for k in range(i - 1, 1, -1)
                )
                ob_broken_on_h1_close = h1_bar1.close < ob_bot
                if not ob_mitigated and not ob_broken_on_h1_close:
                    ob_zones.append(
                        POIZone(
                            source="H1_OB",
                            direction=1,
                            top=ob_top,
                            bot=ob_bot,
                            invalid=ob_bot,
                            bar_index=i + 2,
                        )
                    )

        else:  # h1_trend == -1
            # Bearish 3-bar FVG: High[i] < Low[i+2]
            if c_new.high >= c_old.low:
                continue

            f_top = c_old.low
            f_bot = c_new.high
            # 1. H1_FVG in Premium (fBot >= h1_mid50), mitigation k = i-1 down to 2 (index 1 = grace)
            if len(fvg_zones) < max_fvgs and f_bot >= h1_mid50:
                fvg_mitigated = any(
                    h1_series[k].high >= f_bot for k in range(i - 1, 1, -1)
                )
                fvg_broken_on_h1_close = i >= 2 and h1_bar1.close > f_top
                if not fvg_mitigated and not fvg_broken_on_h1_close:
                    fvg_zones.append(
                        POIZone(
                            source="H1_FVG",
                            direction=-1,
                            top=f_top,
                            bot=f_bot,
                            invalid=f_top,
                            bar_index=i,
                        )
                    )

            # 2. Paired H1_OB (candle i+2) in Premium, mitigation k = i-1 down to 2 (index 1 = grace)
            ob_top = c_old.high
            ob_bot = c_old.low
            if len(ob_zones) < max_fvgs and ob_bot >= h1_mid50:
                ob_mitigated = any(
                    h1_series[k].high >= ob_bot for k in range(i - 1, 1, -1)
                )
                ob_broken_on_h1_close = h1_bar1.close > ob_top
                if not ob_mitigated and not ob_broken_on_h1_close:
                    ob_zones.append(
                        POIZone(
                            source="H1_OB",
                            direction=-1,
                            top=ob_top,
                            bot=ob_bot,
                            invalid=ob_top,
                            bar_index=i + 2,
                        )
                    )

    return fvg_zones, ob_zones


@dataclass
class StrategyEvent:
    """Actionable lifecycle or signal event emitted during M15 evaluation."""

    event_type: str
    symbol: str
    broker_symbol: str
    timestamp_server: str
    paper_mode: bool = False
    direction: Optional[str] = None  # "BUY" or "SELL"
    order: Optional[dict[str, Any]] = None
    reason: Optional[str] = None
    result_r: Optional[float] = None
    tag: str = STRATEGY_TAG


@dataclass
class EvaluationResult:
    """Diagnostic & event summary for a single symbol M15 bar evaluation."""

    symbol: str
    evaluated_at_server: str
    m15_bar_time_server: Optional[str] = None
    skipped_duplicate_bar: bool = False
    gate_blocked_reason: Optional[str] = None
    guard_rejected_reason: Optional[str] = None
    h1_trend: int = 0
    m15_trend: int = 0
    h1_mid50: Optional[float] = None
    atr_m15: float = 0.0
    watch_state_after: int = 0
    watch_source_after: Optional[str] = None
    events: list[StrategyEvent] = field(default_factory=list)


def compute_position_sizing(
    risk_dist: float,
    global_cfg: dict[str, Any],
    symbol_cfg: dict[str, Any],
    actual_rr: float,
) -> dict[str, Any]:
    """Compute lot size, Planned_Risk_USC, and Planned_Reward_USC.

    Respects ``fixed_lot_override = 0.01`` during the 30-trade forward test while still
    computing exact ``planned_risk_usc`` and R-multiple metrics for alerts & journal.
    """
    account_balance = float(global_cfg.get("account_balance", 1500.0))
    account_currency = str(global_cfg.get("account_currency", "USC"))
    risk_percent = float(
        symbol_cfg.get("risk_percent", global_cfg.get("risk_percent", 1.0))
    )
    fixed_override = (
        symbol_cfg["fixed_lot_override"]
        if "fixed_lot_override" in symbol_cfg
        else global_cfg.get("fixed_lot_override")
    )
    usc_per_unit_001 = float(
        symbol_cfg.get(
            "usc_per_dollar_per_001_lot",
            symbol_cfg.get("usc_per_unit_per_001_lot", 1.0),
        )
    )

    if fixed_override is not None and float(fixed_override) > 0:
        lot_size = round(float(fixed_override), 2)
    else:
        target_risk_usc = account_balance * (risk_percent / 100.0)
        risk_per_001 = risk_dist * usc_per_unit_001
        if risk_per_001 > 0:
            steps = math.floor(target_risk_usc / risk_per_001)
            lot_size = round(max(0.01, steps * 0.01), 2)
        else:
            lot_size = 0.01

    lot_units_001 = lot_size / 0.01
    planned_risk_usc = round(risk_dist * lot_units_001 * usc_per_unit_001, 2)
    planned_reward_usc = round(planned_risk_usc * actual_rr, 2)
    risk_pct_actual = (
        round((planned_risk_usc / account_balance) * 100.0, 2)
        if account_balance > 0
        else 0.0
    )

    return {
        "lot_size": lot_size,
        "planned_risk_usc": planned_risk_usc,
        "planned_reward_usc": planned_reward_usc,
        "risk_percent_actual": risk_pct_actual,
        "account_currency": account_currency,
    }


def _manage_active_trade(
    sym_state: SymbolState,
    m15_bar1: Any,
    eval_server_iso: str,
    symbol: str,
    broker_symbol: str,
    paper_mode: bool,
    is_fill_bar: bool = False,
) -> list[StrategyEvent]:
    """Check Set-and-Forget SL / TP hits on an ACTIVE position."""
    events: list[StrategyEvent] = []
    trade = sym_state.active_trade
    if trade is None:
        return events

    direction = trade["direction"]
    entry = float(trade["entry"])
    sl = float(trade["sl"])
    tp = float(trade["tp"])
    actual_rr = float(trade.get("actual_rr", trade.get("target_rr", 4.0)))

    sl_hit = False
    tp_hit = False

    if direction == "BUY":
        sl_hit = m15_bar1.low <= sl
        if is_fill_bar:
            # On the fill candle itself, a bearish candle (Close < Open < tp with Open > entry)
            # visited High before dropping to Low to fill entry, so pre-fill High did not hit TP.
            post_fill_tp_valid = (
                m15_bar1.open <= entry
                or m15_bar1.close >= m15_bar1.open
                or m15_bar1.close >= tp
            )
            tp_hit = m15_bar1.high >= tp and post_fill_tp_valid
        else:
            tp_hit = m15_bar1.high >= tp
    else:  # SELL
        sl_hit = m15_bar1.high >= sl
        if is_fill_bar:
            post_fill_tp_valid = (
                m15_bar1.open >= entry
                or m15_bar1.close <= m15_bar1.open
                or m15_bar1.close <= tp
            )
            tp_hit = m15_bar1.low <= tp and post_fill_tp_valid
        else:
            tp_hit = m15_bar1.low <= tp

    # Conservative conflict resolution: if a single M15 bar spans both SL and TP, count SL first
    if sl_hit:
        closed_trade = dict(trade)
        closed_trade["closed_at_server"] = eval_server_iso
        closed_trade["close_reason"] = "SL"
        closed_trade["result_r"] = -1.0
        sym_state.active_trade = None
        sym_state.daily_losses += 1
        events.append(
            StrategyEvent(
                event_type=EVENT_TRADE_CLOSED_SL,
                symbol=symbol,
                broker_symbol=broker_symbol,
                timestamp_server=eval_server_iso,
                paper_mode=paper_mode,
                direction=direction,
                order=closed_trade,
                reason="SL_HIT",
                result_r=-1.0,
            )
        )
    elif tp_hit:
        closed_trade = dict(trade)
        closed_trade["closed_at_server"] = eval_server_iso
        closed_trade["close_reason"] = "TP"
        closed_trade["result_r"] = actual_rr
        sym_state.active_trade = None
        events.append(
            StrategyEvent(
                event_type=EVENT_TRADE_CLOSED_TP,
                symbol=symbol,
                broker_symbol=broker_symbol,
                timestamp_server=eval_server_iso,
                paper_mode=paper_mode,
                direction=direction,
                order=closed_trade,
                reason="TP_HIT",
                result_r=actual_rr,
            )
        )

    return events


def _manage_pending_order(
    sym_state: SymbolState,
    m15_bar1: Any,
    eval_server_dt: datetime,
    symbol: str,
    broker_symbol: str,
    paper_mode: bool,
) -> list[StrategyEvent]:
    """Evaluate PENDING order Fill Detection or Auto-Cancel C1-C4 on closed M15 bar 1."""
    events: list[StrategyEvent] = []
    pending = sym_state.pending_order
    if pending is None:
        return events

    eval_server_iso = eval_server_dt.isoformat()
    direction = pending["direction"]
    entry = float(pending["entry"])
    sl = float(pending["sl"])
    tp = float(pending["tp"])
    risk_dist = float(pending["risk_dist"])

    # 1. Fill Detection FIRST: "If bar touches entry, move state to ACTIVE"
    touched_entry = m15_bar1.low <= entry <= m15_bar1.high
    if touched_entry:
        active = dict(pending)
        active["status"] = "ACTIVE"
        active["filled_at_server"] = eval_server_iso
        active["filled_bar_time"] = m15_bar1.time_server_iso
        sym_state.pending_order = None
        sym_state.active_trade = active
        sym_state.daily_trades += 1
        events.append(
            StrategyEvent(
                event_type=EVENT_ORDER_FILLED,
                symbol=symbol,
                broker_symbol=broker_symbol,
                timestamp_server=eval_server_iso,
                paper_mode=paper_mode,
                direction=direction,
                order=dict(active),
                reason="ENTRY_TOUCHED",
            )
        )
        # Also verify whether the fill bar itself continued into SL or TP
        events.extend(
            _manage_active_trade(
                sym_state=sym_state,
                m15_bar1=m15_bar1,
                eval_server_iso=eval_server_iso,
                symbol=symbol,
                broker_symbol=broker_symbol,
                paper_mode=paper_mode,
                is_fill_bar=True,
            )
        )
        return events

    # 2. Unfilled Auto-Cancel Rules (C1 - C4)
    cancel_reason: Optional[str] = None

    # C1 (MissedBoat): Unfilled AND price reached entry +/- 2.5 * risk_dist or tp
    if direction == "BUY":
        if m15_bar1.high >= (entry + 2.5 * risk_dist) or m15_bar1.high >= tp:
            cancel_reason = CANCEL_C1_MISSED_BOAT
    else:  # SELL
        if m15_bar1.low <= (entry - 2.5 * risk_dist) or m15_bar1.low <= tp:
            cancel_reason = CANCEL_C1_MISSED_BOAT

    # C2 (InvalidSL): Unfilled AND closed M15 bar closed beyond sl
    if cancel_reason is None:
        if direction == "BUY" and m15_bar1.close < sl:
            cancel_reason = CANCEL_C2_INVALID_SL
        elif direction == "SELL" and m15_bar1.close > sl:
            cancel_reason = CANCEL_C2_INVALID_SL

    # C3 (Expired): Unfilled >= 4 hours
    if cancel_reason is None:
        created_dt = to_server_time(pending["created_at_server"])
        if (eval_server_dt - created_dt) >= timedelta(hours=4):
            cancel_reason = CANCEL_C3_EXPIRED

    # C4 (Rollover): Server hour reaches 23:00
    if cancel_reason is None and is_rollover_hour(eval_server_dt, rollover_hour=23):
        cancel_reason = CANCEL_C4_ROLLOVER

    if cancel_reason is not None:
        cancelled = dict(pending)
        cancelled["status"] = "CANCELLED"
        cancelled["cancelled_at_server"] = eval_server_iso
        cancelled["cancel_reason"] = cancel_reason
        sym_state.pending_order = None
        events.append(
            StrategyEvent(
                event_type=EVENT_CANCEL_PENDING,
                symbol=symbol,
                broker_symbol=broker_symbol,
                timestamp_server=eval_server_iso,
                paper_mode=paper_mode,
                direction=direction,
                order=cancelled,
                reason=cancel_reason,
            )
        )

    return events


def _check_state3_trigger(
    m15: BarSeries,
    watch_dir: int,
    ref_sweep_price: float,
    atr: float,
    digits: int,
) -> Optional[dict[str, Any]]:
    """Evaluate STATE 3 (Variant A) on closed M15 bars when watch_state != 0.

    Returns trigger details dict if triggered, or None otherwise.
    """
    n = len(m15)
    if watch_dir not in (1, -1) or n < 4 or atr <= 0:
        return None

    eps = max(1e-9, 0.1 * (10.0 ** (-digits)))

    # 1. Locate swIdx: most recent bar in 1..20 touching/sweeping ref_sweep_price; require swIdx >= 2
    sw_idx: Optional[int] = None
    for idx in range(1, min(20, n) + 1):
        b = m15[idx]
        if watch_dir == 1:
            if b.low <= (ref_sweep_price + eps):
                sw_idx = idx
                break
        else:
            if b.high >= (ref_sweep_price - eps):
                sw_idx = idx
                break

    if sw_idx is None or sw_idx < 2:
        return None

    bar1 = m15[1]

    # 2A. CISD check
    cisd_triggered = False
    if watch_dir == 1:  # Buy: walk back through consecutive bearish bars from swIdx
        k = sw_idx
        first_bear: Optional[int] = None
        while k <= n and m15[k].close < m15[k].open:
            first_bear = k
            k += 1
        cisd_lvl = m15[first_bear].open if first_bear is not None else m15[sw_idx].high
        cisd_triggered = bar1.close > cisd_lvl
    else:  # Sell: walk back through consecutive bullish bars from swIdx
        k = sw_idx
        first_bull: Optional[int] = None
        while k <= n and m15[k].close > m15[k].open:
            first_bull = k
            k += 1
        cisd_lvl = m15[first_bull].open if first_bull is not None else m15[sw_idx].low
        cisd_triggered = bar1.close < cisd_lvl

    # 2B. IFVG check: most recent opposing FVG in swIdx..28; trigger if Close[1] closes beyond it
    ifvg_triggered = False
    ifvg_level: Optional[float] = None
    max_ifvg_idx = min(28, n - 2)
    for idx in range(sw_idx, max_ifvg_idx + 1):
        c_new = m15[idx]
        c_old = m15[idx + 2]
        if watch_dir == 1:
            # Opposing FVG for Buy is a Bearish M15 FVG (High[idx] < Low[idx+2])
            if c_new.high < c_old.low:
                ifvg_level = c_old.low  # Top of opposing Bearish FVG
                ifvg_triggered = bar1.close > ifvg_level
                break
        else:
            # Opposing FVG for Sell is a Bullish M15 FVG (Low[idx] > High[idx+2])
            if c_new.low > c_old.high:
                ifvg_level = c_old.high  # Bottom of opposing Bullish FVG
                ifvg_triggered = bar1.close < ifvg_level
                break

    if not (cisd_triggered or ifvg_triggered):
        return None

    # 3. Displacement FVG: directional M15 FVG in bars 1..min(4, swIdx) with gap >= 0.25 * atr
    disp_fvg_top: Optional[float] = None
    disp_fvg_bot: Optional[float] = None
    disp_fvg_idx: Optional[int] = None
    min_disp_gap = 0.25 * atr

    max_disp_idx = min(4, sw_idx, n - 2)
    for idx in range(1, max_disp_idx + 1):
        c_new = m15[idx]
        c_old = m15[idx + 2]
        if watch_dir == 1:
            gap = c_new.low - c_old.high
            if gap >= min_disp_gap - 1e-12:
                disp_fvg_top = c_new.low
                disp_fvg_bot = c_old.high
                disp_fvg_idx = idx
                break
        else:
            gap = c_old.low - c_new.high
            if gap >= min_disp_gap - 1e-12:
                disp_fvg_top = c_old.low
                disp_fvg_bot = c_new.high
                disp_fvg_idx = idx
                break

    if disp_fvg_top is None or disp_fvg_bot is None:
        return None

    if cisd_triggered and ifvg_triggered:
        trigger_type = "CISD+IFVG"
    elif cisd_triggered:
        trigger_type = "CISD"
    else:
        trigger_type = "IFVG"

    return {
        "sw_idx": sw_idx,
        "cisd_triggered": cisd_triggered,
        "cisd_level": cisd_lvl,
        "ifvg_triggered": ifvg_triggered,
        "ifvg_level": ifvg_level,
        "ifvg_edge": bool(ifvg_triggered and not cisd_triggered),
        "trigger_type": trigger_type,
        "fvg_top": disp_fvg_top,
        "fvg_bot": disp_fvg_bot,
        "fvg_idx": disp_fvg_idx,
    }


def evaluate_symbol(
    symbol_cfg: dict[str, Any],
    global_cfg: dict[str, Any],
    sym_state: SymbolState,
    h1: BarSeries,
    m15: BarSeries,
    pdh: Optional[float],
    pdl: Optional[float],
    eval_server_time: Optional[datetime] = None,
    current_spread: Optional[float] = None,
) -> EvaluationResult:
    """Run one complete closed-bar V4 evaluation cycle for a single symbol."""
    symbol = str(symbol_cfg["symbol"])
    broker_symbol = str(symbol_cfg.get("broker_symbol") or symbol)
    paper_mode = bool(global_cfg.get("paper_mode", False))

    if len(m15) == 0:
        now_iso = eval_server_time.isoformat() if eval_server_time else ""
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=now_iso,
            gate_blocked_reason="EMPTY_M15_DATA",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
        )

    m15_bar1 = m15[1]
    bar1_close_dt = m15_bar1.close_time_server
    if eval_server_time is not None:
        raw_eval_dt = (
            to_server_time(eval_server_time)
            if eval_server_time.tzname() != "ICM_SERVER"
            else eval_server_time
        )
        # Snap normal live cron execution within [bar_close, bar_close + 15m) to exact bar_close
        # so runner startup jitter cannot shift Killzone boundaries, 3h watch age, or 4h C3 expiry,
        # while genuine feed outages (>= 15m stale) retain real wall-clock raw_eval_dt.
        lag_seconds = (raw_eval_dt - bar1_close_dt).total_seconds()
        if 0.0 <= lag_seconds < float(m15_bar1.interval_minutes * 60):
            eval_dt = bar1_close_dt
        else:
            eval_dt = raw_eval_dt
    else:
        eval_dt = bar1_close_dt

    eval_iso = eval_dt.isoformat()
    bar1_iso = m15_bar1.time_server_iso

    # 0. Idempotency check against duplicate cron invocations on the same closed M15 candle
    if sym_state.is_duplicate_m15_bar(bar1_iso):
        dup_events: list[StrategyEvent] = []
        if eval_dt > bar1_close_dt:
            # Wall-clock advanced >=15m without a new candle (e.g. early holiday close or feed stall):
            # enforce pure time-based housekeeping without re-evaluating stale candle OHLC.
            sym_state.sync_daily_quota(eval_dt)
            start_hour_dup = int(symbol_cfg.get("start_hour_server", 8))
            end_hour_dup = int(symbol_cfg.get("end_hour_server", 11))
            skip_friday_dup = bool(symbol_cfg.get("skip_friday", True))
            if (
                not symbol_cfg.get("enabled", True)
                or not is_london_killzone(
                    eval_dt, start_hour=start_hour_dup, end_hour=end_hour_dup
                )
                or not is_trading_day(eval_dt, skip_friday=skip_friday_dup)
            ):
                sym_state.reset_watch()
            elif sym_state.watch_state != 0 and sym_state.ref_sweep_time is not None:
                if (eval_dt - to_server_time(sym_state.ref_sweep_time)) > timedelta(hours=3):
                    sym_state.reset_watch()

            if sym_state.pending_order is not None:
                pending_dup = sym_state.pending_order
                created_dup = to_server_time(pending_dup["created_at_server"])
                time_cancel_reason: Optional[str] = None
                if (eval_dt - created_dup) >= timedelta(hours=4):
                    time_cancel_reason = CANCEL_C3_EXPIRED
                elif is_rollover_hour(eval_dt, rollover_hour=23):
                    time_cancel_reason = CANCEL_C4_ROLLOVER

                if time_cancel_reason is not None:
                    cancelled_dup = dict(pending_dup)
                    cancelled_dup["status"] = "CANCELLED"
                    cancelled_dup["cancelled_at_server"] = eval_iso
                    cancelled_dup["cancel_reason"] = time_cancel_reason
                    sym_state.pending_order = None
                    dup_events.append(
                        StrategyEvent(
                            event_type=EVENT_CANCEL_PENDING,
                            symbol=symbol,
                            broker_symbol=broker_symbol,
                            timestamp_server=eval_iso,
                            paper_mode=paper_mode,
                            direction=str(pending_dup["direction"]),
                            order=cancelled_dup,
                            reason=time_cancel_reason,
                        )
                    )

        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            skipped_duplicate_bar=True,
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=dup_events,
        )

    sym_state.mark_m15_bar_processed(bar1_iso)

    # 1. Daily Quota Reset at 00:00 Server Time
    sym_state.sync_daily_quota(eval_dt)

    events: list[StrategyEvent] = []

    # 2. Order & Trade Lifecycle Management (runs 24/5 regardless of Killzone)
    if sym_state.active_trade is not None:
        events.extend(
            _manage_active_trade(
                sym_state=sym_state,
                m15_bar1=m15_bar1,
                eval_server_iso=eval_iso,
                symbol=symbol,
                broker_symbol=broker_symbol,
                paper_mode=paper_mode,
            )
        )
    elif sym_state.pending_order is not None:
        events.extend(
            _manage_pending_order(
                sym_state=sym_state,
                m15_bar1=m15_bar1,
                eval_server_dt=eval_dt,
                symbol=symbol,
                broker_symbol=broker_symbol,
                paper_mode=paper_mode,
            )
        )

    # 3. STATE 0: Session, Day, Exclusivity & Daily Risk Gates
    if not symbol_cfg.get("enabled", True):
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="SYMBOL_DISABLED",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    start_hour = int(symbol_cfg.get("start_hour_server", 8))
    end_hour = int(symbol_cfg.get("end_hour_server", 11))
    skip_friday = bool(symbol_cfg.get("skip_friday", True))

    if not is_london_killzone(eval_dt, start_hour=start_hour, end_hour=end_hour):
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="OUTSIDE_LONDON_KILLZONE",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    if not is_trading_day(eval_dt, skip_friday=skip_friday):
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="NON_TRADING_DAY",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    if sym_state.has_open_or_pending():
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="EXCLUSIVITY_ACTIVE_OR_PENDING",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    max_daily_trades = int(
        symbol_cfg.get("max_daily_trades", global_cfg.get("max_daily_trades", 2))
    )
    max_daily_losses = int(
        symbol_cfg.get("max_daily_losses", global_cfg.get("max_daily_losses", 2))
    )
    if sym_state.daily_trades >= max_daily_trades:
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="MAX_DAILY_TRADES_REACHED",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )
    if sym_state.daily_losses >= max_daily_losses:
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="MAX_DAILY_LOSSES_REACHED",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    if len(h1) < 5 or len(m15) < 14:
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="INSUFFICIENT_CANDLE_HISTORY",
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    # 4. STATE 1: H1 Primary Structure + M15 Metadata Trend
    h1_struct = compute_structure_5bar(h1, lookback=130)
    m15_struct = compute_structure_5bar(m15, lookback=130)
    recent_h1_fh, recent_h1_fl = find_recent_h1_fractals(h1, min_p=3, max_p=28)
    atr_m15 = calc_atr_wilder(m15, period=14)

    if h1_struct.trend not in (1, -1) or h1_struct.mid50 is None:
        sym_state.reset_watch()
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            gate_blocked_reason="NO_CONFIRMED_H1_TREND",
            h1_trend=h1_struct.trend,
            m15_trend=m15_struct.trend,
            h1_mid50=h1_struct.mid50,
            atr_m15=atr_m15,
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    # 5. STATE 2: Context / Location Watch (H1Only — 4 Allowed Sources)
    fvg_pois, ob_pois = build_h1_poi_pool(
        h1_series=h1,
        h1_trend=h1_struct.trend,
        h1_mid50=h1_struct.mid50,
        max_scan=35,
        max_fvgs=4,
    )

    # 5A. Update existing watch lifecycle if armed
    if sym_state.watch_state != 0:
        if (
            sym_state.watch_state != h1_struct.trend
            or sym_state.watch_source not in ALLOWED_WATCH_SOURCES
            or sym_state.ref_sweep_price is None
            or sym_state.ref_sweep_time is None
        ):
            sym_state.reset_watch()
        else:
            ref_dt = to_server_time(sym_state.ref_sweep_time)
            if (eval_dt - ref_dt) > timedelta(hours=3):
                sym_state.reset_watch()
            elif (
                sym_state.watch_state == 1
                and sym_state.watch_invalid is not None
                and m15_bar1.close < sym_state.watch_invalid
            ):
                sym_state.reset_watch()
            elif (
                sym_state.watch_state == -1
                and sym_state.watch_invalid is not None
                and m15_bar1.close > sym_state.watch_invalid
            ):
                sym_state.reset_watch()
            else:
                # Deeper low (Buy) or higher high (Sell) updates ref_sweep_price/time
                if sym_state.watch_state == 1 and m15_bar1.low < sym_state.ref_sweep_price:
                    sym_state.ref_sweep_price = m15_bar1.low
                    sym_state.ref_sweep_time = eval_iso
                elif sym_state.watch_state == -1 and m15_bar1.high > sym_state.ref_sweep_price:
                    sym_state.ref_sweep_price = m15_bar1.high
                    sym_state.ref_sweep_time = eval_iso

    # 5B. Arm new watch from the 4 allowed H1Only sources if currently unarmed
    if sym_state.watch_state == 0:
        if h1_struct.trend == 1:
            armed = False
            for poi in fvg_pois:
                if m15_bar1.low <= poi.top and m15_bar1.close >= poi.bot:
                    sym_state.arm_watch(1, "H1_FVG", m15_bar1.low, eval_iso, poi.invalid)
                    armed = True
                    break
            if not armed:
                for poi in ob_pois:
                    if m15_bar1.low <= poi.top and m15_bar1.close >= poi.bot:
                        sym_state.arm_watch(1, "H1_OB", m15_bar1.low, eval_iso, poi.invalid)
                        armed = True
                        break
            if not armed and pdl is not None:
                if m15_bar1.low < pdl and m15_bar1.close >= pdl:
                    sym_state.arm_watch(1, "PD_Sweep", m15_bar1.low, eval_iso, None)
                    armed = True
            if not armed and recent_h1_fl is not None:
                if m15_bar1.low < recent_h1_fl and m15_bar1.close >= recent_h1_fl:
                    sym_state.arm_watch(1, "H1_Sweep", m15_bar1.low, eval_iso, None)
                    armed = True

        else:  # h1_struct.trend == -1
            armed = False
            for poi in fvg_pois:
                if m15_bar1.high >= poi.bot and m15_bar1.close <= poi.top:
                    sym_state.arm_watch(-1, "H1_FVG", m15_bar1.high, eval_iso, poi.invalid)
                    armed = True
                    break
            if not armed:
                for poi in ob_pois:
                    if m15_bar1.high >= poi.bot and m15_bar1.close <= poi.top:
                        sym_state.arm_watch(-1, "H1_OB", m15_bar1.high, eval_iso, poi.invalid)
                        armed = True
                        break
            if not armed and pdh is not None:
                if m15_bar1.high > pdh and m15_bar1.close <= pdh:
                    sym_state.arm_watch(-1, "PD_Sweep", m15_bar1.high, eval_iso, None)
                    armed = True
            if not armed and recent_h1_fh is not None:
                if m15_bar1.high > recent_h1_fh and m15_bar1.close <= recent_h1_fh:
                    sym_state.arm_watch(-1, "H1_Sweep", m15_bar1.high, eval_iso, None)
                    armed = True

    if sym_state.watch_state == 0 or sym_state.ref_sweep_price is None:
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            h1_trend=h1_struct.trend,
            m15_trend=m15_struct.trend,
            h1_mid50=h1_struct.mid50,
            atr_m15=atr_m15,
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    # 6. STATE 3: M15 Execution Trigger (Variant A)
    digits = int(symbol_cfg.get("digits", 2))
    trig = _check_state3_trigger(
        m15=m15,
        watch_dir=sym_state.watch_state,
        ref_sweep_price=sym_state.ref_sweep_price,
        atr=atr_m15,
        digits=digits,
    )
    if trig is None:
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            h1_trend=h1_struct.trend,
            m15_trend=m15_struct.trend,
            h1_mid50=h1_struct.mid50,
            atr_m15=atr_m15,
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    # 7. STATE 4: Entry, SL, TP & Safety Guards
    spread = (
        float(current_spread)
        if current_spread is not None
        else float(symbol_cfg.get("default_spread", 0.0))
    )
    buf = 1.2 * spread
    raw_entry = (trig["fvg_top"] + trig["fvg_bot"]) / 2.0
    bid = m15_bar1.close
    ask = bid + spread
    target_rr = float(symbol_cfg.get("target_rr", 4.0))

    watch_dir = sym_state.watch_state
    if watch_dir == 1:
        direction_str = "BUY"
        order_type_str = "BUY LIMIT"
        entry = normalize_price(raw_entry + buf, digits)
        sl = normalize_price(sym_state.ref_sweep_price - buf, digits)
        if entry <= sl:
            return EvaluationResult(
                symbol=symbol,
                evaluated_at_server=eval_iso,
                m15_bar_time_server=bar1_iso,
                guard_rejected_reason="INVALID_BUY_SL_GE_ENTRY",
                h1_trend=h1_struct.trend,
                m15_trend=m15_struct.trend,
                h1_mid50=h1_struct.mid50,
                atr_m15=atr_m15,
                watch_state_after=sym_state.watch_state,
                watch_source_after=sym_state.watch_source,
                events=events,
            )
        # Manual Gap Guard: BUY (ask - entry) >= 0.15 * atr
        if (ask - entry) < (0.15 * atr_m15 - 1e-9):
            return EvaluationResult(
                symbol=symbol,
                evaluated_at_server=eval_iso,
                m15_bar_time_server=bar1_iso,
                guard_rejected_reason="MANUAL_GAP_GUARD_FAILED",
                h1_trend=h1_struct.trend,
                m15_trend=m15_struct.trend,
                h1_mid50=h1_struct.mid50,
                atr_m15=atr_m15,
                watch_state_after=sym_state.watch_state,
                watch_source_after=sym_state.watch_source,
                events=events,
            )
        risk_dist = normalize_price(entry - sl, digits)
        tp = normalize_price(entry + target_rr * risk_dist, digits)
    else:
        direction_str = "SELL"
        order_type_str = "SELL LIMIT"
        entry = normalize_price(raw_entry - buf, digits)
        sl = normalize_price(sym_state.ref_sweep_price + buf, digits)
        if sl <= entry:
            return EvaluationResult(
                symbol=symbol,
                evaluated_at_server=eval_iso,
                m15_bar_time_server=bar1_iso,
                guard_rejected_reason="INVALID_SELL_SL_LE_ENTRY",
                h1_trend=h1_struct.trend,
                m15_trend=m15_struct.trend,
                h1_mid50=h1_struct.mid50,
                atr_m15=atr_m15,
                watch_state_after=sym_state.watch_state,
                watch_source_after=sym_state.watch_source,
                events=events,
            )
        # Manual Gap Guard: SELL (entry - bid) >= 0.15 * atr
        if (entry - bid) < (0.15 * atr_m15 - 1e-9):
            return EvaluationResult(
                symbol=symbol,
                evaluated_at_server=eval_iso,
                m15_bar_time_server=bar1_iso,
                guard_rejected_reason="MANUAL_GAP_GUARD_FAILED",
                h1_trend=h1_struct.trend,
                m15_trend=m15_struct.trend,
                h1_mid50=h1_struct.mid50,
                atr_m15=atr_m15,
                watch_state_after=sym_state.watch_state,
                watch_source_after=sym_state.watch_source,
                events=events,
            )
        risk_dist = normalize_price(sl - entry, digits)
        tp = normalize_price(entry - target_rr * risk_dist, digits)

    # SL Bounds: max(0.50 * atr, 5.0 * spread) <= risk_dist <= 3.50 * atr
    min_sl_dist = max(0.50 * atr_m15, 5.0 * spread)
    max_sl_dist = 3.50 * atr_m15
    if risk_dist <= 0 or risk_dist < (min_sl_dist - 1e-9) or risk_dist > (max_sl_dist + 1e-9):
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            guard_rejected_reason="SL_BOUNDS_REJECTED",
            h1_trend=h1_struct.trend,
            m15_trend=m15_struct.trend,
            h1_mid50=h1_struct.mid50,
            atr_m15=atr_m15,
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    # Fixed TP 4.0R (Bug-Free): require abs(tp - entry) / risk_dist >= target_rr - 0.01
    actual_rr = abs(tp - entry) / risk_dist
    if actual_rr < (target_rr - 0.01 - 1e-9):
        return EvaluationResult(
            symbol=symbol,
            evaluated_at_server=eval_iso,
            m15_bar_time_server=bar1_iso,
            guard_rejected_reason="TP_RR_VERIFICATION_FAILED",
            h1_trend=h1_struct.trend,
            m15_trend=m15_struct.trend,
            h1_mid50=h1_struct.mid50,
            atr_m15=atr_m15,
            watch_state_after=sym_state.watch_state,
            watch_source_after=sym_state.watch_source,
            events=events,
        )

    # Metadata Badges (Do NOT filter!)
    priority_pullback = bool(m15_struct.trend != 0 and m15_struct.trend != h1_struct.trend)
    ifvg_edge = bool(trig["ifvg_edge"])
    badges: list[str] = []
    if priority_pullback:
        badges.append("[PRIORITY PULLBACK]")
    if ifvg_edge:
        badges.append("[IFVG EDGE]")

    sizing = compute_position_sizing(
        risk_dist=risk_dist,
        global_cfg=global_cfg,
        symbol_cfg=symbol_cfg,
        actual_rr=round(actual_rr, 2),
    )

    watch_source_used = sym_state.watch_source
    ref_sweep_used = sym_state.ref_sweep_price

    pending_payload: dict[str, Any] = {
        "status": "PENDING",
        "tag": STRATEGY_TAG,
        "paper_mode": paper_mode,
        "symbol": symbol,
        "broker_symbol": broker_symbol,
        "direction": direction_str,
        "order_type": order_type_str,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "digits": digits,
        "risk_dist": risk_dist,
        "target_rr": target_rr,
        "actual_rr": round(actual_rr, 2),
        "lot_size": sizing["lot_size"],
        "planned_risk_usc": sizing["planned_risk_usc"],
        "planned_reward_usc": sizing["planned_reward_usc"],
        "risk_percent_actual": sizing["risk_percent_actual"],
        "account_currency": sizing["account_currency"],
        "atr_m15": round(atr_m15, digits + 2),
        "spread_used": spread,
        "watch_source": watch_source_used,
        "ref_sweep_price": ref_sweep_used,
        "h1_trend": h1_struct.trend,
        "m15_trend": m15_struct.trend,
        "struct_grade": h1_struct.grade,
        "trigger_type": trig["trigger_type"],
        "priority_pullback": priority_pullback,
        "ifvg_edge": ifvg_edge,
        "badges": badges,
        "mt5_comment": MT5_COMMENT,
        "news_guard": NEWS_GUARD_TEXT,
        "created_at_server": eval_iso,
        "created_bar_time": bar1_iso,
    }

    sym_state.pending_order = pending_payload
    sym_state.reset_watch()

    events.append(
        StrategyEvent(
            event_type=EVENT_NEW_PENDING,
            symbol=symbol,
            broker_symbol=broker_symbol,
            timestamp_server=eval_iso,
            paper_mode=paper_mode,
            direction=direction_str,
            order=dict(pending_payload),
            reason=f"{watch_source_used}:{trig['trigger_type']}",
        )
    )

    return EvaluationResult(
        symbol=symbol,
        evaluated_at_server=eval_iso,
        m15_bar_time_server=bar1_iso,
        h1_trend=h1_struct.trend,
        m15_trend=m15_struct.trend,
        h1_mid50=h1_struct.mid50,
        atr_m15=atr_m15,
        watch_state_after=sym_state.watch_state,
        watch_source_after=sym_state.watch_source,
        events=events,
    )


def evaluate_all_symbols(
    global_cfg: dict[str, Any],
    bot_state: BotState,
    market_bundles: dict[str, MarketDataBundle],
    eval_server_time: Optional[datetime] = None,
) -> list[EvaluationResult]:
    """Evaluate all enabled symbols independently from ``config/symbols.json``."""
    results: list[EvaluationResult] = []
    fallback_server_dt: Optional[datetime] = (
        (
            to_server_time(eval_server_time)
            if eval_server_time.tzname() != "ICM_SERVER"
            else eval_server_time
        )
        if eval_server_time is not None
        else None
    )

    for sym_cfg in global_cfg.get("symbols", []):
        symbol = str(sym_cfg["symbol"])
        sym_state = bot_state.get_symbol(symbol)
        if not sym_cfg.get("enabled", True):
            sym_state.reset_watch()
            continue
        bundle = market_bundles.get(symbol)
        if bundle is None:
            # Even when API fetch was skipped outside Killzone to save Twelve Data quota,
            # enforce 00:00 Server Time quota resets and State 0 outside-Killzone watch resets.
            ref_dt = fallback_server_dt or now_server_time()
            sym_state.sync_daily_quota(ref_dt)
            start_hour = int(sym_cfg.get("start_hour_server", 8))
            end_hour = int(sym_cfg.get("end_hour_server", 11))
            skip_friday = bool(sym_cfg.get("skip_friday", True))
            if not is_london_killzone(
                ref_dt, start_hour=start_hour, end_hour=end_hour
            ) or not is_trading_day(ref_dt, skip_friday=skip_friday):
                sym_state.reset_watch()
            continue
        res = evaluate_symbol(
            symbol_cfg=sym_cfg,
            global_cfg=global_cfg,
            sym_state=sym_state,
            h1=bundle.h1,
            m15=bundle.m15,
            pdh=bundle.pdh,
            pdl=bundle.pdl,
            eval_server_time=eval_server_time or bundle.fetched_at_server,
        )
        results.append(res)
    return results
