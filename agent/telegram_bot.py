"""Two-way Telegram Assistant — lets non-tech users chat with their Telegram bot
to list activities, trigger runs, approve drafts, or create new automations from
plain Vietnamese sentences while on the go.

Security:
- Strictly restricted to the `default_chat_id` configured on the enabled Telegram
  connector. Messages from any other chat_id are ignored.
- Lightweight async long-polling loop; only runs when `TELEGRAM_TWO_WAY == "1"` in
  the `settings` table.
"""
from __future__ import annotations

import asyncio
import logging
import re

import httpx

from agent import tools as tool_registry
from agent.activity_wizard import propose_activity
from agent.runner import execute_approved_action, run_activity
from core import connectors as conn_db, db
from scheduler.engine import get_vacation_state, notify_scheduler_reload

logger = logging.getLogger(__name__)

SETTING_KEY = "TELEGRAM_TWO_WAY"


def is_two_way_enabled() -> bool:
    try:
        return (db.get_setting(SETTING_KEY) or "0") == "1"
    except Exception:
        return False


def validate_two_way_ready() -> tuple[bool, str]:
    """Ensure an enabled Telegram connector has both bot_token and default_chat_id (S2)."""
    tg_list = conn_db.list_by_type("telegram", enabled_only=True)
    if not tg_list:
        return False, "Chưa có kết nối Telegram nào đang bật. Hãy thêm kết nối Telegram trước."
    for row in tg_list:
        creds = row.get("credentials") or {}
        if str(creds.get("bot_token") or "").strip() and str(creds.get("default_chat_id") or "").strip():
            return True, ""
    return (
        False,
        "Kết nối Telegram chưa có Chat ID mặc định (default_chat_id). "
        "Hãy bấm Sửa kết nối Telegram → bấm 'Tự tìm Chat ID' rồi lưu trước khi bật Chat 2 chiều.",
    )


def set_two_way_enabled(enabled: bool) -> bool:
    db.set_settings({SETTING_KEY: "1" if enabled else "0"})
    sync_poller_state()
    return enabled


def _has_schedule_intent(msg: str) -> bool:
    """Return True when a message asks to schedule/automate a recurring or future task
    rather than asking an immediate question or direct assistant request."""
    from core.natural_cron import _extract_time_of_day, _strip_accents, parse_natural_cron, parse_natural_schedule

    plain = re.sub(r"\s+", " ", _strip_accents((msg or "").lower())).strip()
    if not plain:
        return False

    explicit_sched_phrases = (
        "len lich", "dat lich", "hen gio", "tao cong viec", "tao viec",
        "tu dong ", "nhac toi", "nhac minh", "remind me", "schedule ",
    )
    if any(p in plain for p in explicit_sched_phrases):
        return True

    if parse_natural_cron(msg).get("ok"):
        return True

    sched = parse_natural_schedule(msg)
    if sched.get("ok") and sched.get("kind") == "date":
        if "(sau " in str(sched.get("human_vi") or ""):
            return True
        if _extract_time_of_day(plain) is not None:
            return True

    return False


async def _create_paused_telegram_draft(msg: str) -> str:
    proposal = await propose_activity(msg)
    if not proposal.get("ok"):
        return f"🤔 Tôi chưa hiểu rõ yêu cầu: {proposal.get('error')}"

    profiles = db.list_profiles()
    pid = profiles[0]["id"] if profiles else db.create_profile("Mặc định", description="Nhóm công việc tự động 24/7")
    aid = db.create_activity(
        profile_id=pid,
        name=proposal["name"],
        description=proposal.get("description") or "",
        prompt=proposal["prompt"],
        trigger_type=proposal["trigger_type"],
        trigger_config=proposal["trigger_config"] or {},
        tools=proposal["tools"],
        enabled=False,
    )
    notify_scheduler_reload()
    sched = proposal.get("schedule_vi") or "Chạy khi bấm nút"
    tools_str = ", ".join(proposal.get("tool_labels") or []) or "Trả lời trực tiếp"
    warn_lines = ""
    if proposal.get("missing_connectors"):
        warn_lines = f"\n⚠️ Lưu ý: Chưa kết nối {', '.join(proposal['missing_connectors'])}."
    return (
        f"✨ Đã tạo bản nháp công việc mới #{aid}: {proposal['name']} (đang tạm tắt để an toàn)\n"
        f"• Lịch chạy: {sched}\n"
        f"• Công cụ: {tools_str}{warn_lines}\n\n"
        f"👉 Gõ /enable {aid} để bật chạy tự động, hoặc /run {aid} để chạy thử ngay!"
    )


