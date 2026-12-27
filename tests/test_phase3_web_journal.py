"""Phase 3 Verification Suite — Mobile Web Journal (docs/index.html) & Spec Parity.

Covers:
1. PROJECT_CONTEXT.md spec verification (zero Legacy_H1, Multi-Symbol Suite isolation).
2. Static HTML5 / CSS / iOS Safari no-zoom (<16px) / single-file offline validation.
3. Real JavaScript execution (Apple WebKit JavaScriptCore `jsc` or `node`) of the
   exact `<script>` inside `docs/index.html`:
   - R-Multiple, Planned Risk (auto SL + manual Cross-pair override), Equity Curve SVG,
     Max Drawdown (R), Max Consecutive Losses, Win Rate, Expectancy, Profit Factor
   - Execution stats isolation (MISSED_ENTRY & CANCELED excluded from filled denominators)
   - Dynamic symbol management (free-text, presets, edit/rename, delete, filtering)
   - 30-trade Forward Test progress bars per symbol
   - Retroactive Edit/Delete, localStorage (`smc_v4_journal_v1`), JSON Export/Import
     (Merge & Replace), and CSV Export parsed directly in Python
   - End-to-end DOM UI controller simulation (`initApp()`)
"""

from __future__ import annotations

import csv
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
PROJECT_CONTEXT_PATH = ROOT_DIR / "PROJECT_CONTEXT.md"
INDEX_HTML_PATH = ROOT_DIR / "docs" / "index.html"

VOID_HTML_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


class _StrictHTMLAuditor(HTMLParser):
    """Strict HTML5 structural auditor tracking tag balance, IDs, labels, and external URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.has_doctype = False
        self.html_lang: str | None = None
        self.tag_stack: list[tuple[str, int]] = []
        self.structural_errors: list[str] = []
        self.ids: list[str] = []
        self.label_fors: list[str] = []
        self.aria_labelledbys: list[str] = []
        self.external_deps: list[str] = []
        self.meta_tags: list[dict[str, str]] = []
        self.preset_symbols: dict[str, dict[str, str]] = {}
        self.script_blocks: list[str] = []
        self.style_blocks: list[str] = []
        self._current_raw_tag: str | None = None
        self._raw_buffer: list[str] = []

    def handle_decl(self, decl: str) -> None:
        if decl.strip().lower() == "doctype html":
            self.has_doctype = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}

        if tag_l == "html":
            self.html_lang = attr_map.get("lang")
        if tag_l == "meta":
            self.meta_tags.append(attr_map)

        elem_id = attr_map.get("id")
        if elem_id:
            self.ids.append(elem_id)

        if tag_l == "label" and "for" in attr_map and attr_map["for"]:
            self.label_fors.append(attr_map["for"])

        if "aria-labelledby" in attr_map and attr_map["aria-labelledby"]:
            for target_id in attr_map["aria-labelledby"].split():
                self.aria_labelledbys.append(target_id)

        for url_attr in ("src", "href"):
            val = attr_map.get(url_attr, "").strip()
            if val.startswith(("http://", "https://", "//")):
                self.external_deps.append(f"<{tag_l} {url_attr}={val!r}>")

        if "data-preset-sym" in attr_map:
            sym = attr_map["data-preset-sym"]
            self.preset_symbols[sym] = {
                "digits": attr_map.get("data-preset-digits", ""),
                "mult": attr_map.get("data-preset-mult", ""),
            }

        if tag_l in ("script", "style"):
            self._current_raw_tag = tag_l
            self._raw_buffer = []

        if tag_l not in VOID_HTML_TAGS:
            line, _ = self.getpos()
            self.tag_stack.append((tag_l, line))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in VOID_HTML_TAGS:
            self.handle_starttag(tag, attrs)
        else:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._current_raw_tag is not None:
            self._raw_buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._current_raw_tag == tag_l:
            joined = "".join(self._raw_buffer)
            if tag_l == "script":
                self.script_blocks.append(joined)
            elif tag_l == "style":
                self.style_blocks.append(joined)
            self._current_raw_tag = None
            self._raw_buffer = []

        if tag_l in VOID_HTML_TAGS:
            return

        line, _ = self.getpos()
        if not self.tag_stack:
            self.structural_errors.append(f"Unexpected closing </{tag_l}> at line {line}")
            return

        top_tag, open_line = self.tag_stack.pop()
        if top_tag != tag_l:
            self.structural_errors.append(
                f"Mismatched tag: opened <{top_tag}> at line {open_line}, closed </{tag_l}> at line {line}"
            )


def _find_js_runtime() -> tuple[str, str]:
    """Discover an available JavaScript engine (`node` or macOS WebKit `jsc`)."""
    node_bin = shutil.which("node")
    if node_bin:
        return ("node", node_bin)

    jsc_candidates = [
        shutil.which("jsc"),
        "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc",
    ]
    for cand in jsc_candidates:
        if cand and Path(cand).is_file():
            return ("jsc", cand)

    pytest.fail("No JavaScript runtime (`node` or WebKit `jsc`) found to execute JS tests.")


def _extract_journal_script() -> str:
    auditor = _StrictHTMLAuditor()
    auditor.feed(INDEX_HTML_PATH.read_text(encoding="utf-8"))
    assert len(auditor.script_blocks) == 1, "Expected exactly 1 inline <script> block in docs/index.html"
    return auditor.script_blocks[0]


def _run_js_harness(test_body_js: str) -> dict[str, Any]:
    """Execute inline JS from docs/index.html alongside `test_body_js` and return parsed JSON output."""
    kind, binary = _find_js_runtime()
    journal_js = _extract_journal_script()

    wrapper = f"""
