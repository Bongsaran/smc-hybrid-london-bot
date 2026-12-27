"""Main CLI & GitHub Actions Orchestrator for SMC Hybrid London (V4 H1-Core Signal Bot).

Features:
- Loads secrets from environment variables (``TWELVEDATA_API_KEY``, ``TELEGRAM_BOT_TOKEN``,
  ``TELEGRAM_CHAT_ID``) with built-in zero-dependency ``.env`` file support for local runs.
- Supports ``--dry-run`` (fetches real closed candles & evaluates V4 strategy without sending
  Telegram alerts or writing ``state/bot_state.json`` / ``state/h1_cache.json``).
- Supports ``--test-telegram`` (sends a single test message to verify Telegram Token & Chat ID).
- Configures short-backoff 429 rate-limit retries on Twelve Data API calls when sharing an API
  key with legacy bots in the same minute window.
"""

from __future__ import annotations

import argparse
import copy
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Sequence

from src.data_provider import (
    DEFAULT_H1_CACHE_PATH,
    MarketDataBundle,
    TwelveDataError,
    TwelveDataProvider,
    should_fetch_market_data,
)
from src.state_manager import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_STATE_PATH,
    StateManager,
    load_symbols_config,
)
from src.strategy_v4 import EvaluationResult, StrategyEvent, evaluate_symbol
from src.telegram_notifier import TelegramNotifier, TelegramNotifyError
from src.time_utils import UTC_TZ, is_london_killzone, is_trading_day, to_server_time


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"

# 4 retries with 5s exponential backoff capped at 30s -> 5s + 10s + 20s + 30s = 65s max wait,
# recovering in 5s on transient bursts while guaranteeing crossing Twelve Data's 60s minute reset.
DEFAULT_429_MAX_RETRIES = 4
DEFAULT_429_BACKOFF_SECONDS = 5.0
DEFAULT_429_MAX_DELAY_SECONDS = 30.0

logger = logging.getLogger("v4_london_bot")


class ConfigurationError(RuntimeError):
    """Raised when required environment variables or configuration files are invalid."""


@dataclass
class OrchestratorResult:
    """Structured execution summary returned by ``run_orchestrator``."""

    mode: str  # "live", "dry_run", or "test_telegram"
    paper_mode: bool
    fetched_symbols: list[str] = field(default_factory=list)
    skipped_fetch_symbols: list[str] = field(default_factory=list)
    evaluations: list[EvaluationResult] = field(default_factory=list)
    events: list[StrategyEvent] = field(default_factory=list)
    formatted_messages: list[str] = field(default_factory=list)
    telegram_sent_count: int = 0
    state_saved: bool = False


def _parse_dotenv_value(raw_val: str) -> str:
    """Parse single-quoted, double-quoted, or unquoted ``.env`` values with inline comments."""
    val = raw_val.strip()
    if not val:
        return ""

    quote_char = val[0]
    if quote_char in ('"', "'"):
        if quote_char == "'":
            end_idx = val.find("'", 1)
            if end_idx != -1:
                return val[1:end_idx]
            return val[1:]

        # Double-quoted value with standard escape sequences
        chars: list[str] = []
        idx = 1
        while idx < len(val):
            ch = val[idx]
            if ch == "\\" and (idx + 1) < len(val):
                nxt = val[idx + 1]
                escape_map = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
                chars.append(escape_map.get(nxt, nxt))
                idx += 2
                continue
            if ch == '"':
                break
            chars.append(ch)
            idx += 1
        return "".join(chars)

    # Unquoted value: strip trailing inline '# comment' preceded by whitespace
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1].isspace():
            val = val[:idx]
            break
    return val.strip()


def load_dotenv_file(
    dotenv_path: Path | str = DEFAULT_ENV_PATH,
    override: bool = False,
) -> dict[str, str]:
    """Load ``KEY=VALUE`` entries from a local ``.env`` file into ``os.environ`` if present."""
    path = Path(dotenv_path)
    loaded: dict[str, str] = {}
    if not path.exists() or not path.is_file():
        return loaded

    content = path.read_text(encoding="utf-8-sig")
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("export ", "export\t")):
            line = line[6:].strip()
        if "=" not in line:
            continue

        key_part, _, val_part = line.partition("=")
        key = key_part.strip()
        if not key:
            continue

        value = _parse_dotenv_value(val_part)
        loaded[key] = value
        existing = os.environ.get(key)
        if override or existing is None or (not existing.strip() and bool(value)):
            os.environ[key] = value

    return loaded


