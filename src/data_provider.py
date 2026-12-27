"""Twelve Data market data provider with MQL5 closed-bar indexing and H1 quota caching.

Key Parity Guarantees:
1. Zero Lookahead: Currently forming bar (index 0) is ALWAYS stripped before returning.
2. MQL5 1-Based Indexing: ``series[1]`` is the most recently closed candle, ``series[2]``
   is the candle before ``series[1]``, etc. Accessing ``series[0]`` raises ``IndexError``.
3. IC Markets PDH/PDL from H1: Previous Day High/Low is aggregated directly from closed
   H1 candles converted to IC Markets Server Time (00:00-23:59 Server Time), avoiding
   extra ``1day`` API calls and ensuring 100% alignment with IC Markets daily server rollover.
4. Free-Tier Quota Protection (8 req/min, 800 req/day): Caches closed H1 candles across
   ``:15``, ``:30``, ``:45`` M15 runs while the Server H1 hour has not changed, and enforces
   a sliding-window 8 req/min rate limiter.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

import requests

from src.state_manager import SymbolState
from src.time_utils import (
    UTC_TZ,
    get_server_hour_bucket,
    is_london_killzone,
    is_trading_day,
    to_server_time,
)


TWELVE_DATA_BASE_URL = "https://api.twelvedata.com/time_series"
DEFAULT_H1_CACHE_PATH = Path(__file__).resolve().parent.parent / "state" / "h1_cache.json"

INTERVAL_MINUTES_MAP: dict[str, int] = {
    "15min": 15,
    "M15": 15,
    "1h": 60,
    "H1": 60,
}


@dataclass(frozen=True)
class Bar:
    """Immutable single OHLCV candle stamped in both UTC and IC Markets Server Time."""

    time_utc: datetime
    time_server: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    interval_minutes: int = 15

    def __post_init__(self) -> None:
        for field_name in ("open", "high", "low", "close", "volume"):
            val = getattr(self, field_name)
            if not math.isfinite(val):
                raise ValueError(f"Bar.{field_name} must be finite, got {val!r}")
        if self.high < self.low:
            raise ValueError(f"Bar.high ({self.high}) cannot be less than Bar.low ({self.low})")

    @property
    def close_time_server(self) -> datetime:
        """Exact Server Time instant at which this candle finished closing."""
        return self.time_server + timedelta(minutes=self.interval_minutes)

    @property
    def time_server_iso(self) -> str:
        """ISO-8601 representation of candle open time in IC Markets Server Time."""
        return self.time_server.isoformat()

    def __getitem__(self, key: str) -> Any:
        """Allow dict-style access (``bar['close']``) alongside attribute access."""
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def to_cache_dict(self) -> dict[str, Any]:
        """Serialize candle for lightweight local H1 JSON cache."""
        return {
            "datetime": self.time_utc.strftime("%Y-%m-%d %H:%M:%S"),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
        }


class BarSeries:
    """MQL5-indexed closed candle series where index ``1`` is the latest closed bar.

    Index ``0`` (forming bar) is strictly forbidden and raises ``IndexError`` to make
    accidental lookahead impossible.
    """

    def __init__(self, closed_bars_desc: Sequence[Bar], interval_minutes: int = 15) -> None:
        # Ensure newest-first descending order and deduplicate by server timestamp
        seen: set[datetime] = set()
        deduped: list[Bar] = []
        for bar in sorted(closed_bars_desc, key=lambda b: b.time_server, reverse=True):
            if bar.time_server not in seen:
                seen.add(bar.time_server)
                deduped.append(bar)
        self._bars: tuple[Bar, ...] = tuple(deduped)
        self.interval_minutes = interval_minutes

    def __len__(self) -> int:
        """Number of closed bars available (valid indices are ``1 .. len(series)``)."""
        return len(self._bars)

    def __bool__(self) -> bool:
        return len(self._bars) > 0

    def __getitem__(self, index: int) -> Bar:
        if not isinstance(index, int) or isinstance(index, bool):
            raise TypeError(f"BarSeries index must be int (1..N), got {type(index).__name__}")
        if index == 0:
            raise IndexError(
                "BarSeries[0] (forming candle) is excluded for zero-lookahead MQL5 parity. "
                "Use index 1 for the latest closed candle."
            )
        if index < 0:
            raise IndexError(
                f"Negative indexing ({index}) is disabled on BarSeries to prevent MQL5 index bugs."
            )
        if index > len(self._bars):
            raise IndexError(
                f"BarSeries index {index} out of range (available closed bars: 1..{len(self._bars)})."
            )
        return self._bars[index - 1]

    def __iter__(self) -> Iterator[Bar]:
        """Iterate closed bars from newest (index 1) to oldest (index N)."""
        return iter(self._bars)

    def chronological(self) -> list[Bar]:
        """Return closed bars ordered oldest -> newest (for forward indicators like Wilder ATR)."""
        return list(reversed(self._bars))

    @classmethod
    def from_closed_bars(
        cls,
        bars: Iterable[Bar],
        interval_minutes: int = 15,
    ) -> BarSeries:
        """Construct a ``BarSeries`` from bars that are already verified closed."""
        return cls(list(bars), interval_minutes=interval_minutes)

    @classmethod
    def from_raw_records(
        cls,
        records: Iterable[dict[str, Any]],
        interval_minutes: int = 15,
        source_tz: str = "UTC",
        now_server: Optional[datetime] = None,
        drop_forming: bool = True,
    ) -> BarSeries:
        """Parse raw candle dicts, convert to Server Time, and drop forming bar (index 0).

        - When ``drop_forming=True`` and ``now_server`` is supplied: keeps ONLY candles
          with ``bar.close_time_server <= now_server``.
        - When ``drop_forming=True`` and ``now_server`` is None: drops the newest candle
          (``index 0``) unconditionally.
        """
        parsed: list[Bar] = []
        for rec in records:
            ts_raw = rec.get("datetime") or rec.get("time") or rec.get("timestamp")
            if ts_raw is None:
                raise ValueError(f"Candle record missing timestamp field: {rec!r}")
            t_server = to_server_time(ts_raw, source_tz=source_tz)
            t_utc = t_server.astimezone(UTC_TZ)
            bar = Bar(
                time_utc=t_utc,
                time_server=t_server,
                open=float(rec["open"]),
                high=float(rec["high"]),
                low=float(rec["low"]),
                close=float(rec["close"]),
                volume=float(rec.get("volume", 0.0) or 0.0),
                interval_minutes=interval_minutes,
            )
            parsed.append(bar)

        # Deduplicate & sort descending (newest first)
        by_time: dict[datetime, Bar] = {}
        for b in sorted(parsed, key=lambda x: x.time_server, reverse=True):
            if b.time_server not in by_time:
                by_time[b.time_server] = b
        sorted_desc = list(by_time.values())

        if not sorted_desc:
            return cls([], interval_minutes=interval_minutes)

        if drop_forming:
            if now_server is not None:
                ref_server = (
                    to_server_time(now_server)
                    if now_server.tzname() != "ICM_SERVER"
                    else now_server
                )
                closed_bars = [b for b in sorted_desc if b.close_time_server <= ref_server]
            else:
                # Unconditionally drop index 0 (currently forming bar)
                closed_bars = sorted_desc[1:]
        else:
            closed_bars = sorted_desc

        return cls(closed_bars, interval_minutes=interval_minutes)


def calculate_pdh_pdl(
    h1_series: BarSeries,
    current_server_dt: Optional[datetime] = None,
) -> tuple[Optional[float], Optional[float]]:
    """Compute Previous Day High (PDH) and Previous Day Low (PDL) from closed H1 bars.

    Aggregates 00:00-23:59 IC Markets Server Time of the previous Server trading day:
    - Tue-Fri: Yesterday's full Server calendar day (00:00-23:59 Server Time).
    - Mon (or post-holiday): Most recent prior weekday (Mon-Fri) with closed H1 bars
      (e.g. Friday 00:00-23:59 Server Time), ignoring any stray weekend OTC ticks.
    - Fallback for synthetic test datasets using weekend dates: most recent prior date.
    """
    if len(h1_series) == 0:
        return None, None

    if current_server_dt is not None:
        ref_dt = (
            to_server_time(current_server_dt)
            if current_server_dt.tzname() != "ICM_SERVER"
            else current_server_dt
        )
        current_date: date = ref_dt.date()
    else:
        # Use close_time_server of H1[1] so 23:00 bar closed at 00:00 resolves to the new day
        current_date = h1_series[1].close_time_server.date()

    prior_bars = [b for b in h1_series if b.time_server.date() < current_date]
    if not prior_bars:
        return None, None

    weekday_dates = {b.time_server.date() for b in prior_bars if b.time_server.date().weekday() < 5}
    if weekday_dates:
        target_prev_date = max(weekday_dates)
    else:
        target_prev_date = max(b.time_server.date() for b in prior_bars)

    day_bars = [b for b in prior_bars if b.time_server.date() == target_prev_date]
    if not day_bars:
        return None, None

    pdh = max(b.high for b in day_bars)
    pdl = min(b.low for b in day_bars)
    return pdh, pdl


def should_fetch_market_data(
    symbol_state: SymbolState,
    symbol_cfg: dict[str, Any],
    now_server: datetime,
) -> bool:
    """Return True if market data is needed on this tick (saves API quota outside session).

    Data is required whenever:
    - A Pending Order or Active Trade is currently being tracked (24/5 fill/cancel/SL/TP), OR
    - Current Server Time is inside an active trading day and London Killzone.
    """
    if not symbol_cfg.get("enabled", True):
        return False
    if symbol_state.has_open_or_pending():
        return True
    skip_friday = bool(symbol_cfg.get("skip_friday", True))
    start_hour = int(symbol_cfg.get("start_hour_server", 8))
    end_hour = int(symbol_cfg.get("end_hour_server", 11))
    return is_trading_day(now_server, skip_friday=skip_friday) and is_london_killzone(
        now_server, start_hour=start_hour, end_hour=end_hour
    )


@dataclass
class MarketDataBundle:
    """Complete closed-bar dataset for one symbol evaluation cycle."""

    symbol: str
    data_symbol: str
    h1: BarSeries
    m15: BarSeries
    pdh: Optional[float]
    pdl: Optional[float]
    h1_from_cache: bool
    fetched_at_server: datetime


class TwelveDataError(RuntimeError):
    """Raised when Twelve Data API returns an error payload or invalid response."""


class TwelveDataRateLimitError(TwelveDataError):
    """Raised when Twelve Data returns HTTP 429 or JSON code 429 after exhausting retries."""


class TwelveDataProvider:
    """Quota-optimized Twelve Data API client (8 req/min, 800 req/day free tier)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        session: Optional[requests.Session] = None,
        cache_path: Optional[Path | str] = DEFAULT_H1_CACHE_PATH,
        h1_outputsize: int = 250,
        m15_outputsize: int = 250,
        max_requests_per_minute: int = 8,
        max_429_retries: int = 3,
        retry_backoff_seconds: float = 0.5,
        max_retry_delay_seconds: float = 60.0,
        persist_cache: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], datetime] = lambda: datetime.now(tz=UTC_TZ),
    ) -> None:
        self.api_key = (
            api_key
            or os.environ.get("TWELVEDATA_API_KEY")
            or os.environ.get("TWELVE_DATA_API_KEY")
            or ""
        )
        self.session = session or requests.Session()
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.h1_outputsize = h1_outputsize
        self.m15_outputsize = m15_outputsize
        self.max_requests_per_minute = max_requests_per_minute
        self.max_429_retries = max(0, int(max_429_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self.max_retry_delay_seconds = max(0.0, float(max_retry_delay_seconds))
        self.persist_cache = bool(persist_cache)
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self._now_fn = now_fn
        self._request_timestamps: deque[float] = deque()
        self._memory_h1_cache: dict[str, dict[str, Any]] = {}
        self._load_disk_cache()

    def _load_disk_cache(self) -> None:
        if self.cache_path is None or not self.cache_path.exists():
            return
        try:
            raw = self.cache_path.read_text(encoding="utf-8").strip()
            if raw:
                data = json.loads(raw)
                if isinstance(data, dict):
                    self._memory_h1_cache = data
        except (OSError, json.JSONDecodeError):
            self._memory_h1_cache = {}

    def _save_disk_cache(self) -> None:
        if self.cache_path is None or not self.persist_cache:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._memory_h1_cache, indent=2) + "\n"
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.cache_path.parent),
            prefix=f".{self.cache_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp_path, self.cache_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def _throttle_if_needed(self) -> None:
        """Enforce sliding 60-second rate limit (default 8 req/min for Twelve Data free tier)."""
        if self.max_requests_per_minute <= 0:
            return
        window = 60.0
        now_mono = self._clock_fn()
        while self._request_timestamps and (now_mono - self._request_timestamps[0]) >= window:
            self._request_timestamps.popleft()

        if len(self._request_timestamps) >= self.max_requests_per_minute:
            wait_seconds = window - (now_mono - self._request_timestamps[0]) + 0.05
            if wait_seconds > 0:
                self._sleep_fn(wait_seconds)
            now_mono = self._clock_fn()
            while self._request_timestamps and (now_mono - self._request_timestamps[0]) >= window:
                self._request_timestamps.popleft()

        self._request_timestamps.append(self._clock_fn())

    def _discard_last_throttle_slot(self) -> None:
        """Remove a rejected 429 attempt from client-side sliding window so it doesn't double-throttle."""
        if self._request_timestamps:
            self._request_timestamps.pop()

    def _compute_429_backoff(self, attempt: int, resp: Any = None) -> float:
        """Compute short exponential backoff for 429 rate-limit responses, honoring Retry-After."""
        delay = self.retry_backoff_seconds * (2 ** attempt)
        headers = getattr(resp, "headers", None)
        if isinstance(headers, Mapping):
            raw_ra = headers.get("Retry-After") or headers.get("retry-after")
            if raw_ra is not None:
                try:
                    parsed_ra = float(str(raw_ra).strip())
                    if math.isfinite(parsed_ra) and parsed_ra > 0:
                        delay = parsed_ra
                except (ValueError, TypeError):
                    pass
        if self.max_retry_delay_seconds > 0:
            delay = min(delay, self.max_retry_delay_seconds)
        return max(0.0, delay)

    def _redact_api_key(self, message: str) -> str:
        """Strip raw API key from any error string to prevent CI log leakage."""
        if self.api_key and self.api_key in message:
            return message.replace(self.api_key, "***")
        return message

    def _request_time_series(
        self,
        data_symbol: str,
        interval: str,
        outputsize: int,
    ) -> list[dict[str, Any]]:
        """Execute ``/time_series`` against Twelve Data in UTC with short-backoff 429 retries."""
        if not self.api_key:
            raise TwelveDataError(
                "Missing Twelve Data API key. Set TWELVEDATA_API_KEY env var or pass api_key."
            )

        params = {
            "symbol": data_symbol,
            "interval": interval,
            "outputsize": outputsize,
            "timezone": "UTC",
            "format": "JSON",
            "apikey": self.api_key,
        }

        for attempt in range(self.max_429_retries + 1):
            self._throttle_if_needed()
            try:
                resp = self.session.get(TWELVE_DATA_BASE_URL, params=params, timeout=15)
                status_code = getattr(resp, "status_code", None)
                if isinstance(status_code, int) and status_code == 429:
                    self._discard_last_throttle_slot()
                    if attempt < self.max_429_retries:
                        delay = self._compute_429_backoff(attempt, resp=resp)
                        if delay > 0:
                            self._sleep_fn(delay)
                        continue
                    raise TwelveDataRateLimitError(
                        f"Twelve Data HTTP 429 rate limit exceeded for {data_symbol} ({interval}) "
                        f"after {self.max_429_retries + 1} attempts."
                    )
                resp.raise_for_status()
            except requests.HTTPError as exc:
                err_resp = getattr(exc, "response", None)
                err_status = getattr(err_resp, "status_code", None)
                if isinstance(err_status, int) and err_status == 429:
                    self._discard_last_throttle_slot()
                    if attempt < self.max_429_retries:
                        delay = self._compute_429_backoff(attempt, resp=err_resp)
                        if delay > 0:
                            self._sleep_fn(delay)
                        continue
                    raise TwelveDataRateLimitError(
                        f"Twelve Data HTTP 429 rate limit exceeded for {data_symbol} ({interval}) "
                        f"after {self.max_429_retries + 1} attempts."
                    ) from None
                raise TwelveDataError(
                    f"Twelve Data HTTP error for {data_symbol} ({interval}): "
                    f"{self._redact_api_key(str(exc))}"
                ) from None
            except requests.RequestException as exc:
                raise TwelveDataError(
                    f"Twelve Data network error for {data_symbol} ({interval}): "
                    f"{self._redact_api_key(str(exc))}"
                ) from None

            try:
                payload = resp.json()
            except ValueError as exc:
                raise TwelveDataError(
                    f"Invalid JSON from Twelve Data for {data_symbol} ({interval}): "
                    f"{self._redact_api_key(str(exc))}"
                ) from None
            if not isinstance(payload, dict):
                raise TwelveDataError(f"Unexpected Twelve Data response format: {payload!r}")

            if payload.get("status") == "error" or ("code" in payload and "values" not in payload):
                code_val = payload.get("code")
                msg_val = self._redact_api_key(str(payload.get("message", "")))
                if str(code_val).strip() == "429":
                    self._discard_last_throttle_slot()
                    if attempt < self.max_429_retries:
                        delay = self._compute_429_backoff(attempt, resp=resp)
                        if delay > 0:
                            self._sleep_fn(delay)
                        continue
                    raise TwelveDataRateLimitError(
                        f"Twelve Data API error for {data_symbol} ({interval}): "
                        f"[{code_val}] {msg_val}"
                    )
                raise TwelveDataError(
                    f"Twelve Data API error for {data_symbol} ({interval}): "
                    f"[{code_val}] {msg_val}"
                )

            values = payload.get("values")
            if not isinstance(values, list) or not values:
                raise TwelveDataError(
                    f"Twelve Data returned empty values for {data_symbol} ({interval})."
                )
            return values

        raise TwelveDataRateLimitError(
            f"Twelve Data 429 retries exhausted for {data_symbol} ({interval})."
        )

    def fetch_m15(
        self,
        data_symbol: str,
        now_utc: Optional[datetime] = None,
    ) -> BarSeries:
        """Fetch closed M15 candles (forming bar with close_time > now always dropped)."""
        raw_values = self._request_time_series(
            data_symbol=data_symbol,
            interval="15min",
            outputsize=self.m15_outputsize,
        )
        effective_now_utc = now_utc if now_utc is not None else self._now_fn()
        now_server = to_server_time(effective_now_utc)
        return BarSeries.from_raw_records(
            raw_values,
            interval_minutes=15,
            source_tz="UTC",
            now_server=now_server,
            drop_forming=True,
        )

    def fetch_h1(
        self,
        data_symbol: str,
        now_utc: Optional[datetime] = None,
        use_cache: bool = True,
    ) -> tuple[BarSeries, bool]:
        """Fetch closed H1 candles with per-hour Server Time caching.

        Returns ``(h1_series, from_cache)``.
        """
        lookup_now_utc = now_utc if now_utc is not None else self._now_fn()
        lookup_hour_bucket = get_server_hour_bucket(to_server_time(lookup_now_utc))

        if use_cache:
            cached_entry = self._memory_h1_cache.get(data_symbol)
            if cached_entry and cached_entry.get("hour_bucket") == lookup_hour_bucket:
                cached_records = cached_entry.get("closed_bars") or []
                if cached_records:
                    cached_series = BarSeries.from_raw_records(
                        cached_records,
                        interval_minutes=60,
                        source_tz="UTC",
                        drop_forming=False,
                    )
                    if len(cached_series) > 0:
                        return cached_series, True

        # Cache miss -> call Twelve Data 1h endpoint once (re-read clock after any 429 backoff sleep)
        raw_values = self._request_time_series(
            data_symbol=data_symbol,
            interval="1h",
            outputsize=self.h1_outputsize,
        )
        effective_now_utc = now_utc if now_utc is not None else self._now_fn()
        effective_now_server = to_server_time(effective_now_utc)
        hour_bucket = get_server_hour_bucket(effective_now_server)
        h1_series = BarSeries.from_raw_records(
            raw_values,
            interval_minutes=60,
            source_tz="UTC",
            now_server=effective_now_server,
            drop_forming=True,
        )

        if use_cache and len(h1_series) > 0:
            current_hour_start = effective_now_server.replace(minute=0, second=0, microsecond=0)
            expected_prev_h1 = current_hour_start - timedelta(hours=1)
            gap_hours = (current_hour_start - h1_series[1].time_server).total_seconds() / 3600.0

            # Check whether Twelve Data already opened the new forming H1 bar (proving prev H1 is finalized)
            # or at least 2 minutes have elapsed past the hour close.
            raw_all = BarSeries.from_raw_records(
                raw_values,
                interval_minutes=60,
                source_tz="UTC",
                drop_forming=False,
            )
            new_hour_bar_seen = len(raw_all) > 0 and raw_all[1].time_server >= current_hour_start
            settled_past_hour = (effective_now_server - current_hour_start) >= timedelta(minutes=2)

            if (
                h1_series[1].time_server == expected_prev_h1
                and (new_hour_bar_seen or settled_past_hour)
            ) or gap_hours > 3.0:
                self._memory_h1_cache[data_symbol] = {
                    "hour_bucket": hour_bucket,
                    "latest_closed_server": h1_series[1].time_server_iso,
                    "closed_bars": [b.to_cache_dict() for b in h1_series],
                }
                self._save_disk_cache()

        return h1_series, False

    def fetch_market_data(
        self,
        symbol_cfg: dict[str, Any],
        now_utc: Optional[datetime] = None,
        use_h1_cache: bool = True,
    ) -> MarketDataBundle:
        """Fetch closed H1 + M15 candles and compute IC Markets Server Time PDH/PDL."""
        symbol = str(symbol_cfg["symbol"])
        data_symbol = str(symbol_cfg.get("data_symbol") or symbol)

        h1_series, h1_from_cache = self.fetch_h1(
            data_symbol=data_symbol,
            now_utc=now_utc,
            use_cache=use_h1_cache,
        )
        post_h1_server = to_server_time(now_utc if now_utc is not None else self._now_fn())

        m15_series = self.fetch_m15(
            data_symbol=data_symbol,
            now_utc=now_utc,
        )
        fetched_at_server = to_server_time(now_utc if now_utc is not None else self._now_fn())

        # If a live 429 retry sleep during fetch_m15 crossed an H1 Server hour boundary, refresh H1 once
        if now_utc is None and get_server_hour_bucket(fetched_at_server) != get_server_hour_bucket(post_h1_server):
            h1_series, h1_from_cache = self.fetch_h1(
                data_symbol=data_symbol,
                now_utc=None,
                use_cache=use_h1_cache,
            )
            fetched_at_server = to_server_time(self._now_fn())

        pdh, pdl = calculate_pdh_pdl(h1_series, current_server_dt=fetched_at_server)

        return MarketDataBundle(
            symbol=symbol,
            data_symbol=data_symbol,
            h1=h1_series,
            m15=m15_series,
            pdh=pdh,
            pdl=pdl,
            h1_from_cache=h1_from_cache,
            fetched_at_server=fetched_at_server,
        )
