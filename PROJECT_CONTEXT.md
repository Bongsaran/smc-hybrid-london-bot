# PROJECT_CONTEXT.md — SMC Hybrid London (V4 H1-Core Signal Bot)

## 1. Project Overview & Operational Status
- **Strategy Name:** SMC Hybrid London (V4 H1-Core — H1Only Edition)
- **Execution Style:** 100% Mechanical Cloud Signal Bot -> Telegram Alerts -> Manual Limit Order Execution (Set-and-Forget, ZERO VPS cost).
- **Current Phase:** LIVE FORWARD TEST (30-Trade Trial)
  - **Capital Allocation:** Shared 3,000 USC Cent account with logical 1,500 USC sub-allocation for V4.
  - **Position Sizing:** Locked at fixed_lot_override = 0.01 lot per trade during the 30-trade forward test. Bot MUST still compute and display exact Planned_Risk_USC and R-Multiple values in alerts.
  - **Legacy Bot Separation:** Keep completely separate GitHub repo, state file, and Telegram message tag ([V4-LDN]) from the existing xau-signal-bot- legacy bot. Support paper_mode toggle in config (default false).
- **Target Infrastructure:** Python 3.11+, GitHub Actions (signal_bot.yml) triggered externally via cron-job.org (every 15 minutes right after M15 candle close, Mon-Thu active hours), stateless persistence via state/bot_state.json.
- **Multi-Symbol Architecture:** Core strategy engine MUST be 100% Asset-Agnostic and Config-Driven (config/symbols.json). Adding/removing instruments (e.g., GBPJPY, USOIL after backtesting) must only require editing symbols.json without modifying strategy logic.
- **Mobile Web Journal (docs/index.html):** Single-file static Thai mobile web journal deployable to GitHub Pages, dedicated 100% exclusively to the new Multi-Symbol EA / Signal Bot Suite and completely isolated from the legacy bot's web app (using dedicated `localStorage` key `smc_v4_journal_v1`). Organizes primary tabs dynamically by Symbol (`ภาพรวมพอร์ต` + per-symbol tabs starting with `XAUUSD` -> `V4_London`, plus `+ เพิ่มคู่เงิน` free-text symbol creation for any Forex, Metal, Oil, or CFD instrument with quick-pick presets like `GBPJPY`, `EURJPY`, `GBPUSD`, `EURUSD`, `XTIUSD`, configurable per-symbol default strategy, and USC multiplier per `0.01` lot, all editable/deletable later), displays per-symbol 30-trade Forward Test progress bars (filled trades only), measures performance primarily in R-Multiple paired with USC (`Total R`, `Expectancy`, `Win Rate`, `Profit Factor`, `Max Drawdown (R)`, `Max Consecutive Losses`, `Net Profit (USC)`, `Equity Curve (R)`), isolates `MISSED_ENTRY` and `CANCELED` into separate Execution stats, and supports Edit/Delete history plus JSON Backup (Export/Import) and CSV Export for Python analysis.

## 2. Verified Backtest Benchmark (Source of Truth)
MT5 Strategy Tester (SMC_Hybrid_V4_H1Core.mq5, Every tick based on real ticks, 5 years: 2022.01.03 - 2026.12.17, IC Markets XAUUSD.c, InpUseM15POI = false, InpSkipFriday = true):
- Signals / Filled: 106 signals -> 80 filled trades (75.5% fill rate, ~16 trades/year)
- Performance: 28 Wins / 52 Losses -> WR 35.0% (vs Random Walk 20.0%, p = 0.00126), +62.66R, Expectancy +0.78R/trade, PF 2.11, Max DD 8.85R, Longest Underwater 9.7 months.
- OOS vs IS: OOS (2022-2024) N=56, +20.07R, PF 1.45 | IS (2025-2026) N=24, +42.59R, PF 4.62.
- Manual Feasibility: Median Alert-to-Fill = 26 mins (>= 5m: 82%, PF 2.06; >= 15m: 69%, PF 2.51).
- Zero-Discrepancy Parity: Python logic MUST strictly match MQL5 V4 with zero lookahead (evaluate ONLY fully closed candles; always drop the currently forming bar index 0).

## 3. Exact Mechanical Strategy Rules (State Machine)

### Timezone & Server Time
- IC Markets MT5 Server Time = America/New_York + 7 hours year-round (00:00 Server = 17:00 New York).
- Convert all API candle timestamps to this exact Server Time before checking Session Hours, Day of Week, and Previous Day High/Low (PDH/PDL).

### STATE 0: Session, Day & Risk Gates
- London Killzone: 08:00 <= server_hour < 11 (08:00 - 10:59 Server Time).
- Skip Friday: True (Trade Monday - Thursday only).
- Exclusivity: Do NOT scan new setups on a symbol while a Pending Order or Active Trade is tracked on that symbol.
- Daily Limits (per symbol): max_daily_trades = 2, max_daily_losses = 2 (reset at 00:00 Server Time).
- Reset watch_state = 0 when outside London Killzone.

