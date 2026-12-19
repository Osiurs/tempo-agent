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
- Use available tools proactively whenever the user asks about live information (weather, news, web search, unread emails, Notion/GitHub, or files/documents/notifications on their paired personal computer via `local_*` tools).
- If the user asks to read a file on their computer and a `local_*` machine tool is available, use it (`local_list_dir` / `local_read_file`). If no personal computer is paired/online yet, politely guide them to open the 'Máy tính cá nhân' page to connect in 1 click.
"""


def _build_assistant_system_prompt() -> str:
    return _current_system_prompt() + ASSISTANT_ROLE_PROMPT


def _load_recent_history(max_turns: int = MAX_HISTORY_TURNS, max_chars: int = MAX_HISTORY_CHARS) -> list[dict]:
    """Load bounded recent conversation turns from SQLite before adding the new user prompt."""
    rows = db.list_chat_messages(limit=max_turns * 2)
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


async def stream_assistant_turn(
    message: str,
    *,
    require_approval: bool = False,
    persist: bool = True,
) -> AsyncIterator[dict[str, Any]]:
    """Execute one conversational assistant turn and yield structured progress/delta events."""
    from api.web import _output_md

    clean_msg = (message or "").strip()
    if not clean_msg:
        yield {"type": "error", "status": "failed", "error": "Vui lòng nhập nội dung câu hỏi hoặc yêu cầu."}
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
    history = _load_recent_history() if persist else []

    user_msg_id: int | None = None
    if persist:
        user_msg_id = db.add_chat_message("user", clean_msg)

    messages: list[dict[str, Any]] = [*history, {"role": "user", "content": clean_msg}]
    system_prompt = _build_assistant_system_prompt()
    llm = get_llm()

    actions: list[dict[str, Any]] = []
    queued_approvals: list[dict[str, Any]] = []
    total_tokens = 0
    final_text = ""

    yield {"type": "status", "text": "Đang suy nghĩ...", "user_message_id": user_msg_id}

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

            # If the model emitted preliminary text before calling tools, add a line break if needed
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
                    queued_id = db.create_pending_approval(
                        activity_id=None,
                        tool_name=tname,
                        arguments=targs,
                        preview_text=preview,
                    )
                    try:
                        db.create_notification(
                            title="Trợ lý tạo 1 bản nháp chờ bạn duyệt",
                            body=f"{label}: mở Hộp thư kết quả để kiểm tra và bấm Duyệt & Gửi.",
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
                            "Hành động này đã được lưu thành bản nháp chờ người dùng bấm 'Duyệt & Gửi' "
                            "trong Hộp thư kết quả. Không gọi lặp lại công cụ này."
                        ),
                    }
                    queued_info = {"approval_id": queued_id, "tool": tname, "label": label, "preview": preview}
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
                act_record = {
                    "tool": tname,
                    "label": label,
                    "ok": ok,
                    "duration_ms": dur_ms,
                    "queued_approval_id": queued_id,
                }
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

    if not final_text:
        if queued_approvals:
            final_text = "Tôi đã chuẩn bị xong bản nháp cho bạn. Bạn có thể bấm xem và **Duyệt & Gửi** trong mục **Hộp thư kết quả** nhé!"
        else:
            final_text = "Đã hoàn tất yêu cầu của bạn."
        yield {"type": "delta", "text": final_text}

    asst_msg_id: int | None = None
    if persist:
        asst_msg_id = db.add_chat_message(
            "assistant",
            final_text,
            actions=actions,
            tokens_used=total_tokens,
        )

    try:
        from core.token_budget import check_and_enforce_after_execution
        await check_and_enforce_after_execution(None)
    except Exception:  # noqa: BLE001
        logger.exception("token budget post-check in assistant failed")

    yield {
        "type": "done",
        "ok": True,
        "status": "pending_approval" if queued_approvals else "success",
        "message_id": asst_msg_id,
        "output": final_text,
        "output_html": str(_output_md(final_text)),
        "tokens": total_tokens,
        "actions": actions,
        "queued_approvals": queued_approvals,
    }


async def run_assistant_turn(
    message: str,
    *,
    require_approval: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    """Non-streaming helper for REST JSON callers and 2-way Telegram chat."""
    last_err: dict[str, Any] | None = None
    async for ev in stream_assistant_turn(message, require_approval=require_approval, persist=persist):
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
