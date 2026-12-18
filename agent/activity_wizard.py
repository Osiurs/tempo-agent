"""One-prompt mode — extract a full activity proposal from a single sentence.

Composes the existing building blocks (natural-cron parser + tool suggester +
connector detector) around one LLM call that drafts {name, description, prompt,
schedule_hint}. Keeps extraction deterministic where it can (cron through the
regex parser; tools through the suggest heuristic) so a bad LLM response still
yields something sensible.

Returned shape (see propose_activity):
{
  "ok": True,
  "name": "...",
  "description": "...",
  "prompt": "...",                  # detailed runbook, filled with concrete steps
  "trigger_type": "schedule"|"manual",
  "trigger_config": {...},          # None when trigger_type=manual
  "schedule_vi": "Mỗi ngày 7:00",   # human-readable, "" when manual
  "tools": ["rss_fetch", ...],
  "tool_labels": ["Đọc tin RSS", ...],
  "missing_connectors": ["Telegram"],
  "warnings": ["..."],
  "source": "llm" | "heuristic",
  "confidence": "high" | "medium" | "low"
}
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from agent import tools as tool_registry
from agent.llm import get_llm, is_local_endpoint
from agent.prompt_hints import (
    detect_missing_fields,
    generate_clarification_questions,
)
from agent.suggest import (
    detect_missing_connectors,
    get_connected_status,
    heuristic_suggest_tools,
    tool_connector_status,
    _extract_tool_dicts,
)
from core.config import config
from core.natural_cron import parse_natural_cron

logger = logging.getLogger(__name__)

# Keep these small — one-prompt mode runs on a single LLM round-trip.
_MAX_NAME_CHARS = 60
_MAX_DESCRIPTION_CHARS = 200
_MAX_PROMPT_CHARS = 1500


def _friendly_label(name: str) -> str:
    return tool_registry.friendly_tool_label(name)


def _strip_fences(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1] if "```" in raw[3:] else raw.lstrip("`")
        if raw.startswith("json"):
            raw = raw[4:]
    return raw.strip("` \n\t")


def _coerce_proposal_json(text: str) -> dict | None:
    """Pull the first {...} block out of the LLM response; be tolerant of
    stray prose before/after the JSON."""
    if not text:
        return None
    cleaned = _strip_fences(text)
    # Fast path: pure JSON
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        pass
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except (json.JSONDecodeError, TypeError):
        return None


def _heuristic_name(prompt_text: str) -> str:
    """Last-resort title when the LLM returns none — first sentence, trimmed."""
    sent = re.split(r"[.!?;\n]", prompt_text, maxsplit=1)[0].strip()
    if len(sent) > _MAX_NAME_CHARS:
        sent = sent[: _MAX_NAME_CHARS - 1].rstrip() + "…"
    return sent or "Công việc tự động"


def _build_system_prompt(catalog_lines: str) -> str:
    return (
        "Bạn là trợ lý Tempo. Người dùng mô tả MỘT việc họ muốn Tempo tự động "
        "hoá. Nhiệm vụ của bạn là chuyển câu đó thành cấu hình Activity.\n\n"
        "Trả về ĐÚNG MỘT JSON hợp lệ, không giải thích thêm:\n"
        "{\n"
        '  "name":         "Tên ngắn 3-7 từ, tiếng Việt",\n'
        '  "description":  "1 câu mô tả dễ hiểu",\n'
        '  "prompt":       "Yêu cầu CHI TIẾT cho AI khi chạy — nêu rõ bước, '
        'tool cần dùng, nội dung đầu vào. 3-6 câu.",\n'
        '  "schedule_hint": "Câu mô tả thời gian bằng tiếng Việt '
        '(VD: \\"7h30 mỗi ngày\\", \\"mỗi 15 phút\\", \\"8h thứ 2 đến thứ 6\\") '
        'hoặc chuỗi RỖNG nếu chỉ chạy tay",\n'
        '  "tools":        ["ten_tool_1", "ten_tool_2"]\n'
        "}\n\n"
        "QUY TẮC:\n"
        "- Chỉ dùng tên tool CÓ TRONG danh sách bên dưới, không bịa tool mới.\n"
        "- Ưu tiên dùng tool ĐÃ SẴN SÀNG; hạn chế chọn tool có nhãn [CHƯA KẾT NỐI] "
        "trừ khi người dùng nhắc ĐÍCH DANH ứng dụng đó (VD: Telegram, Notion, Email).\n"
        "- Nếu người dùng chỉ nói chung chung 'lưu vào ghi chú', 'ghi chú lại' mà Notion "
        "[CHƯA KẾT NỐI], hãy chọn `write_file` để lưu thành tệp ghi chú `.md` trong Tủ tệp cục bộ.\n"
        '- Nếu câu người dùng không rõ thời gian (VD: "khi tôi bấm nút"), '
        'schedule_hint để chuỗi rỗng "".\n'
        "- `prompt` phải đủ chi tiết để AI chạy ngay (bước, URL, nội dung cụ thể), "
        "không phải chép lại câu gốc.\n\n"
        f"DANH SÁCH TOOL:\n{catalog_lines}\n"
    )


async def _call_llm(user_text: str, catalog_lines: str, timeout: float) -> dict | None:
    try:
        llm = get_llm()
        resp = await asyncio.wait_for(
            llm.chat(
                messages=[{"role": "user", "content": user_text}],
                tools=None,
                system=_build_system_prompt(catalog_lines),
                max_retries=1,
            ),
            timeout=timeout,
        )
        return _coerce_proposal_json(resp.content)
    except Exception as exc:  # noqa: BLE001
        logger.debug("propose_activity LLM call failed: %s", exc)
        return None


def _clamp(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _filter_tools(raw_tools, avail_set: set[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(raw_tools, list):
        return out
    for t in raw_tools:
        if not isinstance(t, str):
            continue
        name = t.strip()
        if name in avail_set and name not in seen:
            out.append(name)
            seen.add(name)
    return out


async def propose_activity(user_text: str, *, timeout: float = 12.0) -> dict:
    """Extract a ready-to-create Activity proposal from one sentence.

    Never raises: on any LLM failure we fall back to heuristic tool pick +
    heuristic name + natural_cron parse, and set confidence="low" so the UI
    can prompt the user to double-check.
    """
    text = (user_text or "").strip()
    if not text:
        return {
            "ok": False,
            "error": "Hãy nhập câu mô tả việc bạn muốn Tempo tự động trước.",
        }

    tool_registry.load_builtin_tools()
    tools_list = tool_registry.list_tools()
    tool_dicts = _extract_tool_dicts(tools_list)
    avail_set = {t["name"] for t in tool_dicts}
    enabled_conn_types, has_paired_machine = get_connected_status()

    catalog_entries = []
    for t in tool_dicts:
        st = tool_connector_status(t["name"], enabled_conn_types, has_paired_machine)
        tag = "" if st["ready"] else f" [CHƯA KẾT NỐI: {st['missing_connector']}]"
        catalog_entries.append(f"- {t['name']} ({t['label']}){tag}: {t['description'][:110]}")
    catalog_lines = "\n".join(catalog_entries)

    warnings: list[str] = []
    llm_ready = bool((config.llm_api_key or "").strip() or is_local_endpoint(config.llm_api_base))
    parsed: dict | None = None
    source = "heuristic"

    if llm_ready and tool_dicts:
        parsed = await _call_llm(text, catalog_lines, timeout)
        if parsed:
            source = "llm"

    # ---- Resolve each field with safe fallbacks ----
    name = _clamp((parsed or {}).get("name") or _heuristic_name(text), _MAX_NAME_CHARS)
    description = _clamp((parsed or {}).get("description") or "", _MAX_DESCRIPTION_CHARS)
    detailed_prompt = _clamp((parsed or {}).get("prompt") or text, _MAX_PROMPT_CHARS)
    schedule_hint = ((parsed or {}).get("schedule_hint") or "").strip()

    # Tools: LLM picks first, filtered; fall back to heuristic.
    tools = _filter_tools((parsed or {}).get("tools"), avail_set)
    if not tools:
        tools = heuristic_suggest_tools(text, tool_dicts)
        if parsed is not None and (parsed.get("tools") or []):
            # LLM returned tools but ALL were unknown — flag for the user.
            warnings.append(
                "Trợ lý gợi ý một số công cụ không có sẵn — Tempo đã thay bằng "
                "công cụ phù hợp nhất trong danh sách."
            )

    # Smart guard: if user asked generically for "ghi chú" (without naming Notion)
    # and Notion is not connected, prefer local write_file (Tủ tệp) instead of failing on Notion.
    if (
        "notion" not in text.lower()
        and "notion" not in enabled_conn_types
        and any(t in ("notion_create_page", "notion_append_text") for t in tools)
        and "write_file" in avail_set
    ):
        swapped: list[str] = []
        for t in tools:
            nt = "write_file" if t in ("notion_create_page", "notion_append_text") else t
            if nt not in swapped:
                swapped.append(nt)
        tools = swapped
        detailed_prompt = re.sub(
            r"\b(?:notion_create_page|notion_append_text)\b",
            "write_file",
            detailed_prompt,
        )
        detailed_prompt = re.sub(
            r"(?i)(?:tạo trang|lưu vào|ghi vào)\s+notion",
            "lưu vào tệp ghi chú cục bộ trong Tủ tệp (bằng write_file)",
            detailed_prompt,
        )

    tool_labels = [_friendly_label(n) for n in tools]
    tool_items = []
    for n in tools:
        st = tool_connector_status(n, enabled_conn_types, has_paired_machine)
        tool_items.append({
            "name": n,
            "label": _friendly_label(n),
            "ready": bool(st["ready"]),
            "missing_connector": st["missing_connector"],
        })

    # Schedule: try the LLM's schedule_hint first (precise), then fall back to
    # parsing the user's own sentence (handy when LLM is off-line and someone
    # types a clear phrase like "mỗi 15 phút" or "sau 30 phút nữa").
    from core.natural_cron import parse_natural_schedule
    trigger_type = "manual"
    trigger_config: dict | None = None
    schedule_vi = ""
    if schedule_hint:
        sched_result = parse_natural_schedule(schedule_hint)
        if sched_result.get("ok"):
            trigger_type = "schedule"
            trigger_config = sched_result["trigger_config"]
            schedule_vi = sched_result.get("human_vi") or schedule_hint
        else:
            warnings.append(
                f'Không hiểu lịch "{schedule_hint}" — tạm đặt thành "chạy khi bấm nút", '
                "bạn có thể chỉnh lịch tay sau."
            )
    else:
        # No hint from the LLM — try the user's original sentence.
        sched_result = parse_natural_schedule(text)
        if sched_result.get("ok"):
            trigger_type = "schedule"
            trigger_config = sched_result["trigger_config"]
            schedule_vi = sched_result.get("human_vi") or text[:60]

    missing_connectors = detect_missing_connectors(text, avail_set, selected_tools=tools) if text else []
    if missing_connectors:
        warnings.append(
            "Bạn chưa kết nối: "
            + ", ".join(missing_connectors)
            + ". Hãy bật ở trang Kết nối ứng dụng trước khi chạy để không bị lỗi."
        )

    # Confidence: high if LLM responded with all four fields and tools are known.
    if source == "llm" and (parsed or {}).get("name") and (parsed or {}).get("prompt") and tools and not warnings:
        confidence = "high"
    elif source == "llm" and (parsed or {}).get("prompt"):
        confidence = "medium"
    else:
        confidence = "low"

    # Layer 2: only surface clarification questions when the proposal is weak
    # AND the sentence is genuinely missing something concrete. On "high" we
    # trust the LLM filled the gaps itself (e.g. picked a sensible default
    # schedule); nagging the user then would feel worse than the gain.
    clarification_questions: list[dict] = []
    if confidence != "high":
        clarification_questions = generate_clarification_questions(text)

    return {
        "ok": True,
        "name": name,
        "description": description,
        "prompt": detailed_prompt,
        "trigger_type": trigger_type,
        "trigger_config": trigger_config,
        "schedule_vi": schedule_vi,
        "tools": tools,
        "tool_labels": tool_labels,
        "tool_items": tool_items,
        "missing_connectors": missing_connectors,
        "warnings": warnings,
        "source": source,
        "confidence": confidence,
        "needs_clarification": bool(clarification_questions),
        "clarification_questions": clarification_questions,
    }


# ---- Layer 3: enhance_prompt ------------------------------------------------

_ENHANCE_SYSTEM_PROMPT = (
    "Bạn là trợ lý Tempo. Người dùng viết một câu mô tả việc họ muốn Tempo "
    "tự động làm, nhưng câu đó CHƯA ĐỦ RÕ để một AI khác có thể chạy ngay.\n\n"
    "Hãy VIẾT LẠI câu đó thành một yêu cầu rõ ràng, giữ nguyên ý định, bổ "
    "sung những phần thiếu (thời gian chạy, hành động cụ thể, nơi nhận kết "
    "quả) bằng giả định hợp lý và khả thi. Không bịa thông tin cá nhân.\n\n"
    "Trả về ĐÚNG MỘT JSON:\n"
    "{\n"
    '  "enhanced":    "Câu đã viết lại — 1 đến 2 câu, tiếng Việt tự nhiên",\n'
    '  "explanation": "1 câu NGẮN giải thích bạn đã thêm/làm rõ phần nào '
    '(VD: Đã thêm thời gian chạy và nơi nhận kết quả)"\n'
    "}\n"
)


async def enhance_prompt(text: str, *, timeout: float = 10.0) -> dict:
    """Layer 3 — rewrite a vague sentence into something Tempo can work with.

    Returns {"ok": bool, "original": str, "enhanced": str, "explanation": str,
             "error": str|None}. Never raises.
    """
    original = (text or "").strip()
    if not original:
        return {
            "ok": False,
            "original": "",
            "enhanced": "",
            "explanation": "",
            "error": "Hãy gõ vài chữ trước khi nhờ Tempo viết lại.",
        }

    llm_ready = bool((config.llm_api_key or "").strip() or is_local_endpoint(config.llm_api_base))
    if not llm_ready:
        return {
            "ok": False,
            "original": original,
            "enhanced": "",
            "explanation": "",
            "error": "Chưa cấu hình API Key AI — mở trang Thiết lập để bật.",
        }

    try:
        llm = get_llm()
        resp = await asyncio.wait_for(
            llm.chat(
                messages=[{"role": "user", "content": original}],
                tools=None,
                system=_ENHANCE_SYSTEM_PROMPT,
                max_retries=1,
            ),
            timeout=timeout,
        )
        parsed = _coerce_proposal_json(resp.content) or {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("enhance_prompt LLM call failed: %s", exc)
        return {
            "ok": False,
            "original": original,
            "enhanced": "",
            "explanation": "",
            "error": "AI không trả lời kịp — thử lại sau.",
        }

    enhanced = _clamp(parsed.get("enhanced") or "", _MAX_PROMPT_CHARS)
    explanation = _clamp(parsed.get("explanation") or "", 160)
    if not enhanced or enhanced == original:
        return {
            "ok": False,
            "original": original,
            "enhanced": "",
            "explanation": "",
            "error": "AI không có gì để viết lại — câu của bạn đã khá rõ.",
        }
    return {
        "ok": True,
        "original": original,
        "enhanced": enhanced,
        "explanation": explanation or "Tempo đã làm rõ câu của bạn.",
        "error": None,
    }
