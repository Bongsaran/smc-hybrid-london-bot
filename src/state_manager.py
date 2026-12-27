"""Stateless multi-symbol JSON persistence manager (state/bot_state.json)."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.time_utils import get_server_date_str, should_reset_daily_quota, to_server_time


DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent / "state" / "bot_state.json"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "symbols.json"


@dataclass
class SymbolState:
    """Isolated runtime state for a single trading instrument."""

    trading_date_server: Optional[str] = None
    daily_trades: int = 0
    daily_losses: int = 0
    last_m15_bar_time: Optional[str] = None
    watch_state: int = 0  # 0 = idle, +1 = bullish watch, -1 = bearish watch
    watch_source: Optional[str] = None
    ref_sweep_price: Optional[float] = None
    ref_sweep_time: Optional[str] = None
    watch_invalid: Optional[float] = None
    pending_order: Optional[dict[str, Any]] = None
    active_trade: Optional[dict[str, Any]] = None

    def reset_watch(self) -> None:
        """Clear all active watch fields back to State 0."""
        self.watch_state = 0
        self.watch_source = None
        self.ref_sweep_price = None
        self.ref_sweep_time = None
        self.watch_invalid = None

    def arm_watch(
        self,
        direction: int,
        source: str,
        ref_price: float,
        ref_time_iso: str,
        invalid_level: Optional[float],
    ) -> None:
        """Arm a new location watch (+1 Buy or -1 Sell)."""
        if direction not in (1, -1):
            raise ValueError(f"watch direction must be +1 or -1, got {direction}")
        self.watch_state = direction
        self.watch_source = source
        self.ref_sweep_price = float(ref_price)
        self.ref_sweep_time = ref_time_iso
        self.watch_invalid = float(invalid_level) if invalid_level is not None else None

    def has_open_or_pending(self) -> bool:
        """Return True if a Pending Order or Active Trade exists on this symbol."""
        return self.pending_order is not None or self.active_trade is not None

    def sync_daily_quota(self, server_dt: datetime) -> bool:
        """Reset daily trade/loss counters when 00:00 Server Time rolls over."""
        if should_reset_daily_quota(self.trading_date_server, server_dt):
            self.trading_date_server = get_server_date_str(server_dt)
            self.daily_trades = 0
            self.daily_losses = 0
            return True
        return False

    def is_duplicate_m15_bar(self, bar_time_iso: str) -> bool:
        """Return True if this closed M15 bar (or a newer one) was already evaluated."""
        if self.last_m15_bar_time is None:
            return False
        if self.last_m15_bar_time == bar_time_iso:
            return True
        try:
            return to_server_time(bar_time_iso) <= to_server_time(self.last_m15_bar_time)
        except (ValueError, TypeError):
            return False

    def mark_m15_bar_processed(self, bar_time_iso: str) -> None:
        """Record the latest processed closed M15 bar timestamp."""
        self.last_m15_bar_time = bar_time_iso

    def to_dict(self) -> dict[str, Any]:
        """Serialize symbol state into a JSON-compatible dictionary."""
        return {
            "trading_date_server": self.trading_date_server,
            "daily_trades": int(self.daily_trades),
            "daily_losses": int(self.daily_losses),
            "last_m15_bar_time": self.last_m15_bar_time,
            "watch_state": int(self.watch_state),
            "watch_source": self.watch_source,
            "ref_sweep_price": self.ref_sweep_price,
            "ref_sweep_time": self.ref_sweep_time,
            "watch_invalid": self.watch_invalid,
            "pending_order": self.pending_order,
            "active_trade": self.active_trade,
        }

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> SymbolState:
        """Deserialize symbol state from dictionary with safe defaults."""
        if not data:
            return cls()
        raw_watch_state = int(data.get("watch_state", 0))
        if raw_watch_state not in (-1, 0, 1):
            raw_watch_state = 0
        inst = cls(
            trading_date_server=data.get("trading_date_server"),
            daily_trades=int(data.get("daily_trades", 0)),
            daily_losses=int(data.get("daily_losses", 0)),
            last_m15_bar_time=data.get("last_m15_bar_time"),
            watch_state=raw_watch_state,
            watch_source=data.get("watch_source"),
            ref_sweep_price=(
                float(data["ref_sweep_price"])
                if data.get("ref_sweep_price") is not None
                else None
            ),
            ref_sweep_time=data.get("ref_sweep_time"),
            watch_invalid=(
                float(data["watch_invalid"])
                if data.get("watch_invalid") is not None
                else None
            ),
            pending_order=data.get("pending_order"),
            active_trade=data.get("active_trade"),
        )
        if inst.watch_state == 0:
            inst.reset_watch()
        return inst


@dataclass
class BotState:
    """Top-level multi-symbol bot persistence container."""

    schema_version: int = 1
    strategy: str = "V4_London"
    updated_at_utc: Optional[str] = None
    symbols: dict[str, SymbolState] = field(default_factory=dict)
    pending_notifications: list[str] = field(default_factory=list)

    def get_symbol(self, symbol: str) -> SymbolState:
        """Fetch or lazily initialize state for ``symbol``."""
        if symbol not in self.symbols:
            self.symbols[symbol] = SymbolState()
        return self.symbols[symbol]

    def to_dict(self) -> dict[str, Any]:
        """Serialize full bot state into a JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "strategy": self.strategy,
            "updated_at_utc": self.updated_at_utc,
            "symbols": {sym: st.to_dict() for sym, st in self.symbols.items()},
        }
        if self.pending_notifications:
            payload["pending_notifications"] = list(self.pending_notifications)
        return payload

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> BotState:
        """Deserialize full bot state from dictionary."""
        if not data:
            return cls()
        raw_symbols = data.get("symbols") or {}
        symbols = {
            sym: SymbolState.from_dict(sym_data)
            for sym, sym_data in raw_symbols.items()
        }
        raw_pending_notifs = data.get("pending_notifications") or []
        pending_notifications = [
            str(msg) for msg in raw_pending_notifs if isinstance(msg, str) and msg.strip()
        ]
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            strategy=str(data.get("strategy", "V4_London")),
            updated_at_utc=data.get("updated_at_utc"),
            symbols=symbols,
            pending_notifications=pending_notifications,
        )