async def handle_telegram_message(text: str, chat_id: str, allowed_chat_id: str) -> str | None:
    """Process one incoming Telegram text message. Returns reply text or None if unauthorized."""
    if not allowed_chat_id or str(chat_id).strip() != str(allowed_chat_id).strip():
        return None

    msg = (text or "").strip()
    if not msg:
        return None

    low = msg.lower()

    if low in ("/start", "/help", "help", "tro giup", "trợ giúp"):
        return (
            "👋 Xin chào! Tôi là trợ lý Tempo của bạn.\n\n"
            "• Nhắn câu hỏi hoặc yêu cầu bất kỳ (VD: \"Thời tiết Hà Nội hôm nay thế nào?\", \"Đọc file báo cáo trên máy tính\") → Tôi trả lời ngay!\n"
            "• Nhắn câu có lịch hẹn (VD: \"Mỗi sáng 7h báo thời tiết qua Telegram\", \"Sau 20 phút nữa nhắc mình tắt bếp\") → Tôi tạo công việc hẹn giờ!\n\n"
            "Lệnh nhanh:\n"
            "• /ask <câu hỏi> — Hỏi trực tiếp trợ lý ngay lập tức\n"
            "• /schedule <mô tả> — Tạo bản nháp công việc tự động\n"
            "• /list — Xem danh sách công việc\n"
            "• /run <số> — Chạy thử ngay một việc (VD: /run 1)\n"
            "• /enable <số> — Bật chạy tự động một việc\n"
            "• /disable <số> — Tạm tắt một việc\n"
            "• /status — Xem tình trạng hôm nay & bản nháp chờ duyệt\n"
            "• /approve <số> — Duyệt & gửi bản nháp\n"
            "• /reject <số> — Huỷ bản nháp"
        )

    if low.startswith("/list") or low in ("danh sach", "danh sách"):
        acts = db.list_activities()
        if not acts:
            return "📭 Bạn chưa có công việc tự động nào. Hãy nhắn trực tiếp 1 câu mô tả việc bạn muốn làm để tôi tạo giúp nhé!"
        lines = ["📋 Danh sách công việc của bạn:"]
        for a in acts[:25]:
            dot = "🟢" if a.get("enabled") else "⚪"
            lines.append(f"{dot} #{a['id']} — {a['name']}")
        lines.append("\nGõ /run <số> để chạy thử, /enable <số> để bật, /disable <số> để tạm tắt.")
        return "\n".join(lines)

    if low.startswith("/status"):
        acts = db.list_activities()
        enabled_cnt = sum(1 for a in acts if a.get("enabled"))
        pending = db.list_pending_approvals(status="pending")
        vac = get_vacation_state()
        lines = [
            "📊 Tình trạng Tempo:",
            f"• Công việc đang bật: {enabled_cnt} / {len(acts)}",
            f"• Chế độ tạm nghỉ: {'Đang tạm dừng' if vac['paused'] else 'Đang hoạt động bình thường'}",
            f"• Bản nháp chờ duyệt: {len(pending)}",
        ]
        for p in pending[:5]:
            lines.append(f"  ✋ #{p['id']} ({p.get('activity_name') or p['tool_name']}) — gõ /approve {p['id']} để gửi")
        return "\n".join(lines)

    m_en = re.match(r"^/enable\s+#?(\d+)\b", low)
    if m_en:
        aid = int(m_en.group(1))
        act = db.get_activity(aid)
        if not act:
            return f"❌ Không tìm thấy công việc #{aid}. Gõ /list để xem danh sách."
        db.update_activity(aid, enabled=True)
        notify_scheduler_reload()
        return f"🟢 Đã bật lịch chạy tự động cho #{aid}: {act['name']}."

    m_dis = re.match(r"^/disable\s+#?(\d+)\b", low)
    if m_dis:
        aid = int(m_dis.group(1))
        act = db.get_activity(aid)
        if not act:
            return f"❌ Không tìm thấy công việc #{aid}. Gõ /list để xem danh sách."
        db.update_activity(aid, enabled=False)
        notify_scheduler_reload()
        return f"⚪ Đã tạm tắt công việc #{aid}: {act['name']}."

    m_run = re.match(r"^/run\s+#?(\d+)\b", low)
    if m_run:
        aid = int(m_run.group(1))
        act = db.get_activity(aid)
        if not act:
            return f"❌ Không tìm thấy công việc #{aid}. Gõ /list để xem danh sách."
        tool_registry.load_builtin_tools()
        res = await run_activity(aid, force=True)
        st = res.get("status")
        if st == "success":
            out = str(res.get("output") or "(Hoàn tất)").strip()
            return f"✅ Đã chạy xong '{act['name']}':\n\n{out[:3000]}"
        return f"⚠️ Chạy '{act['name']}' kết thúc với trạng thái {st}: {res.get('error') or res.get('reason') or ''}"

    m_app = re.match(r"^/approve\s+#?(\d+)\b", low)
    if m_app:
        ap_id = int(m_app.group(1))
        res = await execute_approved_action(ap_id)
        if res.get("ok"):
            return f"✅ Đã duyệt và gửi thành công bản nháp #{ap_id}!"
        return f"❌ Không gửi được bản nháp #{ap_id}: {res.get('error')}"

    m_rej = re.match(r"^/reject\s+#?(\d+)\b", low)
    if m_rej:
        ap_id = int(m_rej.group(1))
        ok = db.resolve_pending_approval(ap_id, "rejected")
        return f"🗑 Đã huỷ bản nháp #{ap_id}." if ok else f"Không tìm thấy bản nháp #{ap_id}."

    m_sched = re.match(r"^/(?:schedule|create)\s+(.+)$", msg, flags=re.IGNORECASE | re.DOTALL)
    if m_sched:
        return await _create_paused_telegram_draft(m_sched.group(1).strip())

    m_ask = re.match(r"^/(?:ask|chat)\s+(.+)$", msg, flags=re.IGNORECASE | re.DOTALL)
    if m_ask:
        from agent.assistant import run_assistant_turn
        res = await run_assistant_turn(m_ask.group(1).strip(), require_approval=False)
        if res.get("ok"):
            return str(res.get("output") or "✅ Hoàn tất.")[:3900]
        return f"⚠️ {res.get('error') or 'Trợ lý chưa thể xử lý yêu cầu này.'}"

    # Scheduled / recurring automation sentence -> create paused draft (S1 security)
    if _has_schedule_intent(msg):
        return await _create_paused_telegram_draft(msg)

    # Immediate question or everyday request -> execute assistant right away!
    from agent.assistant import run_assistant_turn
    res = await run_assistant_turn(msg, require_approval=False)
    if res.get("ok"):
        return str(res.get("output") or "✅ Hoàn tất.")[:3900]
    return f"⚠️ {res.get('error') or 'Trợ lý chưa thể xử lý yêu cầu này.'}"


