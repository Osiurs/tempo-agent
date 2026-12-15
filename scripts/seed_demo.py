"""Seed the DB with example profiles + activities for quick demo.

Idempotent: re-running the script won't create duplicates. Profiles match by name,
activities match by (profile_id, name).

Demonstrates:
  - Profiles as pure activity groups (24/7)
  - Profiles with optional time window
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import db


def ensure_profile(name: str, **fields: Any) -> int:
    """Return the id of a profile named `name`, creating it if missing."""
    existing = db.get_profile_by_name(name)
    if existing:
        return existing["id"]
    return db.create_profile(name=name, **fields)


def ensure_activity(profile_id: int, name: str, **fields: Any) -> int:
    """Return the id of an activity (profile_id, name), creating it if missing."""
    existing = db.get_activity_by_name(profile_id, name)
    if existing:
        return existing["id"]
    return db.create_activity(profile_id=profile_id, name=name, **fields)


def main() -> None:
    db.init_db()

    # ----- Profile 1: nhóm hoạt động chung, không giới hạn giờ -----
    general = ensure_profile(
        "General",
        description="Cac hoat dong chay 24/7 khi enable",
        time_window=None,                     # 24/7
    )
    ensure_activity(
        general,
        "Health check API",
        description="Goi 1 endpoint moi 15 phut de monitor",
        prompt="Goi GET https://httpbin.org/status/200 va log ket qua.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "minutes": 15},
        tools=["http_get", "log_message"],
    )
    ensure_activity(
        general,
        "Backup notes",
        description="Backup thu muc notes/ moi gio",
        prompt="Liet ke tat ca file trong ./storage/notes/ va log so luong.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "hours": 1},
        tools=["list_directory", "log_message"],
    )

    # ----- Profile 2: nhom "Work", co the them time window tuy chon -----
    work = ensure_profile(
        "Work",
        description="Cac hoat dong lien quan den cong viec",
        time_window={"start": "09:00", "end": "18:00",    # optional
                     "days": [1, 2, 3, 4, 5]},
    )
    ensure_activity(
        work,
        "Daily note",
        description="Tao file ghi chu moi ngay lam viec",
        prompt="Tao file notes-YYYY-MM-DD.txt trong ./storage/notes/ voi tieu de ngay hom nay.",
        trigger_type="schedule",
        trigger_config={"type": "cron", "hour": 9, "minute": 15, "day_of_week": "mon-fri"},
        tools=["write_file"],
    )

    # ----- Profile 3: nhom "Personal" — disabled by default -----
    personal = ensure_profile(
        "Personal",
        description="Cac hoat dong ca nhan, bat khi can",
        time_window=None,
        enabled=False,                        # bat thu cong khi muon
    )
    ensure_activity(
        personal,
        "Reminder nghi ngoi",
        prompt="Gui thong bao desktop: 'Da den gio nghi 5 phut'.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "hours": 2},
        tools=["desktop_notify"],
    )

    print("Seeded profiles:")
    for p in db.list_profiles():
        window = p["time_window"] or "24/7"
        print(f"  #{p['id']} {p['name']} ({'ON' if p['enabled'] else 'OFF'}): {window}")
    print("\nSeeded activities:")
    for a in db.list_activities():
        print(f"  #{a['id']} [{a['profile_id']}] {a['name']} ({a['trigger_type']}) → {a['tools']}")


if __name__ == "__main__":
    main()
