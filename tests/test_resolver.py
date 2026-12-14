"""Tests for profile activation resolver."""
from datetime import datetime

from scheduler.resolver import is_in_window, is_profile_active


def test_no_window_is_always_active():
    """A profile without time_window is 24/7."""
    assert is_in_window(datetime(2026, 12, 15, 3, 0), None)
    assert is_in_window(datetime(2026, 12, 13, 23, 59), None)
    assert is_in_window(datetime(2026, 12, 15, 12, 0), {})


def test_simple_window():
    w = {"start": "09:00", "end": "18:00", "days": [1, 2, 3, 4, 5]}
    assert is_in_window(datetime(2026, 12, 15, 10, 0), w)      # Tue 10am
    assert not is_in_window(datetime(2026, 12, 15, 20, 0), w)  # Tue 8pm
    assert not is_in_window(datetime(2026, 12, 13, 10, 0), w)  # Sun


def test_overnight_window():
    w = {"start": "22:00", "end": "06:00", "days": [1, 2, 3, 4, 5, 6, 7]}
    assert is_in_window(datetime(2026, 12, 15, 23, 0), w)
    assert is_in_window(datetime(2026, 12, 15, 2, 0), w)
    assert not is_in_window(datetime(2026, 12, 15, 10, 0), w)


def test_default_days():
    w = {"start": "08:00", "end": "17:00"}
    assert is_in_window(datetime(2026, 12, 13, 10, 0), w)      # Sunday included


def test_disabled_profile_never_active():
    assert not is_profile_active({"enabled": False, "time_window": None})
    assert not is_profile_active({"enabled": False,
                                   "time_window": {"start": "00:00", "end": "23:59"}})


def test_enabled_without_window_is_always_active():
    assert is_profile_active({"enabled": True, "time_window": None},
                              datetime(2026, 12, 14, 4, 0))
