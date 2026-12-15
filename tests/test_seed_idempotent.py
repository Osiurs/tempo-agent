"""Tests for seed idempotency and the dedupe cleanup script."""
from __future__ import annotations

import pytest

from core import db
from core.config import config


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Point the shared config at a fresh SQLite file for this test."""
    db_file = tmp_path / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_file))
    db.init_db()
    yield db_file


def test_seed_idempotent(temp_db):
    """Running the seed script twice must not create duplicates."""
    from scripts import seed_demo

    seed_demo.main()
    first_profiles = db.list_profiles()
    first_activities = db.list_activities()

    seed_demo.main()
    second_profiles = db.list_profiles()
    second_activities = db.list_activities()

    assert len(first_profiles) == 3
    assert len(second_profiles) == 3
    # Same names, same ids — no new rows
    assert [p["id"] for p in first_profiles] == [p["id"] for p in second_profiles]
    assert [p["name"] for p in first_profiles] == [p["name"] for p in second_profiles]

    assert len(first_activities) == 4
    assert len(second_activities) == 4
    assert [a["id"] for a in first_activities] == [a["id"] for a in second_activities]


def test_dedupe_merges_existing_duplicates(temp_db):
    """Simulate a DB that already has duplicate profiles and verify dedupe collapses them."""
    from scripts import dedupe_profiles

    # Create 3 profiles named "Work", each with an activity named "Daily note".
    profile_ids = []
    for _ in range(3):
        pid = db.create_profile(name="Work", description="dup", time_window=None)
        db.create_activity(
            profile_id=pid,
            name="Daily note",
            prompt="x",
            trigger_type="manual",
        )
        profile_ids.append(pid)

    # One more uniquely-named profile should be left alone.
    other = db.create_profile(name="Personal", description="unique", time_window=None)
    db.create_activity(
        profile_id=other,
        name="Reminder",
        prompt="x",
        trigger_type="manual",
    )

    # Create an execution on one of the duplicate activities so we can verify the
    # re-point behaviour afterwards.
    dup_activity = db.list_activities(profile_id=profile_ids[-1])[0]
    exec_id = db.create_execution(dup_activity["id"])

    dedupe_profiles.dedupe(dry_run=False)

    remaining = db.list_profiles()
    assert len(remaining) == 2
    assert sorted(p["name"] for p in remaining) == ["Personal", "Work"]

    # Work profile should keep exactly one "Daily note" activity, the oldest id.
    work = next(p for p in remaining if p["name"] == "Work")
    assert work["id"] == profile_ids[0]
    work_activities = db.list_activities(profile_id=work["id"])
    assert len(work_activities) == 1
    assert work_activities[0]["name"] == "Daily note"

    # The execution should now point at the surviving activity, not the deleted one.
    with db.connect() as conn:
        row = conn.execute(
            "SELECT activity_id FROM executions WHERE id = ?", (exec_id,)
        ).fetchone()
    assert row["activity_id"] == work_activities[0]["id"]


def test_dedupe_dry_run_changes_nothing(temp_db):
    """`--dry-run` should log what it would do without writing to the DB."""
    from scripts import dedupe_profiles

    db.create_profile(name="Dup", description="a", time_window=None)
    db.create_profile(name="Dup", description="b", time_window=None)

    before = len(db.list_profiles())
    dedupe_profiles.dedupe(dry_run=True)
    after = len(db.list_profiles())
    assert before == after == 2