### STATE 1: H1 Primary Structure (5-Bar Fractal — Zero Lookahead)
- Scan closed H1 candles (lookback = 130 bars, oldest to newest closed bar i = startIdx - 1 down to 1):
  - When bar i closes, bar p = i + 2 becomes newly confirmed:
    - isFH: H[p] > H[p-1] and H[p] > H[p-2] and H[p] >= H[p+1] and H[p] >= H[p+2]
    - isFL: L[p] < L[p-1] and L[p] < L[p-2] and L[p] <= L[p+1] and L[p] <= L[p+2]
  - BOS / CHoCH (Body Close Only):
    - Bull (+1): hasConfirmedSH and Close[i] > extSH -> GradeA_SweepBOS if minLowInLeg < prevExtSL else GradeB_BOS; extSL = minLowInLeg.
    - Bear (-1): hasConfirmedSL and Close[i] < extSL -> GradeA_SweepBOS if maxHighInLeg > prevExtSH else GradeB_BOS; extSH = maxHighInLeg.
  - Equilibrium: mid50 = (rangeHi + rangeLo) / 2.0.
- Recent H1 Fractals: Scan closed H1 bars p = 3..28 for most recent confirmed recentH1FH and recentH1FL.
- Metadata Badge Only (Do NOT Filter): Compute M15 5-Bar Fractal trend; tag [PRIORITY PULLBACK] when m15_trend != h1_trend. H4 alignment is NOT required.

### STATE 2: Context / Location Watch (H1Only — 4 Allowed Sources)
Rebuild H1 POI pool every closed H1 bar (bars 1..35, max 4 FVG + paired OBs, mitigation check from i-1 down to 2):
1. H1_FVG: Unmitigated H1 FVG in H1 Discount (Buy: fTop <= h1_mid50) or Premium (Sell: fBot >= h1_mid50).
2. H1_OB: Unmitigated candle i+2 preceding the H1 FVG, in H1 Discount/Premium.
3. PD_Sweep: Closed m15[1] sweeps PDL (low < PDL and close >= PDL) for Buy, or PDH (high > PDH and close <= PDH) for Sell.
4. H1_Sweep: Closed m15[1] sweeps recentH1FL for Buy, or recentH1FH for Sell.
- Strictly Excluded: H4_FVG, Asian_Sweep, M15_FVG, M15_OB, LDN_Sweep.
- Watch Lifecycle: Track ref_sweep_price, ref_sweep_time, watch_source, watch_invalid. Update ref_sweep_price/time on deeper lows (Buy) or higher highs (Sell). Invalidate if POI watch_invalid is broken on close, or watch age > 3 hours.

### STATE 3: M15 Execution Trigger (Variant A)
Run when watch_state != 0 on every closed M15 bar (atr = ATR(14) on closed M15 bar 1):
- Locate swIdx (most recent bar in 1..20 touching ref_sweep_price), require swIdx >= 2.
- Trigger (OR):
  - CISD: Walk back from swIdx through consecutive bearish bars (Buy); cisdLvl = open of first bearish bar (fallback High[swIdx]); trigger if Close[1] > cisdLvl. Symmetric for Sell.
  - IFVG: Most recent opposing FVG in swIdx..28; trigger if Close[1] closes beyond it. Highlight [IFVG EDGE] when triggered by IFVG alone.
- Displacement FVG: Must find directional M15 FVG in bars 1..min(4, swIdx) with gap >= 0.25 * atr.

### STATE 4: Entry, SL, TP & Safety Guards
- Entry (ENTRY_FVG_50): Midpoint (fvgTop + fvgBot) / 2.0.
- Spread Buffer: buf = 1.2 * spread (fallback to default_spread in symbols.json).
  - BUY: entry = round(rawEntry + buf), sl = round(ref_sweep_price - buf)
  - SELL: entry = round(rawEntry - buf), sl = round(ref_sweep_price + buf)
- Manual Gap Guard: BUY (ask - entry) >= 0.15 * atr | SELL (entry - bid) >= 0.15 * atr.
- SL Bounds: risk_dist = abs(entry - sl); require max(0.50 * atr, 5.0 * spread) <= risk_dist <= 3.50 * atr.
- Fixed TP 4.0R (Bug-Free): tp = entry +/- 4.0 * risk_dist; require abs(tp - entry) / risk_dist >= 4.0 - 0.01.
- Management: Set-and-Forget (NO Break-Even, NO Partial TP).

### AUTO-CANCEL PENDING RULES (Send CANCEL PENDING Alert)
Check every closed M15 bar while PENDING:
- Fill Detection: If bar touches entry, move state to ACTIVE (stop Cancel alerts; track SL/TP hit).
- C1 (MissedBoat): Unfilled AND price reached entry +/- 2.5 * risk_dist or tp.
- C2 (InvalidSL): Unfilled AND closed M15 bar closed beyond sl.
- C3 (Expired): Unfilled >= 4 hours.
- C4 (Rollover): Server hour reaches 23:00.

