"""Profile activation resolver.

A profile is active when:
  1. enabled = True, AND
  2. its time_window matches "now" — OR time_window is None (always-on when enabled).

Profile is simply a group/category of activities. Time window is optional.
"""
from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from core import db
from core.config import config


def now_in_config_tz() -> datetime:
    """Return current datetime localized to `config.timezone` (fallback UTC)."""
    try:
        tz = ZoneInfo(config.timezone)
    except Exception:
        tz = timezone.utc
    return datetime.now(tz)


def parse_time(s: str) -> time:
    """Parse 'HH:MM' or 'HH:MM:SS' into time object."""
    parts = s.split(":")
    if len(parts) == 2:
        return time(int(parts[0]), int(parts[1]))
    return time(int(parts[0]), int(parts[1]), int(parts[2]))


def is_in_window(now: datetime, window: dict[str, Any] | None) -> bool:
    """Check whether `now` falls in the given time_window.

    If window is None/empty → always True (24/7).
    Otherwise checks days + start/end (supports overnight windows).

    window = {"start": "HH:MM", "end": "HH:MM", "days": [1..7]}   # 1=Mon .. 7=Sun
    """
    if not window:
        return True   # No time constraint → always active

    days = window.get("days") or [1, 2, 3, 4, 5, 6, 7]
    if now.isoweekday() not in days:
        return False

    start_str, end_str = window.get("start"), window.get("end")
    if not start_str or not end_str:
        return True   # Incomplete window → treat as always active

    start = parse_time(start_str)
    end = parse_time(end_str)
    current = now.time()

    if start <= end:
        return start <= current <= end
    # crosses midnight (e.g. 22:00 -> 06:00)
    return current >= start or current <= end


def is_profile_active(profile: dict, now: datetime | None = None) -> bool:
    """A profile is active iff enabled AND (no time_window OR now is inside it)."""
    if not profile.get("enabled"):
        return False
    return is_in_window(now or now_in_config_tz(), profile.get("time_window"))


def get_active_profiles(now: datetime | None = None) -> list[dict]:
    """Return enabled profiles active at `now`."""
    now = now or now_in_config_tz()
    return [p for p in db.list_profiles(enabled_only=True) if is_in_window(now, p.get("time_window"))]


def get_active_activities(now: datetime | None = None) -> list[dict]:
    """Activities inside currently-active profiles."""
    result: list[dict] = []
    for profile in get_active_profiles(now):
        activities = db.list_activities(profile_id=profile["id"], enabled_only=True)
        result.extend(activities)
    return result


def is_activity_active_now(activity_id: int, now: datetime | None = None) -> bool:
    """An activity may run iff its parent profile is currently active and itself is enabled."""
    activity = db.get_activity(activity_id)
    if activity is None or not activity["enabled"]:
        return False
    profile = db.get_profile(activity["profile_id"])
    if profile is None:
        return False
    return is_profile_active(profile, now)
