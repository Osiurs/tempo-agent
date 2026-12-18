"""Short-term per-activity memory tools — prevents duplicate notifications across runs."""
from __future__ import annotations

from agent.context import current_activity_id
from agent.tools import tool
from core import db


@tool(
    name="remember_info",
    description=(
        "Lưu ghi nhớ ngắn hạn cho lần chạy tiếp theo của công việc này "
        "(chỉ lưu tóm tắt ngắn gọn: tiêu đề/link tin vừa gửi, giá hôm nay, mã email đã báo — "
        "tối đa 3000 ký tự, không dán nguyên bài viết dài) để lần sau không báo trùng lặp."
    ),
    parameters={
        "type": "object",
        "properties": {
            "note": {
                "type": "string",
                "description": "Nội dung ngắn gọn cần nhớ cho lần chạy sau (tối đa 3000 ký tự)",
            },
            "append": {
                "type": "boolean",
                "description": "True để nối thêm vào trí nhớ cũ, False (mặc định) để ghi đè trí nhớ mới nhất",
                "default": False,
            },
        },
        "required": ["note"],
    },
)
def remember_info(note: str, append: bool = False) -> dict:
    aid = current_activity_id.get()
    text = str(note or "").strip()
    if not text:
        return {"ok": False, "error": "Nội dung cần ghi nhớ không được để trống."}
    if not aid or aid <= 0:
        # Dry-run or unattached context: simulate without polluting DB
        return {"ok": True, "simulated": True, "saved_chars": len(text)}
    saved = db.set_activity_memory(aid, text, append=bool(append))
    return {"ok": True, "activity_id": aid, "saved_chars": len(saved.get("content") or "")}


@tool(
    name="recall_info",
    description="Đọc lại thông tin mà công việc này đã ghi nhớ từ lần chạy trước.",
    parameters={
        "type": "object",
        "properties": {},
    },
)
def recall_info() -> dict:
    aid = current_activity_id.get()
    if not aid or aid <= 0:
        return {"ok": True, "content": "", "note": "Đang ở chế độ chạy thử (chưa có trí nhớ lưu trữ)."}
    mem = db.get_activity_memory(aid)
    if not mem or not mem.get("content"):
        return {"ok": True, "content": "", "updated_at": None}
    return {
        "ok": True,
        "content": mem["content"],
        "updated_at": mem.get("updated_at"),
    }