_MAX_CONSECUTIVE_POLL_ERRORS = 3


class TelegramBotPoller:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._offset = 0
        self._consecutive_errors = 0
        self._error_notified = False

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._stop.clear()
        self._task = loop.create_task(self._loop())

    def stop(self) -> None:
        self._stop.set()
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    def _record_poll_success(self) -> None:
        self._consecutive_errors = 0
        self._error_notified = False

    def _record_poll_error(self, detail: str) -> float:
        """Increment consecutive error counter, emit 1 in-app alert at threshold, return backoff seconds."""
        self._consecutive_errors += 1
        if self._consecutive_errors >= _MAX_CONSECUTIVE_POLL_ERRORS and not self._error_notified:
            self._error_notified = True
            try:
                db.create_notification(
                    title="Bot Telegram 2 chiều bị gián đoạn kết nối",
                    body=(
                        f"Bot gặp lỗi {self._consecutive_errors} lần liên tiếp ({detail[:200]}). "
                        "Hãy kiểm tra lại Bot Token hoặc Webhook trong trang Kết nối ứng dụng."
                    ),
                    level="error",
                    source="telegram",
                )
            except Exception:
                pass
        return min(60.0, 8.0 * (2 ** min(self._consecutive_errors - 1, 3)))

    async def _loop(self) -> None:
        logger.info("Telegram 2-way assistant poller active")
        while not self._stop.is_set():
            if not is_two_way_enabled():
                await asyncio.sleep(5.0)
                continue
            tg_list = conn_db.list_by_type("telegram", enabled_only=True)
            creds = tg_list[0]["credentials"] if tg_list else {}
            token = str(creds.get("bot_token") or "").strip()
            allowed_chat = str(creds.get("default_chat_id") or "").strip()
            if not token or not allowed_chat:
                await asyncio.sleep(8.0)
                continue
            try:
                async with httpx.AsyncClient(timeout=25.0) as client:
                    r = await client.get(
                        f"https://api.telegram.org/bot{token}/getUpdates",
                        params={"offset": self._offset, "timeout": 15, "allowed_updates": '["message"]'},
                    )
                    if r.status_code == 200:
                        self._record_poll_success()
                        for upd in (r.json().get("result") or []):
                            uid = int(upd.get("update_id") or 0)
                            if uid >= self._offset:
                                self._offset = uid + 1
                            msg = upd.get("message") or {}
                            cid = str((msg.get("chat") or {}).get("id") or "")
                            txt = msg.get("text") or ""
                            if txt and cid:
                                reply = await handle_telegram_message(txt, cid, allowed_chat)
                                if reply:
                                    await client.post(
                                        f"https://api.telegram.org/bot{token}/sendMessage",
                                        json={"chat_id": cid, "text": reply[:4000]},
                                    )
                    else:
                        backoff = self._record_poll_error(f"HTTP {r.status_code}: {r.text[:120]}")
                        await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Telegram poll cycle warning: %s", exc)
                backoff = self._record_poll_error(str(exc))
                await asyncio.sleep(backoff)


_poller = TelegramBotPoller()


def sync_poller_state() -> None:
    if is_two_way_enabled():
        _poller.start()
    else:
        _poller.stop()


def stop_poller() -> None:
    _poller.stop()
