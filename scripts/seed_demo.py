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
        description="Các hoạt động tự động chạy 24/7 khi được bật",
        time_window=None,                     # 24/7
    )
    ensure_activity(
        general,
        "Kiểm tra sức khoẻ API",
        description="Gọi 1 địa chỉ web mỗi 15 phút để theo dõi hoạt động",
        prompt="Gọi GET https://httpbin.org/status/200 và ghi lại kết quả phản hồi.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "minutes": 15},
        tools=["http_get"],
    )
    ensure_activity(
        general,
        "Thống kê ghi chú đã lưu",
        description="Kiểm tra thư mục ghi chú notes/ mỗi giờ",
        prompt="Liệt kê tất cả tệp trong ./storage/notes/ và báo cáo tổng số lượng tệp hiện có.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "hours": 1},
        tools=["list_directory"],
    )

    # ----- Profile 2: nhóm "Work", có khung giờ hành chính tuỳ chọn -----
    work = ensure_profile(
        "Work",
        description="Các hoạt động liên quan đến công việc trong giờ hành chính",
        time_window={"start": "09:00", "end": "18:00",    # optional
                     "days": [1, 2, 3, 4, 5]},
    )
    ensure_activity(
        work,
        "Ghi chú đầu ngày làm việc",
        description="Tạo tệp ghi chú mới vào mỗi sáng ngày làm việc",
        prompt="Tạo tệp notes-YYYY-MM-DD.md trong ./storage/notes/ với tiêu đề ngày hôm nay và 3 mục ưu tiên.",
        trigger_type="schedule",
        trigger_config={"type": "cron", "hour": 9, "minute": 15, "day_of_week": "mon-fri"},
        tools=["write_file"],
    )

    # ----- Profile 3: nhóm "Personal" — tạm tắt mặc định -----
    personal = ensure_profile(
        "Personal",
        description="Các hoạt động cá nhân, bật thủ công khi cần",
        time_window=None,
        enabled=False,                        # bật thủ công khi muốn
    )
    ensure_activity(
        personal,
        "Nhắc nghỉ ngơi thư giãn mắt",
        description="Nhắc đứng dậy vận động và nghỉ mắt mỗi 2 giờ",
        prompt="Hiện thông báo bằng desktop_notify với nội dung: 'Đã đến giờ nghỉ ngơi 5 phút và uống nước!'.",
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
