"""Timezone & IC Markets MT5 Server Time utilities.

IC Markets MT5 Server Time is locked to ``America/New_York + 7 hours`` year-round:
- US Winter (EST, UTC-5) -> Server Time = UTC+2 (00:00 Server = 17:00 NY = 22:00 UTC)
- US Summer (EDT, UTC-4) -> Server Time = UTC+3 (00:00 Server = 17:00 NY = 21:00 UTC)

Attaching the exact dynamic fixed ``datetime.timezone`` offset (``+02:00`` or ``+03:00``)
ensures both 100% accurate Server wall-clock fields (hour, date, weekday) AND exact
elapsed real-time arithmetic ``(dt2 - dt1).total_seconds()`` across US DST transitions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Union
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc
SERVER_OFFSET_FROM_NY = timedelta(hours=7)

TimestampInput = Union[datetime, str, int, float]


def _parse_to_utc(value: TimestampInput, source_tz: str = "UTC") -> datetime:
    """Parse supported timestamp inputs into an aware UTC datetime."""
    if value is None:
        raise ValueError("Timestamp value cannot be None.")

    if isinstance(value, (int, float)):
        if isinstance(value, bool):
            raise ValueError("Boolean is not a valid timestamp.")
        return datetime.fromtimestamp(value, tz=UTC_TZ)

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Timestamp string cannot be empty.")
        # Normalize trailing 'Z' for standard ISO parsing
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            # Fallback for Twelve Data date-only or slash formats
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"Unsupported timestamp format: {value!r}")
    elif isinstance(value, datetime):
        dt = value
    else:
        raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")

    if dt.tzinfo is None:
        src_zone = UTC_TZ if source_tz.upper() == "UTC" else ZoneInfo(source_tz)
        dt = dt.replace(tzinfo=src_zone)

    return dt.astimezone(UTC_TZ)


def to_server_time(value: TimestampInput, source_tz: str = "UTC") -> datetime:
    """Convert any timestamp (naive in ``source_tz`` or aware) to IC Markets Server Time.

    IC Markets Server Time = ``America/New_York + 7 hours`` year-round.
    """
    dt_utc = _parse_to_utc(value, source_tz=source_tz)
    dt_ny = dt_utc.astimezone(NY_TZ)
    ny_offset = dt_ny.utcoffset()
    if ny_offset is None:
        raise RuntimeError("Failed to determine America/New_York UTC offset.")

    server_offset = ny_offset + SERVER_OFFSET_FROM_NY
    server_tz = timezone(server_offset, name="ICM_SERVER")
    return dt_utc.astimezone(server_tz)


def now_server_time() -> datetime:
    """Return the current wall-clock time in IC Markets Server Time."""
    return to_server_time(datetime.now(tz=UTC_TZ))


def get_server_date_str(server_dt: datetime) -> str:
    """Format an aware/server datetime's date as ``YYYY-MM-DD`` in Server Time."""
    dt = to_server_time(server_dt) if server_dt.tzname() != "ICM_SERVER" else server_dt
    return dt.strftime("%Y-%m-%d")


def get_server_hour_bucket(server_dt: datetime) -> str:
    """Return ``YYYY-MM-DD HH:00±HHMM`` bucket string in IC Markets Server Time.

    Includes the dynamic UTC offset (``+0200`` / ``+0300``) so repeated wall-clock
    08:00 hours on US November DST fall-back Sundays never collide in H1 cache keys.
    """
    dt = to_server_time(server_dt) if server_dt.tzname() != "ICM_SERVER" else server_dt
    return dt.strftime("%Y-%m-%d %H:00%z")


def is_london_killzone(
    server_dt: datetime,
    start_hour: int = 8,
    end_hour: int = 11,
) -> bool:
    """Return True when ``start_hour <= server_dt.hour < end_hour`` (default 08:00-10:59)."""
    dt = to_server_time(server_dt) if server_dt.tzname() != "ICM_SERVER" else server_dt
    return start_hour <= dt.hour < end_hour


def is_trading_day(server_dt: datetime, skip_friday: bool = True) -> bool:
    """Return True on allowed trading weekdays in Server Time (Mon-Thu when skip_friday=True)."""
    dt = to_server_time(server_dt) if server_dt.tzname() != "ICM_SERVER" else server_dt
    weekday = dt.weekday()  # Monday=0 .. Sunday=6
    if weekday >= 5:
        return False
    if skip_friday and weekday == 4:
        return False
    return True


def is_rollover_hour(server_dt: datetime, rollover_hour: int = 23) -> bool:
    """Return True when Server Time hour reaches rollover (default 23:00)."""
    dt = to_server_time(server_dt) if server_dt.tzname() != "ICM_SERVER" else server_dt
    return dt.hour >= rollover_hour


def should_reset_daily_quota(
    last_trading_date: str | None,
    server_dt: datetime,
) -> bool:
    """Return True when Server calendar date (00:00 Server Time) has advanced/changed."""
    current_date = get_server_date_str(server_dt)
    return last_trading_date != current_date