def _redact_secrets(message: str, secrets: Sequence[str]) -> str:
    redacted = message
    for secret in secrets:
        clean = (secret or "").strip()
        if clean and clean in redacted:
            redacted = redacted.replace(clean, "***")
    return redacted


def _has_meaningful_state_change(
    before_dict: dict,
    after_dict: dict,
) -> bool:
    """Return True if persistent bot state changed (ignoring ``updated_at_utc``)."""
    for key in ("schema_version", "strategy", "symbols", "pending_notifications"):
        if before_dict.get(key) != after_dict.get(key):
            return True
    return False


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for ``main.py``."""
    parser = argparse.ArgumentParser(
        description="SMC Hybrid London (V4 H1-Core) Cloud Signal Bot Orchestrator"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch market data and evaluate V4 strategy without sending Telegram or saving state.",
    )
    mode_group.add_argument(
        "--test-telegram",
        action="store_true",
        help="Send a single test message to Telegram to verify token/chat_id and exit.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to multi-symbol configuration JSON (default: config/symbols.json).",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help="Path to persistent bot state JSON (default: state/bot_state.json).",
    )
    parser.add_argument(
        "--h1-cache",
        type=Path,
        default=DEFAULT_H1_CACHE_PATH,
        help="Path to H1 candle cache JSON (default: state/h1_cache.json).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_PATH,
        help="Path to optional local .env file (default: .env).",
    )
    return parser


def run_orchestrator(
    *,
    dry_run: bool = False,
    test_telegram: bool = False,
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    state_path: Path | str = DEFAULT_STATE_PATH,
    h1_cache_path: Optional[Path | str] = DEFAULT_H1_CACHE_PATH,
    dotenv_path: Optional[Path | str] = DEFAULT_ENV_PATH,
    provider: Optional[TwelveDataProvider] = None,
    notifier: Optional[TelegramNotifier] = None,
    state_manager: Optional[StateManager] = None,
    now_utc: Optional[datetime] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> OrchestratorResult:
    """Execute one complete orchestration run (live, ``--dry-run``, or ``--test-telegram``)."""
    if dry_run and test_telegram:
        raise ConfigurationError("--dry-run and --test-telegram cannot be used together.")

    if dotenv_path is not None:
        load_dotenv_file(dotenv_path, override=False)

    global_cfg = load_symbols_config(config_path)
    paper_mode = bool(global_cfg.get("paper_mode", False))
    account_balance = float(global_cfg.get("account_balance", 1500.0))
    enabled_symbols = [
        str(s["symbol"])
        for s in global_cfg.get("symbols", [])
        if s.get("enabled", True)
    ]

    twelvedata_api_key = (
        os.environ.get("TWELVEDATA_API_KEY")
        or os.environ.get("TWELVE_DATA_API_KEY")
        or ""
    ).strip()
    telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    effective_notifier = notifier or TelegramNotifier(
        bot_token=telegram_bot_token,
        chat_id=telegram_chat_id,
        paper_mode=paper_mode,
        account_balance=account_balance,
        sleep_fn=sleep_fn,
    )

    # Mode 1: --test-telegram (connectivity check only; no Twelve Data calls, no state writes)
    if test_telegram:
        if not effective_notifier.bot_token or not effective_notifier.chat_id:
            raise ConfigurationError(
                "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID for --test-telegram."
            )
        test_msg = effective_notifier.format_test_message(
            timestamp=now_utc,
            symbols=enabled_symbols,
        )
        effective_notifier.send_text(test_msg)
        logger.info("Telegram test connection message delivered successfully.")
        return OrchestratorResult(
            mode="test_telegram",
            paper_mode=paper_mode,
            formatted_messages=[test_msg],
            telegram_sent_count=1,
            state_saved=False,
        )

    # Validate secrets before mutating state or burning API quota
    effective_provider = provider
    if effective_provider is None:
        if not twelvedata_api_key:
            raise ConfigurationError(
                "Missing TWELVEDATA_API_KEY. Set it in environment variables or .env."
            )
        effective_provider = TwelveDataProvider(
            api_key=twelvedata_api_key,
            cache_path=h1_cache_path,
            max_429_retries=DEFAULT_429_MAX_RETRIES,
            retry_backoff_seconds=DEFAULT_429_BACKOFF_SECONDS,
            max_retry_delay_seconds=DEFAULT_429_MAX_DELAY_SECONDS,
            persist_cache=not dry_run,
            sleep_fn=sleep_fn,
        )
    elif not effective_provider.api_key:
        raise ConfigurationError(
            "Missing TWELVEDATA_API_KEY on TwelveDataProvider."
        )

    if not dry_run and (not effective_notifier.bot_token or not effective_notifier.chat_id):
        raise ConfigurationError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID for live signal notifications."
        )

    effective_state_mgr = state_manager or StateManager(state_path)
    state_existed_before = effective_state_mgr.state_path.exists()
    bot_state = effective_state_mgr.load()
    before_state_dict = copy.deepcopy(bot_state.to_dict())

    fetched_symbols: list[str] = []
    skipped_fetch_symbols: list[str] = []
    evaluations: list[EvaluationResult] = []
    all_events: list[StrategyEvent] = []
    formatted_messages: list[str] = []
    sent_count = 0
    state_saved = False
    first_error: Optional[Exception] = None

    known_secrets = [
        twelvedata_api_key,
        getattr(effective_provider, "api_key", ""),
        telegram_bot_token,
        effective_notifier.bot_token,
    ]

    # 1. Flush any queued retry notifications from a previous partial-delivery failure
    if bot_state.pending_notifications:
        if dry_run:
            for queued_msg in bot_state.pending_notifications:
                formatted_messages.append(queued_msg)
                logger.info("[DRY-RUN] Queued retry alert preview:\n%s", queued_msg)
        else:
            while bot_state.pending_notifications:
                queued_msg = bot_state.pending_notifications[0]
                try:
                    formatted_messages.append(queued_msg)
                    effective_notifier.send_text(queued_msg)
                    bot_state.pending_notifications.pop(0)
                    sent_count += 1
                    logger.info("Flushed queued Telegram alert from previous partial run.")
                except Exception as exc:
                    first_error = first_error or exc
                    logger.error(
                        "Failed to flush queued Telegram alert: %s",
                        _redact_secrets(str(exc), known_secrets),
                    )
                    break

    # 2. Evaluate each symbol with per-symbol fault isolation & atomic rollback
    for sym_cfg in global_cfg.get("symbols", []):
        symbol = str(sym_cfg["symbol"])
        had_symbol_before = symbol in bot_state.symbols
        sym_state = bot_state.get_symbol(symbol)
        sym_before = copy.deepcopy(sym_state)

        if not sym_cfg.get("enabled", True):
            sym_state.reset_watch()
            skipped_fetch_symbols.append(symbol)
            continue

        check_now_utc = now_utc if now_utc is not None else datetime.now(tz=UTC_TZ)
        check_server_dt = to_server_time(check_now_utc)

        if not should_fetch_market_data(sym_state, sym_cfg, check_server_dt):
            skipped_fetch_symbols.append(symbol)
            sym_state.sync_daily_quota(check_server_dt)
            start_hour = int(sym_cfg.get("start_hour_server", 8))
            end_hour = int(sym_cfg.get("end_hour_server", 11))
            skip_friday = bool(sym_cfg.get("skip_friday", True))
            if not is_london_killzone(
                check_server_dt, start_hour=start_hour, end_hour=end_hour
            ) or not is_trading_day(check_server_dt, skip_friday=skip_friday):
                sym_state.reset_watch()
            logger.info(
                "Skipped API fetch for %s (outside London Killzone & no open/pending orders at %s).",
                symbol,
                check_server_dt.strftime("%Y-%m-%d %H:%M Server"),
            )
            continue

        try:
            bundle: MarketDataBundle = effective_provider.fetch_market_data(
                sym_cfg,
                now_utc=now_utc,
                use_h1_cache=True,
            )
        except TwelveDataError as exc:
            if had_symbol_before:
                bot_state.symbols[symbol] = sym_before
            else:
                bot_state.symbols.pop(symbol, None)
            first_error = first_error or exc
            logger.error(
                "Market data fetch failed for %s: %s",
                symbol,
                _redact_secrets(str(exc), known_secrets),
            )
            continue

        fetched_symbols.append(symbol)
        logger.info(
            "Fetched %s (%s): H1=%d bars (cache=%s), M15=%d bars, PDH=%s, PDL=%s",
            symbol,
            bundle.data_symbol,
            len(bundle.h1),
            bundle.h1_from_cache,
            len(bundle.m15),
            bundle.pdh,
            bundle.pdl,
        )

        eval_dt = (
            to_server_time(now_utc)
            if now_utc is not None
            else (
                bundle.fetched_at_server
                if isinstance(getattr(bundle, "fetched_at_server", None), datetime)
                else to_server_time(datetime.now(tz=UTC_TZ))
            )
        )
        res = evaluate_symbol(
            symbol_cfg=sym_cfg,
            global_cfg=global_cfg,
            sym_state=sym_state,
            h1=bundle.h1,
            m15=bundle.m15,
            pdh=bundle.pdh,
            pdl=bundle.pdl,
            eval_server_time=eval_dt,
        )
        evaluations.append(res)
        all_events.extend(res.events)
        logger.info(
            "Eval %s | m15_bar=%s | dup=%s | gate=%s | guard=%s | h1=%+d m15=%+d | watch=%d(%s) | events=%d",
            res.symbol,
            res.m15_bar_time_server,
            res.skipped_duplicate_bar,
            res.gate_blocked_reason,
            res.guard_rejected_reason,
            res.h1_trend,
            res.m15_trend,
            res.watch_state_after,
            res.watch_source_after,
            len(res.events),
        )

        if dry_run:
            for ev in res.events:
                msg = effective_notifier.format_event(ev)
                formatted_messages.append(msg)
                logger.info("[DRY-RUN] Alert preview (%s):\n%s", ev.event_type, msg)
            continue

        if res.events:
            sym_messages = [effective_notifier.format_event(ev) for ev in res.events]
            sent_for_symbol = 0
            for idx, (ev, msg) in enumerate(zip(res.events, sym_messages)):
                try:
                    formatted_messages.append(msg)
                    effective_notifier.send_text(msg)
                    sent_for_symbol += 1
                    sent_count += 1
                    logger.info("Sent Telegram alert: %s for %s", ev.event_type, ev.symbol)
                except Exception as exc:
                    first_error = first_error or exc
                    if sent_for_symbol == 0:
                        if had_symbol_before:
                            bot_state.symbols[symbol] = sym_before
                        else:
                            bot_state.symbols.pop(symbol, None)
                        logger.error(
                            "Telegram delivery failed for %s (%s); rolled back %s state for clean retry: %s",
                            symbol,
                            ev.event_type,
                            symbol,
                            _redact_secrets(str(exc), known_secrets),
                        )
                    else:
                        remaining = sym_messages[idx:]
                        bot_state.pending_notifications.extend(remaining)
                        logger.error(
                            "Telegram delivery failed on follow-up alert %s for %s; queued %d alert(s) for next run: %s",
                            ev.event_type,
                            symbol,
                            len(remaining),
                            _redact_secrets(str(exc), known_secrets),
                        )
                    break

    if dry_run:
        logger.info("[DRY-RUN] Completed check without Telegram delivery or state persistence.")
        if first_error is not None:
            raise first_error
        return OrchestratorResult(
            mode="dry_run",
            paper_mode=paper_mode,
            fetched_symbols=fetched_symbols,
            skipped_fetch_symbols=skipped_fetch_symbols,
            evaluations=evaluations,
            events=all_events,
            formatted_messages=formatted_messages,
            telegram_sent_count=0,
            state_saved=False,
        )

    after_state_dict = bot_state.to_dict()
    if (
        (not state_existed_before and first_error is None)
        or _has_meaningful_state_change(before_state_dict, after_state_dict)
    ):
        effective_state_mgr.save(bot_state)
        state_saved = True
        logger.info("Saved updated bot state to %s", effective_state_mgr.state_path)
    else:
        logger.info("No symbol state changes detected; %s left unchanged.", effective_state_mgr.state_path)

    if first_error is not None:
        raise first_error

    return OrchestratorResult(
        mode="live",
        paper_mode=paper_mode,
        fetched_symbols=fetched_symbols,
        skipped_fetch_symbols=skipped_fetch_symbols,
        evaluations=evaluations,
        events=all_events,
        formatted_messages=formatted_messages,
        telegram_sent_count=sent_count,
        state_saved=state_saved,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint returning ``0`` on success and non-zero on error."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        run_orchestrator(
            dry_run=bool(args.dry_run),
            test_telegram=bool(args.test_telegram),
            config_path=args.config,
            state_path=args.state,
            h1_cache_path=args.h1_cache,
            dotenv_path=args.env_file,
        )
        return 0
    except (ConfigurationError, TwelveDataError, TelegramNotifyError, FileNotFoundError, ValueError) as exc:
        secrets = [
            os.environ.get("TWELVEDATA_API_KEY", ""),
            os.environ.get("TWELVE_DATA_API_KEY", ""),
            os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        ]
        safe_msg = _redact_secrets(str(exc), secrets)
        logger.error("Execution failed: %s", safe_msg)
        return 1


if __name__ == "__main__":
    sys.exit(main())
