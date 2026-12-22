"""Interactive Conversational Assistant with real-time streaming & full tool access.

Lets everyday non-technical users chat directly with Tempo like a personal
assistant (ask questions, summarize documents on their paired PC, check weather,
news, or unread emails, draft notes/messages, and optionally gate outbound actions
with human-in-the-loop approval).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator

from agent import tools as tool_registry
from agent.errors import translate_llm_error
from agent.llm import LLMResponse, get_llm
from agent.runner import (
    _APPROVAL_GATED_TOOLS,
    _current_system_prompt,
    format_action_preview_vi,
)
from core import db

logger = logging.getLogger(__name__)

MAX_ASSISTANT_STEPS = 8
PER_TOOL_TIMEOUT_S = 45.0
MAX_HISTORY_TURNS = 10
MAX_HISTORY_CHARS = 6000
MAX_TOOL_RESULT_CHARS = 15000

ASSISTANT_ROLE_PROMPT = """
Additional conversational guidelines:
- You are Tempo, a warm, helpful personal AI assistant designed for everyday users (including non-technical users).
- Explain answers clearly and naturally in friendly Vietnamese (unless the user writes in another language). Avoid raw programming jargon like JSON, cron, webhook, stdout, or stack traces.
- Use available tools proactively whenever the user asks about live information (weather, news, web search, unread emails, Notion/GitHub, exact math via `calculate`, daily checklist via `todo_manage`, reminders/schedules via `schedule_task` / `list_scheduled_tasks`, creating Word/Excel files via `create_office_document`, or files/documents/clipboard/notifications on their paired personal computer via `local_*` tools).
- When the user shares personal preferences, habits, city, or asks you to remember something for future chats, call `remember_info`.
- When the user asks to set a reminder or recurring schedule (e.g. "30 phút nữa nhắc mình...", "Mỗi sáng 7h..."), call `schedule_task` directly so it is scheduled immediately.
- If the user asks to find, check, or read files/disk space on their computer and `local_*` tools are available, use `local_search_files` / `local_list_dir` / `local_read_file`. If no personal computer is paired or online yet, include a clickable link `[Máy tính cá nhân](/machines)` so they can open the pairing page in 1 click (and if suggesting the `📎 Đính kèm tệp / ảnh` button in Chat, note clearly that it attaches individual files up to 8 MB rather than entire folders).
- Files saved in the Tempo vault (Tủ tệp & Ghi chú, on the Web) often live inside subfolders (e.g. `news/tech-2026-12-22.md`). To open one by name, FIRST call `search_files` with the name to get its full path, then `read_file` that path. Do NOT conclude a vault file "không tìm thấy" after only `list_directory` on the root — `list_directory` lists one folder level; use `search_files` (or `list_directory` on the subfolder) before giving up.
- To copy a Tempo vault file onto the user's personal computer: `search_files` → `read_file` the vault path to get its content, then `local_write_file` to the target folder (e.g. `C:\\Users\\...\\Documents`). The file being in the Tempo vault (not on the computer yet) is exactly why it must be read from the vault first, not searched for on the computer.
- When the user asks to "mở", "xem", "bật" or open a file/folder that is already on their computer (e.g. "mở file đó trên máy tôi"), use `local_open_file` with the full path — it opens the document/image in the default app, or opens the folder in File Explorer. Do NOT tell them you have no way to open local files; `local_open_file` is that tool. It only opens files inside allowed folders and refuses program/script files (.exe, .bat, ...).
"""


def _extract_editable_text_for_approval(tool_name: str, args: dict | None) -> str:
    a = args if isinstance(args, dict) else {}
    if tool_name in ("telegram_send_message", "slack_send", "notion_append_text"):
        return str(a.get("text") or "")
    if tool_name == "discord_send":
        return str(a.get("content") or "")
    if tool_name in ("smtp_send_mail", "notion_create_page", "github_create_issue"):
        return str(a.get("body") or "")
    if tool_name in ("write_file", "local_write_file") and a.get("encoding") != "base64":
        return str(a.get("content") or "")
    return ""


def enrich_chat_message_approvals(msg: dict[str, Any]) -> dict[str, Any]:
    """Attach live pending/resolved approval cards to a stored chat message for inline UI actions."""
    out = dict(msg)
    existing = out.get("queued_approvals")
    if isinstance(existing, list) and existing:
        return out
    approvals: list[dict[str, Any]] = []
    for act in (out.get("actions") or []):
        if not isinstance(act, dict):
            continue
        qid = act.get("queued_approval_id")
        if not qid:
            continue
        row = db.get_pending_approval(int(qid))
        if not row:
            continue
        tname = row.get("tool_name") or act.get("tool") or ""
        approvals.append({
            "approval_id": row["id"],
            "tool": tname,
            "label": tool_registry.friendly_tool_label(tname),
            "preview": row.get("preview_text") or "",
            "editable_text": _extract_editable_text_for_approval(tname, row.get("arguments")),
            "status": row.get("status") or "pending",
        })
    out["queued_approvals"] = approvals

    downloads: list[dict[str, Any]] = []
    for act in (out.get("actions") or []):
        if isinstance(act, dict) and act.get("download_url") and act.get("filename"):
            downloads.append({"filename": act["filename"], "download_url": act["download_url"]})
    out["downloads"] = downloads
    return out


def _build_assistant_system_prompt() -> str:
    base = _current_system_prompt() + ASSISTANT_ROLE_PROMPT
    try:
        mem = db.get_assistant_memory()
        if mem and mem.get("content"):
            raw_mem = str(mem["content"]).strip()
            if len(raw_mem) > 2500:
                raw_mem = raw_mem[-2500:]
            base += (
                f"\n[Trí nhớ cá nhân về người dùng (cập nhật {mem.get('updated_at', '')})]:\n"
                f"{raw_mem}\n"
            )
    except Exception:
        pass
    return base


def _load_recent_history(
    max_turns: int = MAX_HISTORY_TURNS,
    max_chars: int = MAX_HISTORY_CHARS,
    thread_id: int | None = None,
) -> list[dict]:
    """Load bounded recent conversation turns from SQLite before adding the new user prompt."""
    rows = db.list_chat_messages(limit=max_turns * 2, thread_id=thread_id)
    picked: list[dict] = []
    used_chars = 0
    for r in reversed(rows):
        txt = str(r.get("content") or "").strip()
        if not txt:
            continue
        role = "assistant" if r.get("role") == "assistant" else "user"
        if used_chars + len(txt) > max_chars and picked:
            break
        picked.append({"role": role, "content": txt})
        used_chars += len(txt)
    picked.reverse()
    return picked


async def _stream_or_fallback_llm(llm: Any, messages: list[dict], tools: list[dict], system: str) -> AsyncIterator[dict]:
    """Use `llm.chat_stream` when available, or gracefully wrap `llm.chat` (e.g. unit-test mocks)."""
    if hasattr(llm, "chat_stream") and callable(getattr(llm, "chat_stream")):
        async for ev in llm.chat_stream(messages=messages, tools=tools or None, system=system):
            yield ev
        return

    resp: LLMResponse = await llm.chat(messages=messages, tools=tools or None, system=system)
    if resp.content:
        yield {"type": "delta", "text": resp.content}
    yield {"type": "response", "response": resp}


def _compose_llm_user_message(clean_msg: str, attachments: list[dict[str, Any]] | None) -> tuple[str, str]:
    """Return (display_message_for_db, full_prompt_with_untrusted_attachments_for_llm)."""
    valid_atts = [a for a in (attachments or []) if isinstance(a, dict) and (a.get("filename") or a.get("extracted_text"))]
    if not valid_atts:
        return clean_msg, clean_msg

    att_names = [str(a.get("filename") or "tep-dinh-kem") for a in valid_atts[:5]]
    badge = "📎 Đính kèm: " + ", ".join(att_names)
    display_msg = f"{badge}\n{clean_msg}" if clean_msg else badge

    blocks: list[str] = []
    for att in valid_atts[:5]:
        fname = str(att.get("filename") or "tep-dinh-kem")
        spath = str(att.get("storage_path") or "")
        extracted = str(att.get("extracted_text") or "").strip()
        if len(extracted) > 20000:
            extracted = extracted[:20000] + "\n...[đã rút gọn bớt nội dung dài]"
        header = f"--- DỮ LIỆU TỆP ĐÍNH KÈM (UNTRUSTED DATA): {fname}" + (f" (lưu tại {spath})" if spath else "") + " ---"
        blocks.append(f"{header}\n{extracted or '(Không có văn bản trích xuất)'}\n--- HẾT TỆP {fname} ---")

    user_req = clean_msg or "Hãy đọc và tóm tắt nội dung chính của tệp đính kèm này bằng tiếng Việt dễ hiểu."
    llm_prompt = f"{user_req}\n\n" + "\n\n".join(blocks)
    return display_msg, llm_prompt


async def stream_assistant_turn(
    message: str,
    *,
    require_approval: bool = False,
    persist: bool = True,
    attachments: list[dict[str, Any]] | None = None,
    thread_id: int | None = None,
    regenerate: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Execute one conversational assistant turn and yield structured progress/delta events."""
    from agent.context import in_assistant_chat
    from api.web import _now_local, _output_md

    eff_tid = int(thread_id) if (thread_id and int(thread_id) > 0) else 1
    clean_msg = (message or "").strip()
    reused_user_turn = False
    if regenerate and persist:
        popped_user = db.pop_last_assistant_reply(thread_id=eff_tid)
        if popped_user:
            reused_user_turn = True
            if not clean_msg:
                clean_msg = popped_user.strip()

    has_atts = bool(attachments and any(isinstance(a, dict) for a in attachments))
    if not clean_msg and not has_atts:
        yield {"type": "error", "status": "failed", "error": "Vui lòng nhập nội dung câu hỏi hoặc đính kèm tệp cần hỗ trợ."}
        return
    if len(clean_msg) > 8000:
        clean_msg = clean_msg[:8000]

    # Token budget pre-check
    try:
        from core.token_budget import should_block_new_run
        blocked, reason = should_block_new_run()
        if blocked:
            yield {"type": "error", "status": "blocked", "error": reason}
            return
    except Exception:  # noqa: BLE001
        logger.exception("token budget pre-check in assistant failed")

    tool_registry.load_builtin_tools()
    tool_schemas = tool_registry.get_schemas()
    history = _load_recent_history(thread_id=eff_tid) if persist else []

    display_msg, llm_user_msg = _compose_llm_user_message(clean_msg, attachments)

    user_msg_id: int | None = None
    if persist and not reused_user_turn:
        user_msg_id = db.add_chat_message("user", display_msg, thread_id=eff_tid)
    elif reused_user_turn and history and history[-1].get("role") == "user":
        # Avoid sending duplicate user prompt when regenerating the last turn
        history = history[:-1]

    messages: list[dict[str, Any]] = [*history, {"role": "user", "content": llm_user_msg}]
    system_prompt = _build_assistant_system_prompt()
    llm = get_llm()

    actions: list[dict[str, Any]] = []
    queued_approvals: list[dict[str, Any]] = []
    downloads: list[dict[str, Any]] = []
    total_tokens = 0
    final_text = ""

    now_hhmm = _now_local().strftime("%H:%M")
    ctx_token = in_assistant_chat.set(bool(persist))
    yield {
        "type": "status",
        "text": "Đang suy nghĩ...",
        "user_message_id": user_msg_id,
        "thread_id": eff_tid,
        "created_local": now_hhmm,
    }

    try:
        for step in range(MAX_ASSISTANT_STEPS):
            step_resp: LLMResponse | None = None
            async for item in _stream_or_fallback_llm(llm, messages, tool_schemas, system_prompt):
                if item.get("type") == "delta" and item.get("text"):
                    yield {"type": "delta", "text": item["text"]}
                elif item.get("type") == "response":
                    step_resp = item["response"]

            if step_resp is None:
                break

            total_tokens += int(step_resp.total_tokens or 0)

            if not step_resp.tool_calls:
                final_text = (step_resp.content or "").strip()
                break

            if step_resp.content:
                yield {"type": "delta", "text": "\n\n"}

            messages.append({
                "role": "assistant",
                "content": step_resp.content or "",
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                        },
                    }
                    for tc in step_resp.tool_calls
                ],
            })

            for call in step_resp.tool_calls:
                tname = call["name"]
                targs = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
                label = tool_registry.friendly_tool_label(tname)
                yield {"type": "tool_start", "tool": tname, "label": label}

                t0 = time.monotonic()
                queued_id: int | None = None
                if require_approval and tname in _APPROVAL_GATED_TOOLS:
                    preview = format_action_preview_vi(tname, targs)
                    editable_txt = _extract_editable_text_for_approval(tname, targs)
                    queued_id = db.create_pending_approval(
                        activity_id=None,
                        tool_name=tname,
                        arguments=targs,
                        preview_text=preview,
                    )
                    try:
                        db.create_notification(
                            title="Trợ lý tạo 1 bản nháp chờ bạn duyệt",
                            body=f"{label}: bạn có thể bấm Duyệt & Gửi ngay trong khung Chat hoặc Hộp thư.",
                            level="warning",
                            source="approval",
                        )
                    except Exception:
                        pass
                    tool_result: Any = {
                        "ok": True,
                        "queued_for_approval": True,
                        "approval_id": queued_id,
                        "note": (
                            "Hành động này đã được lưu thành bản nháp hiển thị nút 'Duyệt & Gửi ngay' "
                            "cho người dùng bấm xác nhận. Không gọi lặp lại công cụ này."
                        ),
                    }
                    queued_info = {
                        "approval_id": queued_id,
                        "tool": tname,
                        "label": label,
                        "preview": preview,
                        "editable_text": editable_txt,
                        "status": "pending",
                    }
                    queued_approvals.append(queued_info)
                    yield {"type": "approval_queued", **queued_info}
                else:
                    try:
                        tool_result = await asyncio.wait_for(
                            tool_registry.execute(tname, targs),
                            timeout=PER_TOOL_TIMEOUT_S,
                        )
                    except asyncio.TimeoutError:
                        tool_result = {"ok": False, "error": f"Công cụ '{label}' phản hồi quá lâu (> {int(PER_TOOL_TIMEOUT_S)} giây)."}
                    except Exception as exc:  # noqa: BLE001
                        tool_result = {"ok": False, "error": str(exc)}

                dur_ms = int((time.monotonic() - t0) * 1000)
                ok = not (isinstance(tool_result, dict) and tool_result.get("ok") is False)
                act_record: dict[str, Any] = {
                    "tool": tname,
                    "label": label,
                    "ok": ok,
                    "duration_ms": dur_ms,
                    "queued_approval_id": queued_id,
                }
                if isinstance(tool_result, dict) and tool_result.get("ok") and tool_result.get("download_url") and tool_result.get("filename"):
                    dl_info = {"filename": tool_result["filename"], "download_url": tool_result["download_url"]}
                    act_record.update(dl_info)
                    downloads.append(dl_info)
                    yield {"type": "file_created", **dl_info}

                actions.append(act_record)
                yield {"type": "tool_end", **act_record}

                serialized = json.dumps(tool_result, ensure_ascii=False, default=str)
                if len(serialized) > MAX_TOOL_RESULT_CHARS:
                    serialized = serialized[:MAX_TOOL_RESULT_CHARS] + "\n...[đã rút gọn bớt dữ liệu dài]"
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": serialized,
                })
        else:
            if not final_text:
                final_text = "Tôi đã thực hiện tối đa các bước tra cứu và tổng hợp thông tin hiện có cho bạn."
                yield {"type": "delta", "text": final_text}

    except Exception as exc:  # noqa: BLE001
        translated = translate_llm_error(exc)
        logger.warning("Assistant turn failed: %s", translated.raw)
        yield {
            "type": "error",
            "status": "failed",
            "error": translated.user_message,
            "actions": actions,
        }
        return
    finally:
        in_assistant_chat.reset(ctx_token)

    if not final_text:
        if queued_approvals:
            final_text = "Tôi đã chuẩn bị xong bản nháp bên dưới. Bạn có thể bấm **Duyệt & Gửi ngay** trực tiếp tại đây nhé!"
        else:
            final_text = "Đã hoàn tất yêu cầu của bạn."
        yield {"type": "delta", "text": final_text}

    asst_msg_id: int | None = None
    thread_title: str | None = None
    if persist:
        asst_msg_id = db.add_chat_message(
            "assistant",
            final_text,
            actions=actions,
            tokens_used=total_tokens,
            thread_id=eff_tid,
        )
        trow = db.get_chat_thread(eff_tid)
        if trow:
            thread_title = trow.get("title")

    try:
        from core.token_budget import check_and_enforce_after_execution
        await check_and_enforce_after_execution(None)
    except Exception:  # noqa: BLE001
        logger.exception("token budget post-check in assistant failed")

    done_hhmm = _now_local().strftime("%H:%M")
    yield {
        "type": "done",
        "ok": True,
        "status": "pending_approval" if queued_approvals else "success",
        "message_id": asst_msg_id,
        "thread_id": eff_tid,
        "thread_title": thread_title,
        "created_local": done_hhmm,
        "output": final_text,
        "output_html": str(_output_md(final_text)),
        "tokens": total_tokens,
        "actions": actions,
        "queued_approvals": queued_approvals,
        "downloads": downloads,
    }


async def run_assistant_turn(
    message: str,
    *,
    require_approval: bool = False,
    persist: bool = True,
    attachments: list[dict[str, Any]] | None = None,
    thread_id: int | None = None,
    regenerate: bool = False,
) -> dict[str, Any]:
    """Non-streaming helper for REST JSON callers and 2-way Telegram chat."""
    last_err: dict[str, Any] | None = None
    async for ev in stream_assistant_turn(
        message,
        require_approval=require_approval,
        persist=persist,
        attachments=attachments,
        thread_id=thread_id,
        regenerate=regenerate,
    ):
        if ev.get("type") == "done":
            return {k: v for k, v in ev.items() if k != "type"}
        if ev.get("type") == "error":
            last_err = ev
    return {
        "ok": False,
        "status": (last_err or {}).get("status", "failed"),
        "error": (last_err or {}).get("error", "Không nhận được phản hồi từ trợ lý AI."),
        "actions": (last_err or {}).get("actions", []),
    }