## 4. US Red News Slippage Guardrail (Mandatory in Alerts)
- Backtest showed severe slippage (-3.27R on US CPI) happened when London trades remained open into US Red News at 15:30 Server (19:30/20:30 TH).
- Every NEW PENDING alert MUST include: "NEWS GUARD: Check USD Red News (19:30/20:30 TH). Close/reduce 30m prior if still open!" and reminder "MT5 Comment: V4".

## 5. Multi-Symbol Config Schema (config/symbols.json)
    {
      "paper_mode": false,
      "account_balance": 1500,
      "account_currency": "USC",
      "fixed_lot_override": 0.01,
      "risk_percent": 1.0,
      "symbols": [
        {
          "symbol": "XAUUSD",
          "broker_symbol": "XAUUSD.c",
          "data_symbol": "XAU/USD",
          "enabled": true,
          "digits": 2,
          "default_spread": 0.25,
          "usc_per_dollar_per_001_lot": 1.0,
          "start_hour_server": 8,
          "end_hour_server": 11,
          "skip_friday": true,
          "target_rr": 4.0
        }
      ]
    }

## 6. Mobile Web Journal Specification (docs/index.html)
- **Scope & Isolation:** Single-file static HTML/CSS/JS Thai mobile web app ready for GitHub Pages (no external build or runtime dependencies, Mobile-First layout optimized for iPhone/iPad without auto-zoom). Built 100% exclusively for the new Multi-Symbol EA / Signal Bot Suite and completely separated from the old bot's journal (zero legacy modes/tabs, isolated via dedicated `localStorage` key `smc_v4_journal_v1`).
- **Dynamic Multi-Symbol Navigation & Strategy Binding:**
  - Top primary tabs: `ภาพรวมพอร์ต` (Portfolio Overview) + dynamic per-symbol tabs (default `XAUUSD` bound to default strategy `V4_London`).
  - `+ เพิ่มคู่เงิน` button supports free-text symbol names (any Forex, Metal, Oil, etc. — never locked to a fixed symbol list) alongside quick-pick presets (`GBPJPY`, `EURJPY`, `GBPUSD`, `EURUSD`, `XTIUSD`, etc.), configurable per-symbol default strategy name, and USC multiplier per `0.01` lot. Symbols can be edited (including renaming, updating strategy/multiplier) or deleted later.
  - Recording a trade automatically tags the selected symbol's default strategy to keep the mobile form uncluttered, while allowing manual strategy override and strategy-based filtering as strategies evolve.
- **Forward Test Progress (30 Trades):** Per-symbol progress bar displayed prominently on the main screen counting ONLY filled trades (`WIN`, `LOSS`, `NEWS_CLOSE`) out of 30 (e.g., `XAUUSD: 0 / 30 ไม้ Filled`).
- **Core Metrics (Filled Trades Only — R-Multiple Primary + USC):**
  - `Total R`, `Expectancy (R/ไม้)`, `Win Rate (%)`, `Profit Factor`, `Max Drawdown (R)`, `แพ้ติดกันสูงสุด` (Max Consecutive Losses), `กำไรสุทธิ (USC)`, and `กราฟ Equity Curve (หน่วย R)`.
  - `MISSED_ENTRY` and `CANCELED` records are isolated strictly into separate Execution statistics (Total Signals, Fill Rate, Missed, Canceled) and NEVER divide filled-trade Win Rate or Expectancy.
- **15-Second Mobile Quick Entry & Portability:**
  - Fields: Date/Time, Symbol (auto-strategy badge), Direction (`BUY`/`SELL`), Context Source (`H1_FVG`, `H1_OB`, `PD_Sweep`, `H1_Sweep`, `อื่นๆ`), Trigger (`IFVG`, `CISD`, `BOTH`), Badges (`Priority Pullback`, `H1 Grade A`, `IFVG Edge`), `Entry`, `SL`, `TP`, `Lot` (default `0.01`), `Planned Risk (USC)` (auto-computed from SL distance as initial default, immediately editable/overridable manually for 100% accuracy on Cross pairs like `GBPJPY` whose pip value varies with exchange rates), Outcome (`WIN`, `LOSS`, `NEWS_CLOSE`, `MISSED_ENTRY`, `CANCELED`), `กำไร/ขาดทุนจริง (USC)` -> instant `Realized R = Net USC / Planned Risk USC`, optional Limit Fill Wait Time (minutes), and Notes.
  - Supports retroactive Edit/Delete, `Export JSON`, `Import JSON` (Merge or Replace across iPhone/iPad/Mac), and `Export CSV` (UTF-8 for Python analysis).
