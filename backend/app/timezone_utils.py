"""Timezone and reminder schedule calculation utilities (Asia/Kolkata default)."""

from datetime import datetime, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo


DEFAULT_TZ_NAME = "Asia/Kolkata"
DAILY_REMINDER_SLOTS = ("11:00", "16:00", "19:00", "22:00")
WEEKLY_DEFAULT_TIME = "11:00"


def get_tz(tz_name: str = DEFAULT_TZ_NAME) -> ZoneInfo:
    """Return a ZoneInfo object, falling back to Asia/Kolkata if invalid."""
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo(DEFAULT_TZ_NAME)


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def local_now(tz_name: str = DEFAULT_TZ_NAME) -> datetime:
    """Return current timezone-aware datetime in the configured timezone."""
    return utc_now().astimezone(get_tz(tz_name))


def parse_iso_to_utc(value: str, tz_name: str = DEFAULT_TZ_NAME) -> datetime:
    """Parse an ISO-8601 datetime string into timezone-aware UTC.

    Naive datetimes are interpreted in `tz_name` (default Asia/Kolkata).
    """
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_tz(tz_name))
    return dt.astimezone(timezone.utc)


def to_utc_datetime(value: Optional[object]) -> Optional[datetime]:
    """Normalize Firestore timestamp or datetime to UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        return parse_iso_to_utc(value)
    return None


def compute_reschedule_time(
    option: str,
    custom_iso: Optional[str] = None,
    tz_name: str = DEFAULT_TZ_NAME,
    now_utc: Optional[datetime] = None,
) -> datetime:
    """Compute the next reminder UTC datetime from a reschedule/snooze option.

    Supported options:
    - 5m, 15m, 30m, 1h
    - tonight (21:00 in tz_name; if already past 21:00, 1 hour from now)
    - tomorrow (09:00 next day in tz_name)
    - custom (requires custom_iso)
    """
    base_utc = now_utc or utc_now()
    tz = get_tz(tz_name)
    base_local = base_utc.astimezone(tz)

    relative_deltas = {
        "5m": timedelta(minutes=5),
        "15m": timedelta(minutes=15),
        "30m": timedelta(minutes=30),
        "1h": timedelta(hours=1),
    }
    if option in relative_deltas:
        return (base_utc + relative_deltas[option]).astimezone(timezone.utc)

    if option == "tonight":
        tonight_local = base_local.replace(hour=21, minute=0, second=0, microsecond=0)
        if tonight_local <= base_local + timedelta(minutes=5):
            # Already past or too close to 9:00 PM IST; schedule 1 hour from now
            return (base_utc + timedelta(hours=1)).astimezone(timezone.utc)
        return tonight_local.astimezone(timezone.utc)

    if option == "tomorrow":
        next_day = base_local + timedelta(days=1)
        tomorrow_local = next_day.replace(hour=9, minute=0, second=0, microsecond=0)
        return tomorrow_local.astimezone(timezone.utc)

    if option == "custom":
        if not custom_iso:
            raise ValueError("customReminderAt is required when option is 'custom'")
        parsed_utc = parse_iso_to_utc(custom_iso, tz_name=tz_name)
        if parsed_utc <= base_utc:
            raise ValueError("Custom reminder time must be in the future")
        return parsed_utc

    raise ValueError(f"Unsupported schedule option: {option}")


def parse_hhmm(time_str: str) -> tuple[int, int]:
    """Parse 'HH:MM' 24-hour time string into (hour, minute)."""
    parts = time_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError("Time must be in HH:MM format")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Hour must be 0-23 and minute 0-59")
    return hour, minute


def compute_next_recurrence_utc(
    recurrence_type: str,
    recurrence_time: Optional[str] = None,
    recurrence_days: Optional[List[int]] = None,
    tz_name: str = DEFAULT_TZ_NAME,
    after_utc: Optional[datetime] = None,
    skip_today: bool = False,
) -> datetime:
    """Compute the next UTC reminder datetime for a daily or weekly recurring task.

    - recurrence_type == 'daily': uses fixed slots 11:00, 16:00, 19:00, 22:00 IST.
      If `skip_today` is True (e.g. completed today), schedules tomorrow's 11:00 IST slot.
    - recurrence_type == 'weekly': reminds once per scheduled weekday at `recurrence_time`
      (defaults to 11:00 IST). If `skip_today` is True, skips today's date.
    """
    base_utc = after_utc or utc_now()
    tz = get_tz(tz_name)
    base_local = base_utc.astimezone(tz)

    if recurrence_type == "daily":
        if skip_today:
            first_h, first_m = parse_hhmm(DAILY_REMINDER_SLOTS[0])
            tomorrow_local = (base_local + timedelta(days=1)).replace(
                hour=first_h, minute=first_m, second=0, microsecond=0
            )
            return tomorrow_local.astimezone(timezone.utc)

        for slot in DAILY_REMINDER_SLOTS:
            h, m = parse_hhmm(slot)
            candidate_local = base_local.replace(hour=h, minute=m, second=0, microsecond=0)
            if candidate_local > base_local:
                return candidate_local.astimezone(timezone.utc)

        first_h, first_m = parse_hhmm(DAILY_REMINDER_SLOTS[0])
        tomorrow_local = (base_local + timedelta(days=1)).replace(
            hour=first_h, minute=first_m, second=0, microsecond=0
        )
        return tomorrow_local.astimezone(timezone.utc)

    if recurrence_type == "weekly":
        hour, minute = parse_hhmm(recurrence_time or WEEKLY_DEFAULT_TIME)
        days = sorted({int(d) for d in (recurrence_days or []) if 0 <= int(d) <= 6})
        if not days:
            days = [base_local.weekday()]
        start_offset = 1 if skip_today else 0
        for offset in range(start_offset, 8):
            day_dt = base_local + timedelta(days=offset)
            if day_dt.weekday() in days:
                candidate_local = day_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if candidate_local > base_local:
                    return candidate_local.astimezone(timezone.utc)
        fallback = (base_local + timedelta(days=7)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        return fallback.astimezone(timezone.utc)

    raise ValueError(f"Unsupported recurrence_type: {recurrence_type}")
