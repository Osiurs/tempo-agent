"""Tests for timezone-aware profile resolver and scheduler resilience."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger

from core import db
from core.config import config
from scheduler.engine import AgentScheduler, _translate_dow
from scheduler import resolver


def test_sunday_starting_range_0_to_5_translates_validly():
    """Unix '0-5' (Sun through Fri) must not produce invalid '6-4'."""
    mapped = _translate_dow("0-5")
    assert mapped == "0-4,6"

    tz = ZoneInfo("UTC")
    trig = CronTrigger(hour=9, minute=0, day_of_week=mapped, timezone=tz)
    cur = datetime(2026, 12, 14, 0, 0, tzinfo=tz)  # Mon
    fired_days = []
    for _ in range(6):
        cur = trig.get_next_fire_time(None, cur)
        fired_days.append(cur.strftime("%a"))
        cur += timedelta(seconds=1)
    assert fired_days == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sun"]


def test_full_week_ranges_0_to_6_and_1_to_7():
    assert _translate_dow("0-6") == "0-6"
    assert _translate_dow("1-7") == "0-6"
    with pytest.raises(ValueError):
        _translate_dow("8")


def test_resolver_uses_configured_timezone_instead_of_system_clock(monkeypatch):
    """Simulate a UTC container running a Vietnam (UTC+7) 09:00-18:00 profile at 03:00 UTC (10:00 ICT)."""
    monkeypatch.setattr(config, "timezone", "Asia/Ho_Chi_Minh")
    fake_utc_now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)  # Wed 03:00 UTC = Wed 10:00 ICT
    monkeypatch.setattr(
        resolver,
        "now_in_config_tz",
        lambda: fake_utc_now.astimezone(ZoneInfo(config.timezone)),
    )

    work_profile = {
        "enabled": True,
        "time_window": {"start": "09:00", "end": "18:00", "days": [1, 2, 3, 4, 5]},
    }
    assert resolver.is_profile_active(work_profile) is True


def test_scheduler_reload_survives_malformed_activity_in_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "database_path", str(tmp_path / "sched.db"))
    db.init_db()
    pid = db.create_profile("General")

    # Insert one malformed cron directly into DB + one valid cron
    bad_id = db.create_activity(
        profile_id=pid,
        name="Bad Cron",
        prompt="x",
        trigger_type="schedule",
        trigger_config={"type": "cron", "minute": "99", "hour": "99"},
    )
    good_id = db.create_activity(
        profile_id=pid,
        name="Good Cron",
        prompt="y",
        trigger_type="schedule",
        trigger_config={"type": "cron", "minute": "0", "hour": "8", "day_of_week": "1-5"},
    )

    sched = AgentScheduler()
    # Must NOT raise even though bad_id has minute=99
    sched.reload()
    assert good_id in sched.job_map
    assert bad_id not in sched.job_map