(function () {{
  "use strict";
  var __emit = (typeof console !== "undefined" && console && typeof console.log === "function")
    ? function (s) {{ console.log(s); }}
    : function (s) {{ print(s); }};

  function assert(cond, msg) {{
    if (!cond) {{
      throw new Error("Assertion failed: " + (msg || "expected truthy"));
    }}
  }}

  function assertEq(actual, expected, msg) {{
    var same = Object.is(actual, expected) || (actual === expected);
    if (!same) {{
      throw new Error(
        (msg ? msg + " — " : "") +
        "expected " + JSON.stringify(expected) + " but got " + JSON.stringify(actual)
      );
    }}
  }}

  function assertNear(actual, expected, tol, msg) {{
    var t = typeof tol === "number" ? tol : 1e-6;
    if (typeof actual !== "number" || !Number.isFinite(actual) || Math.abs(actual - expected) > t) {{
      throw new Error(
        (msg ? msg + " — " : "") +
        "expected ~" + expected + " (±" + t + ") but got " + JSON.stringify(actual)
      );
    }}
  }}

  function assertThrows(fn, substr, msg) {{
    var threw = false;
    var errMsg = "";
    try {{
      fn();
    }} catch (e) {{
      threw = true;
      errMsg = e && e.message ? String(e.message) : String(e);
    }}
    if (!threw) {{
      throw new Error((msg || "Expected error") + " — function did not throw");
    }}
    if (substr && errMsg.indexOf(substr) === -1) {{
      throw new Error(
        (msg || "Error mismatch") + " — expected substring " + JSON.stringify(substr) +
        " in " + JSON.stringify(errMsg)
      );
    }}
  }}

  {journal_js}

  var result = (function () {{
    {test_body_js}
  }})();

  __emit("__JS_RESULT_START__" + JSON.stringify({{ ok: true, data: result || null }}) + "__JS_RESULT_END__");
}})();
"""

    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(wrapper)
        temp_path = Path(tf.name)

    try:
        proc = subprocess.run(
            [binary, str(temp_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        temp_path.unlink(missing_ok=True)

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise AssertionError(
            f"JS runtime ({kind}) exited with code {proc.returncode}:\n{combined}"
        )

    match = re.search(r"__JS_RESULT_START__(.*)__JS_RESULT_END__", combined, flags=re.DOTALL)
    assert match is not None, f"Missing JS result marker in output:\n{combined}"
    payload = json.loads(match.group(1))
    assert payload.get("ok") is True
    return payload


# ============================================================================
# 1. SPEC & STATIC HTML / CSS / MOBILE AUDIT TESTS
# ============================================================================


def test_project_context_removes_legacy_h1_and_documents_multi_symbol_journal() -> None:
    content = PROJECT_CONTEXT_PATH.read_text(encoding="utf-8")
    assert "Legacy_H1" not in content
    assert "legacy_h1" not in content.lower()
    assert "smc_v4_journal_v1" in content
    assert "docs/index.html" in content
    for expected in (
        "ภาพรวมพอร์ต",
        "XAUUSD",
        "V4_London",
        "GBPJPY",
        "EURJPY",
        "GBPUSD",
        "EURUSD",
        "XTIUSD",
        "Total R",
        "Expectancy",
        "Win Rate",
        "Profit Factor",
        "Max Drawdown (R)",
        "Equity Curve",
        "Planned Risk (USC)",
        "MISSED_ENTRY",
        "CANCELED",
        "Export JSON",
        "Import JSON",
        "Export CSV",
    ):
        assert expected in content, f"Missing {expected!r} in PROJECT_CONTEXT.md"


def test_index_html_structure_offline_isolation_and_ios_no_zoom_rules() -> None:
    assert INDEX_HTML_PATH.is_file(), "docs/index.html must exist"
    raw_html = INDEX_HTML_PATH.read_text(encoding="utf-8")

    # 100% isolated from Legacy_H1
    assert "legacy_h1" not in raw_html.lower()
    assert "smc_v4_journal_v1" in raw_html

    auditor = _StrictHTMLAuditor()
    auditor.feed(raw_html)
    auditor.close()

    assert auditor.has_doctype, "Missing <!DOCTYPE html>"
    assert auditor.html_lang == "th", "Expected <html lang='th'>"
    assert not auditor.tag_stack, f"Unclosed HTML tags: {auditor.tag_stack}"
    assert not auditor.structural_errors, f"HTML structural errors: {auditor.structural_errors}"
    assert not auditor.external_deps, (
        f"Single-file GitHub Pages app must have zero external runtime deps, found: {auditor.external_deps}"
    )

    # Unique DOM IDs and valid label/aria targets
    seen_ids: set[str] = set()
    dup_ids: list[str] = []
    for elem_id in auditor.ids:
        if elem_id in seen_ids:
            dup_ids.append(elem_id)
        seen_ids.add(elem_id)
    assert not dup_ids, f"Duplicate HTML IDs found: {dup_ids}"

    for target in auditor.label_fors:
        assert target in seen_ids, f"<label for={target!r}> references non-existent ID"
    for target in auditor.aria_labelledbys:
        assert target in seen_ids, f"aria-labelledby={target!r} references non-existent ID"

    # Viewport meta check
    viewports = [m.get("content", "") for m in auditor.meta_tags if m.get("name") == "viewport"]
    assert len(viewports) == 1
    assert "width=device-width" in viewports[0]
    assert "initial-scale=1" in viewports[0]

    # Required quick-pick symbol presets from task spec
    for required_preset in ("GBPJPY", "EURJPY", "GBPUSD", "EURUSD", "XTIUSD"):
        assert required_preset in auditor.preset_symbols, f"Missing preset button for {required_preset}"
        assert float(auditor.preset_symbols[required_preset]["mult"]) > 0

    # iOS Safari no-zoom check: all input/select/textarea font-size declarations must be >= 16px
    css_text = "\n".join(auditor.style_blocks)
    assert re.search(
        r"input\s*,\s*select\s*,\s*textarea\s*,\s*button\s*\{[^}]*font-size\s*:\s*16px",
        css_text,
    ), "Base input/select/textarea rule must enforce font-size: 16px for iOS Safari"

    for ctrl_cls in (".input-ctrl", ".select-compact"):
        m = re.search(re.escape(ctrl_cls) + r"\s*\{([^}]*)\}", css_text)
        assert m is not None, f"Missing CSS class {ctrl_cls}"
        fs = re.search(r"font-size\s*:\s*([0-9.]+)px", m.group(1))
        assert fs is not None and float(fs.group(1)) >= 16.0, (
            f"{ctrl_cls} font-size must be >= 16px to prevent iPhone/iPad auto-zoom"
        )

    assert "color-scheme: dark" in css_text, "Dark UI must declare color-scheme: dark for iOS Safari native pickers"
    assert re.search(
        r'input\[type="datetime-local"\]\.input-ctrl\s*\{[^}]*-webkit-appearance\s*:\s*none',
        css_text,
    ), "datetime-local must set -webkit-appearance: none on WebKit"
    assert "@media (max-width: 560px)" in css_text, (
        "Date/Time + Symbol row must stack across all iPhone portrait viewports (up to 430-440px+)"
    )


# ============================================================================
# 2. JAVASCRIPT ENGINE DEEP VERIFICATION TESTS
# ============================================================================


def test_js_default_state_and_dynamic_symbol_lifecycle() -> None:
    res = _run_js_harness(
        """
        var E = globalThis.SMCV4Journal;
        assert(Boolean(E), "SMCV4Journal engine must be exported");
        assertEq(E.STORAGE_KEY, "smc_v4_journal_v1", "Dedicated storage key");

        var st = E.createDefaultState();
        assertEq(st.symbols.length, 1, "Starts with 1 symbol");
        assertEq(st.symbols[0].symbol, "XAUUSD", "Default symbol is XAUUSD");
        assertEq(st.symbols[0].defaultStrategy, "V4_London", "Default XAUUSD strategy");
        assertEq(st.symbols[0].targetTrades, 30, "Default 30-trade forward target");

        var initProg = E.computeForwardProgress(st, "XAUUSD");
        assertEq(initProg.label, "XAUUSD: 0 / 30 ไม้ Filled");
        assertEq(initProg.completed, false);

        // Cannot delete the last remaining symbol
        assertThrows(function () { E.removeSymbol(st, "XAUUSD"); }, "อย่างน้อย 1 คู่เงิน");

        // Reject invalid symbol codes & multipliers
        assertThrows(function () { E.addOrUpdateSymbol(st, { symbol: "" }); }, "รหัสคู่เงิน");
        assertThrows(function () { E.addOrUpdateSymbol(st, { symbol: "ALL" }); }, "รหัสคู่เงิน");
        assertThrows(function () { E.addOrUpdateSymbol(st, { symbol: "...---/" }); }, "รหัสคู่เงิน");
        assertThrows(function () { E.addOrUpdateSymbol(st, { symbol: "ABCDEFGHIJKLMNOPQRSTUVWXYZ123" }); }, "รหัสคู่เงิน");
        assertThrows(function () { E.addOrUpdateSymbol(st, { symbol: "GBPJPY", uscPerUnit001: 0 }); }, "มากกว่า 0");
        assertThrows(function () { E.addOrUpdateSymbol(st, { symbol: "GBPJPY", uscPerUnit001: -5 }); }, "มากกว่า 0");

        // Free-text add across Forex, Oil, Metals, Custom CFDs
        st = E.addOrUpdateSymbol(st, { symbol: " gbpjyp ", defaultStrategy: "V4_London", uscPerUnit001: 6.5, digits: 3 });
        st = E.addOrUpdateSymbol(st, { symbol: "xtiusd", defaultStrategy: "V4_NY_Oil", uscPerUnit001: 1.0, digits: 2 });
        st = E.addOrUpdateSymbol(st, { symbol: "EURJPY", defaultStrategy: "V4_London", uscPerUnit001: 6.5, digits: 3 });
        assertEq(st.symbols.length, 4);
        assertEq(E.getSymbolConfig(st, "GBPJYP").defaultStrategy, "V4_London");
        assertEq(E.getSymbolConfig(st, "XTIUSD").defaultStrategy, "V4_NY_Oil");

        // Log a trade on GBPJYP (typo symbol) then rename GBPJYP -> GBPJPY and update multiplier
        var added = E.upsertTrade(st, {
          timestamp: "2026-03-04T09:15",
          symbol: "GBPJYP",
          direction: "BUY",
          contextSource: "H1_FVG",
          trigger: "CISD",
          entry: 195.500,
          sl: 195.000,
          lot: 0.01,
          outcome: "WIN",
          netUsc: 13.00
        });
        st = added.state;
        assertEq(added.trade.strategy, "V4_London", "Auto-bound default strategy");
        assertEq(added.trade.plannedRiskUsc, 3.25, "0.500 * 6.5 = 3.25 USC");
        assertEq(added.trade.realizedR, 4.0);

        // Collision check when renaming to an existing symbol
        assertThrows(function () {
          E.addOrUpdateSymbol(st, { symbol: "XAUUSD", defaultStrategy: "V4_London", uscPerUnit001: 6.5 }, "GBPJYP");
        }, "มีคู่เงิน XAUUSD อยู่ในแอปแล้ว");

        // Valid rename GBPJYP -> GBPJPY migrates symbol tab and existing trades
        st = E.addOrUpdateSymbol(
          st,
          { symbol: "GBPJPY", defaultStrategy: "V4_London_Cross", uscPerUnit001: 6.6, digits: 3, targetTrades: 30 },
          "GBPJYP"
        );
        assertEq(E.getSymbolConfig(st, "GBPJYP"), null);
        assertEq(E.getSymbolConfig(st, "GBPJPY").uscPerUnit001, 6.6);
        assertEq(st.trades[0].symbol, "GBPJPY", "Trade migrated to renamed symbol");
        assertEq(st.trades[0].strategy, "V4_London", "Historical trade strategy preserved");

        // Delete symbol without trades succeeds directly
        st = E.removeSymbol(st, "EURJPY");
        assertEq(st.symbols.length, 3);
        assertThrows(function () { E.removeSymbol(st, "NONEXISTENT"); }, "ไม่พบคู่เงิน");

        // Delete symbol with trades throws by default, succeeds with { deleteTrades: true }
        assertThrows(function () { E.removeSymbol(st, "GBPJPY"); }, "มีประวัติการเทรด");
        st = E.removeSymbol(st, "GBPJPY", { deleteTrades: true });
        assertEq(st.symbols.length, 2);
        assertEq(st.trades.length, 0);

        return { remainingSymbols: st.symbols.map(function (s) { return s.symbol; }) };
        """
    )
    assert res["data"]["remainingSymbols"] == ["XAUUSD", "XTIUSD"]


def test_js_planned_risk_auto_and_manual_override_and_trade_validations() -> None:
    _run_js_harness(
        """
        var E = globalThis.SMCV4Journal;
        var st = E.createDefaultState();
        st = E.addOrUpdateSymbol(st, { symbol: "GBPJPY", defaultStrategy: "V4_London", uscPerUnit001: 6.5, digits: 3 });
        st = E.addOrUpdateSymbol(st, { symbol: "EURUSD", defaultStrategy: "V4_London", uscPerUnit001: 1000, digits: 5 });

        // 1. Auto Planned Risk from SL distance across symbols & lot sizes
        assertEq(E.calculatePlannedRiskUsc({ entry: 2650, sl: 2635, lot: 0.01, uscPerUnit001: 1.0 }), 15.00);
        assertEq(E.calculatePlannedRiskUsc({ entry: 2650, sl: 2635, lot: 0.03, uscPerUnit001: 1.0 }), 45.00);
        assertEq(E.calculatePlannedRiskUsc({ entry: 1.08500, sl: 1.08300, lot: 0.01, uscPerUnit001: 1000 }), 2.00);
        assertEq(E.calculatePlannedRiskUsc({ entry: 195.400, sl: 195.100, lot: 0.01, uscPerUnit001: 6.5 }), 1.95);
        assertEq(E.calculatePlannedRiskUsc({ entry: "", sl: 195.100, lot: 0.01, uscPerUnit001: 6.5 }), null);

        // 2. Manual Planned Risk override on GBPJPY Cross pair (live exchange rate pip value override)
        var crossRes = E.upsertTrade(st, {
          timestamp: "2026-03-05T08:30",
          symbol: "GBPJPY",
          direction: "SELL",
          contextSource: "PD_Sweep",
          trigger: "IFVG",
          badges: ["Priority Pullback", "IFVG Edge"],
          entry: 195.000,
          sl: 195.500,   // Auto would be 0.500 * 6.5 = 3.25 USC
          tp: 193.000,
          lot: 0.01,
          plannedRiskUsc: 3.42, // Manual exact MT5 risk override!
          outcome: "WIN",
          netUsc: 13.68,
          waitMinutes: 22,
          notes: "Cross pair exact risk override"
        });
        assertEq(crossRes.trade.plannedRiskUsc, 3.42, "Manual Planned Risk override must take precedence over auto SL");
        assertEq(crossRes.trade.realizedR, 4.0, "13.68 / 3.42 = 4.0000 R");

        // 3. Ultra-fast 15s entry without Entry/SL/TP prices (manual Planned Risk + Net USC only)
        var quickRes = E.upsertTrade(crossRes.state, {
          timestamp: "2026-03-06T09:00",
          symbol: "XAUUSD",
          direction: "BUY",
          contextSource: "อื่นๆ",
          trigger: "BOTH",
          badges: ["H1 Grade A"],
          plannedRiskUsc: 12.50,
          outcome: "LOSS",
          netUsc: -12.50
        });
        assertEq(quickRes.trade.realizedR, -1.0);
        assertEq(quickRes.trade.entry, null);

        // 4. NEWS_CLOSE supports profit, partial loss, AND exact 0.00 breakeven
        var newsZero = E.upsertTrade(quickRes.state, {
          timestamp: "2026-03-06T14:55",
          symbol: "XAUUSD",
          direction: "BUY",
          contextSource: "H1_OB",
          trigger: "CISD",
          plannedRiskUsc: 15.0,
          outcome: "NEWS_CLOSE",
          netUsc: 0
        });
        assertEq(newsZero.trade.realizedR, 0);

        // 5. Boundary & consistency errors
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-03-06T09:00", symbol: "XAUUSD", direction: "BUY", entry: 2650, sl: 2655, outcome: "WIN", netUsc: 20 });
        }, "SL ต้องต่ำกว่า Entry");
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-03-06T09:00", symbol: "XAUUSD", direction: "SELL", entry: 2650, sl: 2645, outcome: "WIN", netUsc: 20 });
        }, "SL ต้องสูงกว่า Entry");
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-03-06T09:00", symbol: "XAUUSD", direction: "BUY", entry: 2650, sl: 2640, tp: 2648, outcome: "WIN", netUsc: 20 });
        }, "TP ต้องสูงกว่า Entry");
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-03-06T09:00", symbol: "XAUUSD", direction: "BUY", plannedRiskUsc: 10, outcome: "WIN", netUsc: -5 });
        }, "WIN ต้องมีกำไรจริง > 0");
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-03-06T09:00", symbol: "XAUUSD", direction: "BUY", plannedRiskUsc: 10, outcome: "LOSS", netUsc: 5 });
        }, "LOSS ต้องมียอดขาดทุนติดลบ");
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-03-06T09:00", symbol: "XAUUSD", direction: "BUY", outcome: "WIN", netUsc: 20 });
        }, "ต้องระบุ Planned Risk");
        assertThrows(function () {
          E.upsertTrade(st, { timestamp: "2026-02-31T09:00", symbol: "XAUUSD", direction: "BUY", plannedRiskUsc: 10, outcome: "WIN", netUsc: 20 });
        }, "ปฏิทิน");
        """
    )


def test_js_metrics_equity_curve_execution_isolation_and_filters() -> None:
    _run_js_harness(
        """
        var E = globalThis.SMCV4Journal;
        var st = E.createDefaultState();
        st = E.addOrUpdateSymbol(st, { symbol: "GBPJPY", defaultStrategy: "V4_London", uscPerUnit001: 6.5, digits: 3 });

        // Empty state metrics & SVG
        var emptyM = E.computeMetrics([]);
        assertEq(emptyM.filledCount, 0);
        assertEq(emptyM.totalR, 0);
        assertEq(emptyM.expectancyR, 0);
        assertEq(emptyM.winRatePct, 0);
        assertEq(emptyM.profitFactor, null);
        assertEq(emptyM.profitFactorLabel, "—");
        assertEq(emptyM.maxDrawdownR, 0);
        assertEq(emptyM.maxConsecutiveLosses, 0);
        assert(E.buildEquitySvg(emptyM.equityCurve).indexOf("ยังไม่มีไม้ที่ Filled") !== -1, "Empty chart placeholder");

        // Insert trades OUT OF CHRONOLOGICAL ORDER + mix MISSED_ENTRY & CANCELED
        // Chronological sequence for XAUUSD filled trades:
        // T1 (03-02 08:30): WIN +4.00R (+40 USC, risk 10, wait 15m) -> cumR = +4.00, peak = +4.00, dd = 0
        // T2 (03-03 09:00): LOSS -1.00R (-10 USC, risk 10, wait 25m) -> cumR = +3.00, peak = +4.00, dd = 1.00, lossStreak = 1
        // T3 (03-04 08:45): LOSS -1.00R (-10 USC, risk 10, wait 35m) -> cumR = +2.00, peak = +4.00, dd = 2.00, lossStreak = 2
        // T4 (03-04 10:00): MISSED_ENTRY (must NOT break loss streak or count in filledCount!)
        // T5 (03-05 09:15): NEWS_CLOSE -0.50R (-5 USC, risk 10, wait 45m) -> cumR = +1.50, peak = +4.00, dd = 2.50, lossStreak = 3
        // T6 (03-05 10:30): CANCELED (must NOT count in filledCount!)
        // T7 (03-09 08:15): NEWS_CLOSE 0.00R (0 USC, risk 10) -> cumR = +1.50, peak = +4.00, dd = 2.50, lossStreak resets to 0
        // T8 (03-10 09:30): WIN +2.50R (+25 USC, risk 10) [strategy override: V4_Experimental] -> cumR = +4.00
        var records = [
          { timestamp: "2026-03-05T09:15", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "NEWS_CLOSE", netUsc: -5, waitMinutes: 45 },
          { timestamp: "2026-03-02T08:30", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "WIN", netUsc: 40, waitMinutes: 15 },
          { timestamp: "2026-03-04T10:00", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "MISSED_ENTRY", waitMinutes: 999 },
          { timestamp: "2026-03-04T08:45", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "LOSS", netUsc: -10, waitMinutes: 35 },
          { timestamp: "2026-03-10T09:30", symbol: "XAUUSD", strategy: "V4_Experimental", plannedRiskUsc: 10, outcome: "WIN", netUsc: 25 },
          { timestamp: "2026-03-03T09:00", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "LOSS", netUsc: -10, waitMinutes: 25 },
          { timestamp: "2026-03-05T10:30", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "CANCELED" },
          { timestamp: "2026-03-09T08:15", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "NEWS_CLOSE", netUsc: 0 },
          // GBPJPY trade (+4.00R, +20 USC)
          { timestamp: "2026-03-06T08:30", symbol: "GBPJPY", plannedRiskUsc: 5, outcome: "WIN", netUsc: 20, waitMinutes: 10 }
        ];

        for (var i = 0; i < records.length; i++) {
          st = E.upsertTrade(st, records[i]).state;
        }

        // Verify XAUUSD-only metrics
        var xauTrades = E.filterTrades(st.trades, { symbol: "XAUUSD", strategy: "ALL", outcomeFilter: "ALL" });
        var mx = E.computeMetrics(xauTrades);
        assertEq(mx.totalSignals, 8, "6 filled + 1 missed + 1 canceled");
        assertEq(mx.filledCount, 6, "Only WIN/LOSS/NEWS_CLOSE counted as filled");
        assertEq(mx.missedCount, 1);
        assertEq(mx.canceledCount, 1);
        assertEq(mx.fillRatePct, 75.0, "6 / 8 = 75.0%");

        assertEq(mx.winCount, 2, "2 positive-R trades");
        assertEq(mx.lossCount, 3, "2 LOSS + 1 negative NEWS_CLOSE");
        assertEq(mx.scratchCount, 1, "1 breakeven NEWS_CLOSE");
        assertEq(mx.newsCloseCount, 2);

        // Total R = +4.00 - 1.00 - 1.00 - 0.50 + 0.00 + 2.50 = +4.00 R
        assertEq(mx.totalR, 4.00);
        // Expectancy = 4.00 / 6 = 0.67 R
        assertEq(mx.expectancyR, 0.67);
        // Win Rate = 2 / 6 = 33.3% (MISSED & CANCELED strictly excluded!)
        assertEq(mx.winRatePct, 33.3);
        // Gross Profit = 6.50R, Gross Loss = 2.50R -> PF = 6.50 / 2.50 = 2.60
        assertEq(mx.grossProfitR, 6.50);
        assertEq(mx.grossLossR, 2.50);
        assertEq(mx.profitFactor, 2.60);
        assertEq(mx.profitFactorLabel, "2.60");
        // Max Drawdown from +4.00 peak down to +1.50 = 2.50 R
        assertEq(mx.peakR, 4.00);
        assertEq(mx.maxDrawdownR, 2.50);
        // Consecutive losses: T2 (-1R), T3 (-1R), [T4 MISSED ignored], T5 (-0.5R) = 3!
        assertEq(mx.maxConsecutiveLosses, 3);
        // Net USC = 40 - 10 - 10 - 5 + 0 + 25 = +40.00 USC
        assertEq(mx.netProfitUsc, 40.00);
        // Wait minutes on filled trades only: [15, 25, 35, 45] (999 on MISSED ignored!) -> avg 30.0, median 30.0
        assertEq(mx.avgWaitMinutes, 30.0);
        assertEq(mx.medianWaitMinutes, 30.0);

        // Equity Curve points: origin (0) + 6 filled trades = 7 points
        assertEq(mx.equityCurve.length, 7);
        var cumRs = mx.equityCurve.map(function (p) { return p.cumR; });
        assertEq(JSON.stringify(cumRs), JSON.stringify([0, 4, 3, 2, 1.5, 1.5, 4]));

        var svg = E.buildEquitySvg(mx.equityCurve);
        assert(svg.indexOf("<svg") !== -1 && svg.indexOf("<polyline") !== -1, "Valid SVG polyline rendered");
        assert(svg.indexOf("#6 ไม้") !== -1, "X-axis shows 6 filled trades");

        // Portfolio Overview (ALL symbols)
        var allM = E.computeMetrics(st.trades);
        assertEq(allM.filledCount, 7);
        assertEq(allM.totalR, 8.00);
        assertEq(allM.netProfitUsc, 60.00);

        // Strategy filter: V4_Experimental only
        var expTrades = E.filterTrades(st.trades, { symbol: "XAUUSD", strategy: "V4_Experimental" });
        var expM = E.computeMetrics(expTrades);
        assertEq(expM.filledCount, 1);
        assertEq(expM.totalR, 2.50);
        assertEq(expM.profitFactor, Infinity);
        assertEq(expM.profitFactorLabel, "∞");

        // Forward Test Progress Bars per symbol (only filled trades count toward 30!)
        var pXau = E.computeForwardProgress(st, "XAUUSD");
        assertEq(pXau.filledCount, 6);
        assertEq(pXau.progressPct, 20.0);
        assertEq(pXau.label, "XAUUSD: 6 / 30 ไม้ Filled");

        var pGbp = E.computeForwardProgress(st, "GBPJPY");
        assertEq(pGbp.filledCount, 1);
        assertEq(pGbp.label, "GBPJPY: 1 / 30 ไม้ Filled");
        """
    )


def test_js_edit_delete_storage_json_import_merge_replace_and_python_csv_roundtrip() -> None:
    res = _run_js_harness(
        """
        var E = globalThis.SMCV4Journal;

        // Mock localStorage verifying isolated key smc_v4_journal_v1
        var backing = { "legacy_bot_journal": "DO_NOT_TOUCH" };
        var mockStorage = {
          getItem: function (k) { return Object.prototype.hasOwnProperty.call(backing, k) ? backing[k] : null; },
          setItem: function (k, v) { backing[k] = String(v); }
        };

        var boot = E.loadStateFromStorage(mockStorage);
        assertEq(boot.warning, null);
        assert(Object.prototype.hasOwnProperty.call(backing, "smc_v4_journal_v1"), "Wrote smc_v4_journal_v1");
        assertEq(backing["legacy_bot_journal"], "DO_NOT_TOUCH", "Never touched other storage keys");

        var st = E.addOrUpdateSymbol(boot.state, { symbol: "XTIUSD", defaultStrategy: "V4_Oil", uscPerUnit001: 1.0, digits: 2 });
        var r1 = E.upsertTrade(st, {
          id: "tr_fixed_1",
          timestamp: "2026-03-11T08:15",
          symbol: "XAUUSD",
          direction: "BUY",
          contextSource: "H1_FVG",
          trigger: "CISD",
          badges: ["Priority Pullback", "H1 Grade A"],
          entry: 2650.00,
          sl: 2640.00,
          tp: 2690.00,
          lot: 0.01,
          outcome: "WIN",
          netUsc: 40.00,
          waitMinutes: 18,
          notes: "ไม้แรก ทดสอบภาษาไทย, มีลูกน้ำ และ \\"เครื่องหมายคำพูด\\""
        });
        st = r1.state;

        var r2 = E.upsertTrade(st, {
          id: "tr_fixed_2",
          timestamp: "2026-03-12T09:00",
          symbol: "XTIUSD",
          direction: "SELL",
          contextSource: "อื่นๆ",
          trigger: "IFVG",
          plannedRiskUsc: 8.00,
          outcome: "LOSS",
          netUsc: -8.00,
          notes: "=SUM(A1:A2)"
        });
        st = r2.state;

        var r3 = E.upsertTrade(st, {
          id: "tr_fixed_3",
          timestamp: "2026-03-12T10:00",
          symbol: "XAUUSD",
          direction: "BUY",
          contextSource: "H1_Sweep",
          trigger: "BOTH",
          plannedRiskUsc: 10.00,
          outcome: "CANCELED",
          notes: "C1 MissedBoat"
        });
        st = r3.state;

        // Retroactive edit on tr_fixed_1: change netUsc from 40 -> 35 (+3.5R)
        st = E.upsertTrade(st, {
          timestamp: "2026-03-11T08:15",
          symbol: "XAUUSD",
          direction: "BUY",
          contextSource: "H1_FVG",
          trigger: "CISD",
          badges: ["Priority Pullback"],
          entry: 2650.00,
          sl: 2640.00,
          tp: 2690.00,
          lot: 0.01,
          outcome: "WIN",
          netUsc: 35.00,
          waitMinutes: 18,
          notes: "แก้ไขย้อนหลัง, ทดสอบ CSV"
        }, "tr_fixed_1").state;
        assertEq(st.trades.length, 3);
        assertEq(st.trades[0].realizedR, 3.5);

        // Export JSON
        var exportedJson = E.serializeExportJson(st);

        // Delete tr_fixed_2 locally, add a new trade tr_local_4, then test Import Merge vs Replace
        var stModified = E.deleteTrade(st, "tr_fixed_2");
        assertEq(stModified.trades.length, 2);
        stModified = E.upsertTrade(stModified, {
          id: "tr_local_4",
          timestamp: "2026-03-13T08:45",
          symbol: "EURJPY",
          strategy: "V4_London",
          direction: "BUY",
          plannedRiskUsc: 5.0,
          outcome: "WIN",
          netUsc: 20.0
        }).state;

        // Merge import brings back tr_fixed_2 while keeping tr_local_4 (total 4 trades)
        var merged = E.parseAndImportJson(stModified, exportedJson, "merge");
        assertEq(merged.trades.length, 4);

        // Replace import restores exact 3 trades from backup
        var replaced = E.parseAndImportJson(stModified, exportedJson, "replace");
        assertEq(replaced.trades.length, 3);

        // Duplicate IDs in malformed external JSON are automatically deduplicated
        var dupPayload = JSON.stringify({
          symbols: [{ symbol: "XAUUSD", defaultStrategy: "V4_London" }],
          trades: [
            { id: "dup_1", timestamp: "2026-03-01T08:00", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "WIN", netUsc: 10 },
            { id: "dup_1", timestamp: "2026-03-02T08:00", symbol: "XAUUSD", plannedRiskUsc: 10, outcome: "LOSS", netUsc: -10 }
          ]
        });
        var deduped = E.parseAndImportJson(st, dupPayload, "replace");
        assertEq(deduped.trades.length, 2);
        assert(deduped.trades[0].id !== deduped.trades[1].id, "Duplicate trade IDs must be made unique");

        // Corrupted localStorage falls back gracefully with warning
        backing["smc_v4_journal_v1"] = "{broken_json";
        var brokenLoad = E.loadStateFromStorage(mockStorage);
        assert(Boolean(brokenLoad.warning), "Corrupted storage emits warning");
        assertEq(brokenLoad.state.symbols[0].symbol, "XAUUSD");

        var csvText = E.serializeExportCsv(replaced.trades);
        return { csvText: csvText, metrics: E.computeMetrics(replaced.trades) };
        """
    )

    # Parse exported CSV directly in Python (verifies "Export CSV สำหรับวิเคราะห์ใน Python")
    csv_text: str = res["data"]["csvText"]
    js_metrics: dict[str, Any] = res["data"]["metrics"]

    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 3
    assert [r["id"] for r in rows] == ["tr_fixed_1", "tr_fixed_2", "tr_fixed_3"]
    assert rows[0]["symbol"] == "XAUUSD"
    assert rows[0]["strategy"] == "V4_London"
    assert rows[0]["is_filled"] == "true"
    assert float(rows[0]["realized_r"]) == pytest.approx(3.5)
    assert rows[0]["notes"] == "แก้ไขย้อนหลัง, ทดสอบ CSV"

    # CSV formula injection guard on `=SUM(A1:A2)` while keeping negative numbers `-8` intact
    assert rows[1]["context_source"] == "อื่นๆ"
    assert float(rows[1]["net_usc"]) == pytest.approx(-8.0)
    assert float(rows[1]["realized_r"]) == pytest.approx(-1.0)
    assert rows[1]["notes"].startswith("'=")

    # CANCELED row has is_filled == false and empty realized_r
    assert rows[2]["outcome"] == "CANCELED"
    assert rows[2]["is_filled"] == "false"
    assert rows[2]["realized_r"] == ""

    filled_rows = [r for r in rows if r["is_filled"] == "true"]
    py_total_r = sum(float(r["realized_r"]) for r in filled_rows)
    py_net_usc = sum(float(r["net_usc"]) for r in filled_rows)
    assert py_total_r == pytest.approx(js_metrics["totalR"])
    assert py_net_usc == pytest.approx(js_metrics["netProfitUsc"])


# ============================================================================
# 3. END-TO-END DOM UI CONTROLLER SIMULATION (`initApp()`)
# ============================================================================


def test_js_dom_controller_end_to_end_mobile_workflow() -> None:
    """Boot the actual browser UI controller in JS against a DOM harness built from docs/index.html."""
    raw_html = INDEX_HTML_PATH.read_text(encoding="utf-8")
    auditor = _StrictHTMLAuditor()
    auditor.feed(raw_html)
    html_ids_json = json.dumps(auditor.ids)
    presets_json = json.dumps(auditor.preset_symbols)

    _run_js_harness(
        f"""
        // Build a lightweight DOM harness covering every element ID & interactive pill/preset in docs/index.html
        var KNOWN_IDS = {html_ids_json};
        var PRESETS = {presets_json};

        function makeClassList(el) {{
          var set = {{}};
          return {{
            add: function (c) {{ set[c] = true; }},
            remove: function (c) {{ delete set[c]; }},
            contains: function (c) {{ return Boolean(set[c]); }},
            toggle: function (c, force) {{
              var next = force === undefined ? !set[c] : Boolean(force);
              if (next) set[c] = true;
              else delete set[c];
              return next;
            }}
          }};
        }}

        var elementsById = {{}};
        var queryRegistry = [];

        function createEl(tag, id, attrs) {{
          var listeners = {{}};
          var attrStore = attrs ? Object.assign({{}}, attrs) : {{}};
          var el = {{
            tagName: String(tag || "DIV").toUpperCase(),
            id: id || "",
            value: "",
            textContent: "",
            _innerHTML: "",
            disabled: false,
            className: "",
            style: {{}},
            files: [],
            parentElement: null,
            children: [],
            classList: null,
            getAttribute: function (k) {{ return Object.prototype.hasOwnProperty.call(attrStore, k) ? attrStore[k] : null; }},
            setAttribute: function (k, v) {{ attrStore[k] = String(v); }},
            addEventListener: function (type, fn) {{
              if (!listeners[type]) listeners[type] = [];
              listeners[type].push(fn);
            }},
            dispatch: function (type, extra) {{
              var ev = Object.assign({{
                type: type,
                target: el,
                preventDefault: function () {{ ev.defaultPrevented = true; }}
              }}, extra || {{}});
              var fns = listeners[type] || [];
              for (var i = 0; i < fns.length; i++) fns[i](ev);
              return ev;
            }},
            closest: function (selector) {{
              var cur = el;
              while (cur) {{
                if (matchesSelector(cur, selector)) return cur;
                cur = cur.parentElement;
              }}
              return null;
            }},
            focus: function () {{}},
            click: function () {{ el.dispatch("click"); }},
            scrollIntoView: function () {{}}
          }};
          el.classList = makeClassList(el);
          Object.defineProperty(el, "innerHTML", {{
            get: function () {{ return el._innerHTML; }},
            set: function (v) {{ el._innerHTML = String(v == null ? "" : v); }}
          }});
          if (id) elementsById[id] = el;
          queryRegistry.push(el);
          return el;
        }}

        function matchesSelector(el, sel) {{
          if (!el) return false;
          if (sel.charAt(0) === "#") return el.id === sel.slice(1);
          var attrMatch = /^\\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\\]$/.exec(sel);
          if (attrMatch) {{
            var val = el.getAttribute(attrMatch[1]);
            if (val === null) return false;
            return attrMatch[2] === undefined ? true : val === attrMatch[2];
          }}
          return false;
        }}

        for (var i = 0; i < KNOWN_IDS.length; i++) {{
          createEl("DIV", KNOWN_IDS[i]);
        }}

        // Set initial defaults matching HTML markup
        elementsById["f-lot"].value = "0.01";
        elementsById["sym-strategy"].value = "V4_London";
        elementsById["sym-mult"].value = "1.0";
        elementsById["sym-digits"].value = "2";
        elementsById["sym-target"].value = "30";
        elementsById["sym-edit-mode"].value = "add";

        function addChild(parentId, tag, attrs) {{
          var parent = elementsById[parentId];
          var child = createEl(tag, attrs && attrs.id ? attrs.id : "", attrs);
          child.parentElement = parent;
          parent.children.push(child);
          return child;
        }}

        // Populate pill buttons inside their exact groups
        var dirBtns = {{
          BUY: addChild("direction-group", "BUTTON", {{ "data-direction": "BUY" }}),
          SELL: addChild("direction-group", "BUTTON", {{ "data-direction": "SELL" }})
        }};
        var ctxBtns = {{}};
        ["H1_FVG", "H1_OB", "PD_Sweep", "H1_Sweep", "อื่นๆ"].forEach(function (c) {{
          ctxBtns[c] = addChild("context-group", "BUTTON", {{ "data-context": c }});
        }});
        var trigBtns = {{}};
        ["IFVG", "CISD", "BOTH"].forEach(function (tr) {{
          trigBtns[tr] = addChild("trigger-group", "BUTTON", {{ "data-trigger": tr }});
        }});
        var badgeBtns = {{}};
        ["Priority Pullback", "H1 Grade A", "IFVG Edge"].forEach(function (b) {{
          badgeBtns[b] = addChild("badge-group", "BUTTON", {{ "data-badge": b }});
        }});
        var outBtns = {{}};
        ["WIN", "LOSS", "NEWS_CLOSE"].forEach(function (o) {{
          outBtns[o] = addChild("outcome-filled-group", "BUTTON", {{ "data-outcome": o }});
        }});
        ["MISSED_ENTRY", "CANCELED"].forEach(function (o) {{
          outBtns[o] = addChild("outcome-exec-group", "BUTTON", {{ "data-outcome": o }});
        }});
        var presetBtns = {{}};
        Object.keys(PRESETS).forEach(function (sym) {{
          presetBtns[sym] = addChild("symbol-preset-chips", "BUTTON", {{
            "data-preset-sym": sym,
            "data-preset-digits": PRESETS[sym].digits,
            "data-preset-mult": PRESETS[sym].mult
          }});
        }});

        var storeData = {{}};
        globalThis.localStorage = {{
          getItem: function (k) {{ return Object.prototype.hasOwnProperty.call(storeData, k) ? storeData[k] : null; }},
          setItem: function (k, v) {{ storeData[k] = String(v); }}
        }};

        globalThis.document = {{
          readyState: "complete",
          body: createEl("BODY", ""),
          getElementById: function (id) {{
            if (!elementsById[id]) {{
              throw new Error("UI controller requested unknown DOM id: " + id);
            }}
            return elementsById[id];
          }},
          createElement: function (tag) {{ return createEl(tag, ""); }},
          querySelectorAll: function (selector) {{
            var parts = selector.trim().split(/\\s+/);
            if (parts.length === 2 && parts[0].charAt(0) === "#") {{
              var group = elementsById[parts[0].slice(1)];
              return (group ? group.children : []).filter(function (ch) {{ return matchesSelector(ch, parts[1]); }});
            }}
            return queryRegistry.filter(function (el) {{ return matchesSelector(el, selector); }});
          }}
        }};
        globalThis.document.body.appendChild = function () {{}};
        globalThis.document.body.removeChild = function () {{}};

        // Re-run inline script now that `document` and `localStorage` exist!
        """
        + _extract_journal_script()
        + """
        // 1. Verify initial render: XAUUSD 0 / 30 ไม้ Filled
        assert(elementsById["forward-progress-list"].innerHTML.indexOf("XAUUSD: 0 / 30 ไม้ Filled") !== -1);
        assertEq(elementsById["f-strategy-badge"].textContent, "V4_London");

        // 2. Open "+ เพิ่มคู่เงิน" modal -> tap GBPJPY preset -> verify fields populate -> submit
        elementsById["btn-form-add-symbol"].click();
        assert(elementsById["symbol-modal"].classList.contains("open"), "Symbol modal opened");
        elementsById["symbol-preset-chips"].dispatch("click", { target: presetBtns["GBPJPY"] });
        assertEq(elementsById["sym-code"].value, "GBPJPY");
        assertEq(elementsById["sym-digits"].value, "3");
        assertEq(elementsById["sym-mult"].value, "6.5");
        elementsById["sym-strategy"].value = "V4_London";
        elementsById["symbol-form"].dispatch("submit");
        assert(!elementsById["symbol-modal"].classList.contains("open"), "Symbol modal closed after add");
        assertEq(elementsById["f-symbol"].value, "GBPJPY", "Form switched to newly added GBPJPY");

        // 3. Test Auto Planned Risk on Entry/SL input AND clearing SL clears stale auto risk!
        elementsById["f-entry"].value = "195.500";
        elementsById["f-entry"].dispatch("input");
        elementsById["f-sl"].value = "195.000";
        elementsById["f-sl"].dispatch("input");
        assertEq(elementsById["f-planned-risk"].value, "3.25", "Auto Planned Risk = 0.500 * 6.5 = 3.25");

        // Clear SL -> auto Planned Risk must clear (regression test for stale risk fix!)
        elementsById["f-sl"].value = "";
        elementsById["f-sl"].dispatch("input");
        assertEq(elementsById["f-planned-risk"].value, "", "Auto Planned Risk cleared when SL cleared");

        // Re-enter SL, tap 4R TP button, then override Planned Risk manually to 3.40 USC
        elementsById["f-sl"].value = "195.000";
        elementsById["f-sl"].dispatch("input");
        elementsById["btn-calc-4r"].click();
        assertEq(elementsById["f-tp"].value, "197.500", "4R BUY TP computed to 3 digits");

        elementsById["f-planned-risk"].value = "3.40";
        elementsById["f-planned-risk"].dispatch("input");
        elementsById["f-net-usc"].value = "13.60";
        elementsById["f-net-usc"].dispatch("input");
        assertEq(elementsById["f-realized-r-preview"].textContent, "+4.00 R", "Instant Realized R preview from manual risk");

        // Select badges & trigger & submit trade
        elementsById["trigger-group"].dispatch("click", { target: trigBtns["IFVG"] });
        elementsById["badge-group"].dispatch("click", { target: badgeBtns["Priority Pullback"] });
        elementsById["trade-form"].dispatch("submit");

        assertEq(elementsById["stat-total-r"].textContent, "+4.00 R");
        assertEq(elementsById["stat-net-usc"].textContent, "+13.60 USC");
        assert(elementsById["forward-progress-list"].innerHTML.indexOf("GBPJPY: 1 / 30 ไม้ Filled") !== -1);

        // 4. Log a MISSED_ENTRY on GBPJPY -> verify net-usc disables and Win Rate stays 100.0%!
        elementsById["outcome-exec-group"].dispatch("click", { target: outBtns["MISSED_ENTRY"] });
        assertEq(elementsById["f-net-usc"].disabled, true);
        assertEq(elementsById["f-realized-r-preview"].textContent, "ไม่นับ R");
        elementsById["trade-form"].dispatch("submit");

        assertEq(elementsById["stat-winrate"].textContent, "100.0%", "MISSED_ENTRY excluded from Win Rate");
        assertEq(elementsById["exec-total"].textContent, "2");
        assertEq(elementsById["exec-missed"].textContent, "1");
        assert(elementsById["forward-progress-list"].innerHTML.indexOf("GBPJPY: 1 / 30 ไม้ Filled") !== -1);

        // 5. Edit & Delete GBPJPY via "ตั้งค่าคู่เงิน" + confirmation modal
        elementsById["btn-form-edit-symbol"].click();
        assert(elementsById["symbol-modal"].classList.contains("open"));
        assert(!elementsById["btn-delete-symbol"].classList.contains("hidden"), "Delete button visible even when symbol has trades");
        elementsById["btn-delete-symbol"].click();
        assert(elementsById["delete-symbol-modal"].classList.contains("open"), "Delete confirmation modal opened");
        assert(elementsById["delete-symbol-modal-desc"].textContent.indexOf("2 รายการ") !== -1);
        elementsById["btn-confirm-delete-symbol"].click();

        var persisted = JSON.parse(storeData["smc_v4_journal_v1"]);
        assertEq(persisted.symbols.length, 1);
        assertEq(persisted.symbols[0].symbol, "XAUUSD");
        assertEq(persisted.trades.length, 0);

        // 6. Retroactive Edit on auto-SL trade recalculates Planned Risk when SL changes,
        //    whereas manual risk override trade preserves manual Planned Risk!
        elementsById["f-entry"].value = "2650.00";
        elementsById["f-entry"].dispatch("input");
        elementsById["f-sl"].value = "2640.00";
        elementsById["f-sl"].dispatch("input");
        assertEq(elementsById["f-planned-risk"].value, "10.00");
        elementsById["f-net-usc"].value = "40.00";
        elementsById["f-net-usc"].dispatch("input");
        elementsById["trade-form"].dispatch("submit");

        var stAfterAuto = JSON.parse(storeData["smc_v4_journal_v1"]);
        var autoTradeId = stAfterAuto.trades[0].id;
        var editAutoBtn = createEl("BUTTON", "", { "data-action": "edit", "data-id": autoTradeId });
        editAutoBtn.parentElement = elementsById["history-list"];
        elementsById["history-list"].dispatch("click", { target: editAutoBtn });

        elementsById["f-sl"].value = "2630.00";
        elementsById["f-sl"].dispatch("input");
        assertEq(elementsById["f-planned-risk"].value, "20.00", "Editing SL on auto-risk trade updates Planned Risk");
        assertEq(elementsById["f-realized-r-preview"].textContent, "+2.00 R");
        elementsById["trade-form"].dispatch("submit");
        assertEq(JSON.parse(storeData["smc_v4_journal_v1"]).trades[0].realizedR, 2.0);

        // 7. Top-to-bottom iPhone LOSS entry flow: tap LOSS first, then type positive 15.00 -> live -R & auto-negated submit
        elementsById["f-planned-risk"].value = "10.00";
        elementsById["f-planned-risk"].dispatch("input");
        elementsById["outcome-filled-group"].dispatch("click", { target: outBtns["LOSS"] });
        elementsById["f-net-usc"].value = "15";
        elementsById["f-net-usc"].dispatch("input");
        assertEq(elementsById["f-realized-r-preview"].textContent, "-1.50 R", "LOSS preview shows negative R immediately");
        elementsById["trade-form"].dispatch("submit");
        var stAfterLoss = JSON.parse(storeData["smc_v4_journal_v1"]);
        assertEq(stAfterLoss.trades[1].netUsc, -15.0, "LOSS positive mobile input saved as negative USC");
        assertEq(stAfterLoss.trades[1].realizedR, -1.5);

        // 8. Preset chips +4R (TP) and -1R (SL) switch outcome out of NEWS_CLOSE
        elementsById["f-planned-risk"].value = "10.00";
        elementsById["f-planned-risk"].dispatch("input");
        elementsById["btn-preset-be"].click();
        assert(outBtns["NEWS_CLOSE"].classList.contains("active"));
        elementsById["btn-preset-tp"].click();
        assert(outBtns["WIN"].classList.contains("active"), "+4R (TP) switches outcome back to WIN");
        assert(!outBtns["NEWS_CLOSE"].classList.contains("active"));
        elementsById["btn-preset-sl"].click();
        assert(outBtns["LOSS"].classList.contains("active"), "-1R (SL) switches outcome to LOSS");
        elementsById["btn-reset-form"].click();

        // 9. Deleting sole trade of an active strategy filter keeps top tab counts in sync with progress bar
        elementsById["btn-toggle-strategy-edit"].click();
        elementsById["f-strategy"].value = "V4_TempStrat";
        elementsById["f-strategy"].dispatch("input");
        elementsById["f-planned-risk"].value = "10.00";
        elementsById["f-planned-risk"].dispatch("input");
        elementsById["f-net-usc"].value = "10.00";
        elementsById["f-net-usc"].dispatch("input");
        elementsById["trade-form"].dispatch("submit");

        var stWithTemp = JSON.parse(storeData["smc_v4_journal_v1"]);
        var tempTradeId = stWithTemp.trades[2].id;
        elementsById["filter-strategy"].value = "V4_TempStrat";
        elementsById["filter-strategy"].dispatch("change");

        var delTempBtn = createEl("BUTTON", "", { "data-action": "delete", "data-id": tempTradeId });
        delTempBtn.parentElement = elementsById["history-list"];
        elementsById["history-list"].dispatch("click", { target: delTempBtn });
        // Test backdrop tap clears pendingDeleteId first
        elementsById["delete-modal"].dispatch("click", { target: elementsById["delete-modal"] });
        elementsById["btn-confirm-delete"].click();
        assertEq(JSON.parse(storeData["smc_v4_journal_v1"]).trades.length, 3, "Backdrop dismiss cleared pendingDeleteId");

        // Now actually confirm deletion of filtered strategy trade
        elementsById["history-list"].dispatch("click", { target: delTempBtn });
        elementsById["btn-confirm-delete"].click();
        assert(elementsById["symbol-tabs"].innerHTML.indexOf("2/30") !== -1, "Top XAUUSD tab count synced to 2/30");
        assert(elementsById["forward-progress-list"].innerHTML.indexOf("XAUUSD: 2 / 30 ไม้ Filled") !== -1);

        // 10. Symbol modal validates digits (0..8) & targetTrades (>=1), and editing inactive symbol preserves form draft
        elementsById["btn-form-add-symbol"].click();
        elementsById["symbol-preset-chips"].dispatch("click", { target: presetBtns["EURUSD"] });
        elementsById["sym-digits"].value = "99";
        elementsById["symbol-form"].dispatch("submit");
        assert(elementsById["symbol-modal"].classList.contains("open"), "Invalid digits rejected");
        assert(elementsById["sym-form-error"].textContent.indexOf("Digits") !== -1);
        elementsById["sym-digits"].value = "5";
        elementsById["sym-target"].value = "0";
        elementsById["symbol-form"].dispatch("submit");
        assert(elementsById["symbol-modal"].classList.contains("open"), "Invalid targetTrades rejected");
        elementsById["sym-target"].value = "30";
        elementsById["symbol-form"].dispatch("submit");
        assert(!elementsById["symbol-modal"].classList.contains("open"));

        // Switch active tab to XAUUSD while drafting EURUSD in form, then edit XAUUSD target -> form stays EURUSD!
        var xauTabBtn = createEl("BUTTON", "", { "data-tab-sym": "XAUUSD" });
        xauTabBtn.parentElement = elementsById["symbol-tabs"];
        elementsById["symbol-tabs"].dispatch("click", { target: xauTabBtn });
        elementsById["f-symbol"].value = "EURUSD";
        elementsById["f-symbol"].dispatch("change");
        elementsById["f-entry"].value = "1.08500";
        elementsById["f-entry"].dispatch("input");
        elementsById["f-sl"].value = "1.08300";
        elementsById["f-sl"].dispatch("input");
        assertEq(elementsById["f-planned-risk"].value, "2.00");

        var editActiveSymBtn = createEl("BUTTON", "btn-edit-active-symbol", {});
        editActiveSymBtn.parentElement = elementsById["symbol-meta-info"];
        elementsById["symbol-meta-info"].dispatch("click", { target: editActiveSymBtn });
        elementsById["sym-target"].value = "40";
        elementsById["symbol-form"].dispatch("submit");
        assertEq(elementsById["f-symbol"].value, "EURUSD", "Drafting EURUSD preserved when editing XAUUSD settings");
        assertEq(elementsById["f-planned-risk"].value, "2.00", "EURUSD auto Planned Risk preserved");
        """
    )


def test_js_8digit_asset_roundtrip_zero_risk_guard_svg_labels_and_csv_security() -> None:
    """Regression tests for 8-digit price precision, explicit 0 Planned Risk, SVG +-0.0R, and CSV injection."""
    _run_js_harness(
        """
        var E = globalThis.SMCV4Journal;
        var st = E.createDefaultState();

        // 1. 8-digit asset (e.g. low-priced crypto/micro-asset) must survive upsert -> export JSON -> storage reload!
        st = E.addOrUpdateSymbol(st, {
          symbol: "PEPEUSD",
          defaultStrategy: "V4_Crypto",
          uscPerUnit001: 10000000,
          digits: 8
        });
        var saved8 = E.upsertTrade(st, {
          timestamp: "2026-03-10T09:00",
          symbol: "PEPEUSD",
          direction: "BUY",
          entry: 0.00001234,
          sl: 0.00001210,
          tp: 0.00001330,
          outcome: "WIN",
          netUsc: 9.60
        });
        assertEq(saved8.trade.entry, 0.00001234);
        assertEq(saved8.trade.sl, 0.00001210);
        assertEq(saved8.trade.plannedRiskUsc, 2.40);
        assertEq(saved8.trade.realizedR, 4.0);

        var exported8 = E.serializeExportJson(saved8.state);
        var reimported8 = E.parseAndImportJson(E.createDefaultState(), exported8, "replace");
        assertEq(reimported8.trades.length, 1);
        assertEq(reimported8.trades[0].entry, 0.00001234);
        assertEq(reimported8.trades[0].sl, 0.00001210);

        // Sub-9th-decimal difference that rounds to identical 8-digit prices must be rejected immediately
        assertThrows(function () {
          E.upsertTrade(st, {
            timestamp: "2026-03-10T09:05",
            symbol: "PEPEUSD",
            direction: "BUY",
            entry: 1.000000004,
            sl: 1.000000001,
            outcome: "WIN",
            netUsc: 10
          });
        }, "ต้องไม่เท่ากัน");

        // 2. Explicit plannedRiskUsc = 0 must NOT silently fall back to auto SL risk on filled trades
        assertThrows(function () {
          E.upsertTrade(st, {
            timestamp: "2026-03-10T09:15",
            symbol: "XAUUSD",
            direction: "BUY",
            entry: 2650,
            sl: 2640,
            plannedRiskUsc: 0,
            outcome: "WIN",
            netUsc: 20
          });
        }, "ต้องระบุ Planned Risk (USC) มากกว่า 0");

        // 3. buildEquitySvg must never render '+0.0R' or '-0.0R' and must orient negative gradient toward curve
        var svgNearZeroA = E.buildEquitySvg([
          { index: 0, cumR: 0 },
          { index: 1, cumR: 0.30 },
          { index: 2, cumR: -0.28 }
        ]);
        var svgNearZeroB = E.buildEquitySvg([
          { index: 0, cumR: 0 },
          { index: 1, cumR: 0.28 },
          { index: 2, cumR: -0.30 }
        ]);
        assert(svgNearZeroA.indexOf("+0.0R") === -1 && svgNearZeroA.indexOf("-0.0R") === -1, "No +-0.0R on A");
        assert(svgNearZeroB.indexOf("+0.0R") === -1 && svgNearZeroB.indexOf("-0.0R") === -1, "No +-0.0R on B");
        assert(svgNearZeroB.indexOf('offset="100%" stop-color="#f43f5e" stop-opacity="0.30"') !== -1, "Negative curve gradient strongest at bottom");

        // 4. CSV formula injection guard catches '-1+SUM(A1:A2)' while leaving real negative numbers intact
        var csvState = E.upsertTrade(E.createDefaultState(), {
          timestamp: "2026-03-10T09:30",
          symbol: "XAUUSD",
          plannedRiskUsc: 10,
          outcome: "LOSS",
          netUsc: -8.5,
          notes: "-1+SUM(A1:A2)"
        }).state;
        var csvLines = E.serializeExportCsv(csvState.trades).split("\\n");
        assert(csvLines[1].indexOf(",-8.5,-0.85,,'-1+SUM(A1:A2)") !== -1, "Formula payload escaped while -8.5/-0.85 remain numeric");

        // 5. Merge import onto untouched factory default state adopts customized XAUUSD config from backup
        var customXauBackup = JSON.stringify({
          symbols: [{ symbol: "XAUUSD", defaultStrategy: "V4_London_Custom", uscPerUnit001: 1.5, digits: 2, targetTrades: 45 }],
          trades: []
        });
        var mergedFresh = E.parseAndImportJson(E.createDefaultState(), customXauBackup, "merge");
        assertEq(mergedFresh.symbols[0].defaultStrategy, "V4_London_Custom");
        assertEq(mergedFresh.symbols[0].uscPerUnit001, 1.5);
        assertEq(mergedFresh.symbols[0].targetTrades, 45);
        """
    )
