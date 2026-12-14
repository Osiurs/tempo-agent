"""Built-in activity templates. Pure data — the UI picks one and prefills
the activity form, user clicks save."""
from __future__ import annotations

TEMPLATES: list[dict] = [
    {
        "id": "reminder-water",
        "icon": "ph-drop",
        "category": "Sức khoẻ",
        "name": "Nhắc uống nước",
        "description": "Mỗi 2 giờ trong giờ làm việc, gửi lời nhắc uống nước.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "8-18/2",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Viết một lời nhắc ngắn (1 câu) khuyến khích tôi uống nước. "
                  "Giọng thân thiện, có thể kèm emoji. Rồi log lại bằng tool log_message.",
        "tools": ["log_message"],
    },
    {
        "id": "daily-note",
        "icon": "ph-notepad",
        "category": "Công việc",
        "name": "Ghi chú hằng ngày",
        "description": "Mỗi 8h sáng, tạo file notes-YYYY-MM-DD.txt với tiêu đề ngày hôm nay.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "8",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Tạo file ./storage/notes/notes-YYYY-MM-DD.txt (YYYY-MM-DD là ngày hôm nay) "
                  "với nội dung là một tiêu đề markdown '# Ngày DD/MM/YYYY' và ba mục trống: "
                  "## Việc cần làm, ## Việc đã làm, ## Suy nghĩ. Dùng tool write_file.",
        "tools": ["write_file", "log_message"],
    },
    {
        "id": "backup-notes",
        "icon": "ph-cloud-arrow-up",
        "category": "Dữ liệu",
        "name": "Backup thư mục notes",
        "description": "Mỗi giờ liệt kê và log số lượng file trong ./storage/notes/.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "*",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Liệt kê tất cả file trong ./storage/notes/ bằng list_directory, "
                  "rồi log số lượng file tìm được bằng log_message.",
        "tools": ["list_directory", "log_message"],
    },
    {
        "id": "health-check",
        "icon": "ph-heartbeat",
        "category": "Giám sát",
        "name": "Health check API",
        "description": "Mỗi 15 phút gọi endpoint và log status code.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/15", "hour": "*",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Gọi GET https://httpbin.org/status/200 bằng http_get, "
                  "rồi log kết quả (status code) bằng log_message.",
        "tools": ["http_get", "log_message"],
    },
    {
        "id": "weekly-review",
        "icon": "ph-chart-line-up",
        "category": "Công việc",
        "name": "Review cuối tuần",
        "description": "Mỗi Chủ nhật 20h, tạo file review-YYYY-WW.md với template review tuần.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "20",
                           "day": "*", "month": "*", "day_of_week": "0"},
        "prompt": "Tạo file ./storage/reviews/review-YYYY-WW.md (WW là tuần hiện tại) "
                  "với các mục: ## Thành tựu, ## Chưa xong, ## Học được gì, ## Tuần tới. "
                  "Để trống nội dung dưới mỗi mục. Dùng write_file.",
        "tools": ["write_file", "log_message"],
    },
    {
        "id": "morning-briefing",
        "icon": "ph-sun",
        "category": "Cá nhân",
        "name": "Lời chào buổi sáng",
        "description": "Mỗi 7h sáng, log một câu chào + nhắc lịch trong ngày.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "7",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Viết một lời chào buổi sáng ngắn gọn (2-3 câu) kèm một câu nhắc "
                  "nhẹ nhàng về việc lên kế hoạch ngày mới. Log bằng log_message.",
        "tools": ["log_message"],
    },
    {
        "id": "lunch-reminder",
        "icon": "ph-fork-knife",
        "category": "Sức khoẻ",
        "name": "Nhắc nghỉ trưa",
        "description": "Mỗi 12h trưa (T2–T6), nhắc nghỉ ăn trưa và tránh màn hình.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "12",
                           "day": "*", "month": "*", "day_of_week": "1-5"},
        "prompt": "Viết một lời nhắc ngắn (1-2 câu) về việc nghỉ trưa, ăn uống, "
                  "tránh màn hình trong 30 phút. Log bằng log_message.",
        "tools": ["log_message"],
    },
    {
        "id": "ping-url",
        "icon": "ph-globe",
        "category": "Giám sát",
        "name": "Ping URL cố định",
        "description": "Mẫu — đổi URL trong prompt để monitor service của bạn.",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "*/10", "hour": "*",
                           "day": "*", "month": "*", "day_of_week": "*"},
        "prompt": "Gọi GET https://example.com/health bằng http_get. "
                  "Nếu status != 200, log cảnh báo bằng log_message.",
        "tools": ["http_get", "log_message"],
    },
]


def by_id(tid: str) -> dict | None:
    for t in TEMPLATES:
        if t["id"] == tid:
            return t
    return None
