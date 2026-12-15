"""Tests for the Unix-cron → APScheduler day-of-week translator.

The UI and the activity_templates use Unix cron convention (0=Sun, 1=Mon, … 6=Sat, 7=Sun),
but APScheduler's CronTrigger reads 0=Mon … 6=Sun. Without translation, every numeric
day-of-week saved by the UI is off by one day — most visibly, "1-5" (Mon-Fri)
would actually fire Tue-Sat.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import pytz
from apscheduler.triggers.cron import CronTrigger

from scheduler.engine import _translate_dow


@pytest.mark.parametrize(
    "unix_dow,apsched_dow",
    [
        ("0", "6"),          # Sun
        ("7", "6"),          # Sun alt spelling
        ("1", "0"),          # Mon
        ("6", "5"),          # Sat
        ("1-5", "0-4"),      # Mon-Fri
        ("1,3,5", "0,2,4"),  # Mon/Wed/Fri
        ("0,6", "6,5"),      # Sun+Sat (weekend)
        ("1,2,3,4,5,6,0", "0,1,2,3,4,5,6"),  # all 7
        ("*", "*"),
        ("?", "?"),
        ("mon-fri", "mon-fri"),  # named values pass through
        ("sun", "sun"),
        ("*/2", "*/2"),      # step over whole range
    ],
)
def test_translation_mapping(unix_dow, apsched_dow):
    assert _translate_dow(unix_dow) == apsched_dow


def _next_fires(trigger, start, count=3):
    out = []
    cur = start
    for _ in range(count):
        cur = trigger.get_next_fire_time(None, cur)
        if cur is None:
            break
        out.append(cur.strftime("%a"))
        cur = cur + timedelta(seconds=1)
    return out


def test_sunday_actually_fires_sunday():
    """`day_of_week="0"` (Unix Sunday) must fire on Sunday after translation."""
    tz = pytz.timezone("UTC")
    base = tz.localize(datetime(2026, 12, 14, 0, 0))  # Mon
    dow = _translate_dow("0")
    trig = CronTrigger(hour=9, minute=0, day_of_week=dow, timezone=tz)
    fires = _next_fires(trig, base, count=3)
    assert fires == ["Sun", "Sun", "Sun"]


def test_mon_to_fri_actually_fires_mon_to_fri():
    """`day_of_week="1-5"` (Unix Mon-Fri) must fire on weekdays after translation."""
    tz = pytz.timezone("UTC")
    base = tz.localize(datetime(2026, 12, 14, 0, 0))  # Mon
    dow = _translate_dow("1-5")
    trig = CronTrigger(hour=9, minute=0, day_of_week=dow, timezone=tz)
    fires = _next_fires(trig, base, count=5)
    assert fires == ["Mon", "Tue", "Wed", "Thu", "Fri"]


def test_weekend_actually_fires_weekend():
    tz = pytz.timezone("UTC")
    base = tz.localize(datetime(2026, 12, 14, 0, 0))  # Mon
    dow = _translate_dow("0,6")  # Sun + Sat Unix
    trig = CronTrigger(hour=9, minute=0, day_of_week=dow, timezone=tz)
    fires = _next_fires(trig, base, count=4)
    assert fires == ["Sat", "Sun", "Sat", "Sun"]


def test_named_values_still_correct():
    """`mon-fri` (named) bypasses translation and must still fire Mon-Fri."""
    tz = pytz.timezone("UTC")
    base = tz.localize(datetime(2026, 12, 14, 0, 0))
    dow = _translate_dow("mon-fri")
    trig = CronTrigger(hour=9, minute=0, day_of_week=dow, timezone=tz)
    fires = _next_fires(trig, base, count=5)
    assert fires == ["Mon", "Tue", "Wed", "Thu", "Fri"]


def test_build_trigger_translates_day_of_week():
    """Full `_build_trigger` integration: Unix '0' should fire Sunday."""
    from scheduler.engine import _build_trigger

    tz = pytz.timezone("UTC")
    cfg = {"type": "cron", "hour": 9, "minute": 0, "day_of_week": "0"}
    trig = _build_trigger(cfg)
    base = tz.localize(datetime(2026, 12, 14, 0, 0))
    nxt = trig.get_next_fire_time(None, base)
    assert nxt.strftime("%a") == "Sun"
