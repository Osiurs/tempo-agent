"""Memory tools — per-activity short-term memory AND persistent personal memory for Assistant Chat."""
from __future__ import annotations

from agent.context import current_activity_id, in_assistant_chat
from agent.tools import tool
from core import db


@tool(
    name="remember_info",
    description=(
        "Lưu ghi nhớ cho lần sau: khi chạy trong công việc tự động sẽ lưu trí nhớ của công việc đó (tránh báo trùng); "
        "khi trò chuyện trực tiếp với Trợ lý sẽ lưu vào Trí nhớ cá nhân lâu dài (sở thích, thành phố, thói quen, ghi chú quan trọng của người dùng)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "note": {
                "type": "string",
                "description": "Nội dung ngắn gọn cần ghi nhớ (tối đa 3000 ký tự)",
            },
            "append": {
                "type": "boolean",
                "description": "True để nối thêm vào trí nhớ hiện có, False để ghi đè hoàn toàn",
                "default": True,
            },
        },
        "required": ["note"],
    },
)
def remember_info(note: str, append: bool | None = None) -> dict:
    aid = current_activity_id.get()
    text = str(note or "").strip()
    if not text:
        return {"ok": False, "error": "Nội dung cần ghi nhớ không được để trống."}
    if aid and aid > 0:
        eff_append = bool(append) if append is not None else False
        saved = db.set_activity_memory(aid, text, append=eff_append)
        return {"ok": True, "scope": "activity", "activity_id": aid, "saved_chars": len(saved.get("content") or "")}
    if in_assistant_chat.get():
        eff_append = bool(append) if append is not None else True
        saved = db.set_assistant_memory(text, append=eff_append)
        return {"ok": True, "scope": "assistant_personal", "saved_chars": len(saved.get("content") or "")}
    # Dry-run or unattached context: simulate without polluting DB
    return {"ok": True, "simulated": True, "saved_chars": len(text)}


@tool(
    name="recall_info",
    description="Đọc lại thông tin đã ghi nhớ trước đó (trí nhớ công việc hoặc trí nhớ cá nhân của người dùng).",
    parameters={
        "type": "object",
        "properties": {},
    },
)
def recall_info() -> dict:
    aid = current_activity_id.get()
    if aid and aid > 0:
        mem = db.get_activity_memory(aid)
        if not mem or not mem.get("content"):
            return {"ok": True, "scope": "activity", "content": "", "updated_at": None}
        return {
            "ok": True,
            "scope": "activity",
            "content": mem["content"],
            "updated_at": mem.get("updated_at"),
        }
    if in_assistant_chat.get():
        mem = db.get_assistant_memory()
        if not mem or not mem.get("content"):
            return {"ok": True, "scope": "assistant_personal", "content": "", "updated_at": None}
        return {
            "ok": True,
            "scope": "assistant_personal",
            "content": mem["content"],
            "updated_at": mem.get("updated_at"),
        }
    return {"ok": True, "content": "", "note": "Đang ở chế độ chạy thử (chưa có trí nhớ lưu trữ)."}