class StateManager:
    """Atomic JSON persistence handler for ``state/bot_state.json``."""

    def __init__(self, state_path: Path | str = DEFAULT_STATE_PATH) -> None:
        self.state_path = Path(state_path)

    def load(self) -> BotState:
        """Load bot state from disk, returning an initialized BotState if missing/empty."""
        if not self.state_path.exists():
            return BotState()
        raw_text = self.state_path.read_text(encoding="utf-8").strip()
        if not raw_text:
            return BotState()
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {self.state_path}")
        return BotState.from_dict(data)

    def save(self, state: BotState) -> None:
        """Atomically persist ``state`` to disk to prevent partial-write corruption."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        state.updated_at_utc = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = json.dumps(state.to_dict(), indent=2, ensure_ascii=False) + "\n"

        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.state_path.parent),
            prefix=f".{self.state_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(payload)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.state_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise


def load_symbols_config(config_path: Path | str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and validate multi-symbol configuration from ``config/symbols.json``."""
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "symbols" not in data or not isinstance(data["symbols"], list):
        raise ValueError(f"Invalid symbols configuration schema in {path}")
    seen_symbols: set[str] = set()
    for entry in data["symbols"]:
        if not isinstance(entry, dict) or not str(entry.get("symbol", "")).strip():
            raise ValueError(f"Each symbol entry in {path} must define a non-empty 'symbol'.")
        sym_name = str(entry["symbol"]).strip()
        if sym_name in seen_symbols:
            raise ValueError(f"Duplicate symbol {sym_name!r} in {path}.")
        seen_symbols.add(sym_name)
        if int(entry.get("digits", 2)) < 0:
            raise ValueError(f"Invalid digits for {sym_name!r} in {path}.")
        if float(entry.get("default_spread", 0.0)) < 0:
            raise ValueError(f"Invalid default_spread for {sym_name!r} in {path}.")
    return data
