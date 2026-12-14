"""Seed the DB with example profiles + activities for quick demo.

Demonstrates:
  - Profiles as pure activity groups (24/7)
  - Profiles with optional time window
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import db


def main() -> None:
    db.init_db()

    # ----- Profile 1: nhóm hoạt động chung, không giới hạn giờ -----
    general = db.create_profile(
        name="General",
        description="Cac hoat dong chay 24/7 khi enable",
        time_window=None,                     # 24/7
    )
    db.create_activity(
        profile_id=general,
        name="Health check API",
        description="Goi 1 endpoint moi 15 phut de monitor",
        prompt="Goi GET https://httpbin.org/status/200 va log ket qua.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "minutes": 15},
        tools=["http_get", "log_message"],
    )
    db.create_activity(
        profile_id=general,
        name="Backup notes",
        description="Backup thu muc notes/ moi gio",
        prompt="Liet ke tat ca file trong ./storage/notes/ va log so luong.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "hours": 1},
        tools=["list_directory", "log_message"],
    )

    # ----- Profile 2: nhom "Work", co the them time window tuy chon -----
    work = db.create_profile(
        name="Work",
        description="Cac hoat dong lien quan den cong viec",
        time_window={"start": "09:00", "end": "18:00",    # optional
                     "days": [1, 2, 3, 4, 5]},
    )
    db.create_activity(
        profile_id=work,
        name="Daily note",
        description="Tao file ghi chu moi ngay lam viec",
        prompt="Tao file notes-YYYY-MM-DD.txt trong ./storage/notes/ voi tieu de ngay hom nay.",
        trigger_type="schedule",
        trigger_config={"type": "cron", "hour": 9, "minute": 15, "day_of_week": "mon-fri"},
        tools=["write_file"],
    )

    # ----- Profile 3: nhom "Personal" — disabled by default -----
    personal = db.create_profile(
        name="Personal",
        description="Cac hoat dong ca nhan, bat khi can",
        time_window=None,
        enabled=False,                        # bat thu cong khi muon
    )
    db.create_activity(
        profile_id=personal,
        name="Reminder nghi ngoi",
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
