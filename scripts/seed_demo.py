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
    general = db.get_profile_by_name("General")
    general_id = general["id"] if general else ensure_profile(
        "Chung",
        description="Các hoạt động tự động chạy cả ngày khi được bật",
        time_window=None,                     # 24/7
    )
    ensure_activity(
        general_id,
        "Điểm tin nổi bật buổi sáng",
        description="Đọc trang tin tức tiếng Việt mỗi sáng và tóm tắt ngắn gọn",
        prompt="Đọc tin mới trên VnExpress và tóm tắt 5 tin đáng chú ý nhất bằng tiếng Việt thật ngắn gọn, dễ đọc.",
        trigger_type="schedule",
        trigger_config={"type": "cron", "hour": 7, "minute": 0, "day_of_week": "*"},
        tools=["rss_fetch"],
    )
    ensure_activity(
        general_id,
        "Thống kê ghi chú đã lưu",
        description="Kiểm tra tủ ghi chú của Tempo mỗi giờ",
        prompt="Xem danh sách các tệp ghi chú đã lưu trong Tủ ghi chú của Tempo và báo cáo tổng số lượng tệp hiện có.",
        trigger_type="schedule",
        trigger_config={"type": "interval", "hours": 1},
        tools=["list_directory"],
    )

    # ----- Profile 2: nhóm "Công việc", có khung giờ hành chính tuỳ chọn -----
    work = db.get_profile_by_name("Work")
    work_id = work["id"] if work else ensure_profile(
        "Công việc",
        description="Các hoạt động hỗ trợ công việc trong giờ hành chính",
        time_window={"start": "09:00", "end": "18:00",
                     "days": [1, 2, 3, 4, 5]},
    )
    ensure_activity(
        work_id,
        "Ghi chú đầu ngày làm việc",
        description="Tạo bản ghi chú 3 mục ưu tiên vào mỗi sáng ngày làm việc",
        prompt="Tạo bản ghi chú ngày hôm nay trong Tủ ghi chú của Tempo với tiêu đề ngày mới và 3 mục ưu tiên cần hoàn thành.",
        trigger_type="schedule",
        trigger_config={"type": "cron", "hour": 9, "minute": 15, "day_of_week": "mon-fri"},
        tools=["write_file"],
    )

    # ----- Profile 3: nhóm "Cá nhân" — tạm tắt mặc định -----
    personal = db.get_profile_by_name("Personal")
    personal_id = personal["id"] if personal else ensure_profile(
        "Cá nhân",
        description="Các nhắc nhở sức khoẻ & cá nhân, bật khi bạn muốn",
        time_window=None,
        enabled=False,                        # bật thủ công khi muốn
    )
    ensure_activity(
        personal_id,
        "Nhắc nghỉ ngơi thư giãn mắt",
        description="Nhắc đứng dậy vận động và nghỉ mắt mỗi 2 giờ",
        prompt="Gửi thông báo nhắc nhở lên màn hình với nội dung: 'Đã đến giờ nghỉ ngơi 5 phút, thư giãn mắt và uống nước nhé!'.",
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
