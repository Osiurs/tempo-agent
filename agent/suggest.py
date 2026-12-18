"""Smart tool suggestion from user prompt (#A2).

Combines two lightweight layers (zero extra dependencies, low-RAM friendly):
1. Fast Vietnamese/English keyword heuristics (works offline / without API key, < 1ms).
2. Optional compact LLM pass when an LLM is configured (12s timeout, JSON output,
   strictly filtered against `available_tools`), falling back smoothly to heuristics.
Also detects when the prompt mentions an external service (Telegram, Email, Notion,
Discord, Slack, GitHub, Máy cá nhân) that hasn't been connected yet so the UI can
guide non-technical users gently.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from typing import Any

from agent.llm import get_llm, is_local_endpoint
from agent.tools import ToolSpec, friendly_tool_label
from core.config import config

logger = logging.getLogger(__name__)


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    out = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return out.replace("đ", "d").replace("Đ", "D")


def _normalize(text: str) -> str:
    low = (text or "").lower()
    plain = _strip_accents(low)
    return f"{low} || {plain}"


# (tool_name, keywords_substring_or_word)
_KEYWORD_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("rss_fetch", (
        "rss", "atom", "feed", "tin tuc", "diem tin", "vnexpress", "tuoi tre",
        "thanh nien", "hackernews", "bao moi", "bai bao", "tin nong",
    )),
    ("weather_forecast", (
        "thoi tiet", "du bao thoi tiet", "nhiet do", "co mua khong", "troi mua",
        "mang ao mua", "nang nong", "do am", "weather",
    )),
    ("web_search", (
        "tim kiem", "tim tren mang", "search", "google", "tra cuu", "tim tin",
        "tim thong tin",
    )),
    ("web_read_page", (
        "doc trang web", "doc bai viet", "doc link", "tom tat trang", "tom tat bai",
        "noi dung trang", "doc url",
    )),
    ("http_get", (
        "http://", "https://", "http_get", "api", "endpoint", "website", "trang web",
        "kiem tra web", "ping", "health", "status code", "gia vang", "ty gia", "wttr.in",
    )),
    ("http_post_json", (
        "http_post", "post json", "webhook", "gui post", "goi post",
    )),
    ("remember_info", (
        "ghi nho", "nho lai", "chua bao lan truoc", "khong gui trung", "tranh trung lap",
        "so voi lan truoc", "so voi hom qua", "tin moi chua xem",
    )),
    ("recall_info", (
        "xem lai tri nho", "nho lan truoc", "du lieu lan truoc",
    )),
    ("read_file", (
        "read_file", "doc file", "mo file", "xem noi dung file", "doc tep",
        "doc ghi chu", "notes-", ".txt", ".md", ".csv", ".json",
    )),
    ("write_file", (
        "write_file", "ghi file", "tao file", "luu file", "luu vao file", "ghi vao",
        "ghi chu hang ngay", "nhat ky", "review-", "luu lai", "xuat ra file",
    )),
    ("list_directory", (
        "list_directory", "liet ke file", "danh sach file", "xem thu muc",
        "kiem tra thu muc", "dem so file", "backup thu muc",
    )),
    ("desktop_notify", (
        "desktop_notify", "thong bao man hinh", "hien thong bao", "thong bao desktop",
        "nhac nho tren man hinh", "popup thong bao", "bao tren may", "nhac uong nuoc",
    )),
    ("log_message", (
        "log_message", "ghi log", "log lai", "nhat ky he thong", "ghi nhan",
    )),
    ("telegram_send_message", (
        "telegram", "gui tele", "nhan tele", "tin nhan telegram",
    )),
    ("discord_send", (
        "discord", "kenh discord",
    )),
    ("slack_send", (
        "slack", "kenh slack",
    )),
    ("imap_list_inbox", (
        "hop thu", "inbox", "kiem tra mail", "kiem tra email", "doc mail",
        "doc email", "email chua doc", "mail moi", "gmail",
    )),
    ("imap_search", (
        "tim mail", "tim email", "loc mail", "loc email", "mail tu sep", "email khan",
    )),
    ("imap_read_message", (
        "noi dung mail", "noi dung email", "chi tiet email", "tom tat email", "tom tat mail",
    )),
    ("smtp_send_mail", (
        "gui mail", "gui email", "soan mail", "soan email", "smtp",
    )),
    ("notion_create_page", (
        "notion", "tao trang notion", "luu vao notion", "page notion",
    )),
    ("notion_query_database", (
        "bang notion", "database notion", "truy van notion",
    )),
    ("notion_append_text", (
        "ghi them vao notion", "them dong notion", "append notion",
    )),
    ("github_list_issues", (
        "github", "danh sach issue", "pull request", "xem pr", "xem issue",
    )),
    ("github_create_issue", (
        "tao issue", "mo issue github", "bao loi github",
    )),
    ("github_read_file", (
        "doc file github", "readme github",
    )),
    ("local_shell_run", (
        "chay lenh", "terminal", "shell", "command", "df -h", "git status", "tren may ca nhan",
    )),
    ("local_read_file", (
        "file tren may ca nhan", "doc file may tinh",
    )),
    ("local_write_file", (
        "ghi file may ca nhan", "luu tren may ca nhan",
    )),
    ("local_list_dir", (
        "thu muc may ca nhan", "downloads", "desktop may tinh",
    )),
    ("local_desktop_notify", (
        "thong bao may ca nhan", "nhac tren laptop", "hien thong bao may ca nhan",
    )),
    ("local_notify", (
        "thong bao may ca nhan", "nhac tren laptop",
    )),
]

_CONNECTOR_HINTS: list[tuple[str, str, tuple[str, ...]]] = [
    ("Telegram", "telegram", ("telegram", "gui tele", "nhan tele")),
    ("Email (IMAP)", "imap", ("hop thu", "inbox", "doc email", "doc mail", "email chua doc", "tom tat email")),
    ("Email (SMTP)", "smtp", ("gui email", "gui mail", "soan email")),
    ("Discord", "discord_webhook", ("discord",)),
    ("Slack", "slack_webhook", ("slack",)),
    ("Notion", "notion", ("notion",)),
    ("GitHub", "github", ("github",)),
    ("Máy cá nhân (tempo-local)", "_local_machine", ("may ca nhan", "tren laptop", "chay lenh shell")),
]

# Tool name prefix/exact -> (friendly Vietnamese connector label, connector type)
_TOOL_CONNECTOR_MAP: dict[str, tuple[str, str]] = {
    "telegram_send_message": ("Telegram", "telegram"),
    "imap_list_inbox": ("Email (IMAP)", "imap"),
    "imap_search": ("Email (IMAP)", "imap"),
    "imap_read_message": ("Email (IMAP)", "imap"),
    "smtp_send_mail": ("Email (SMTP)", "smtp"),
    "discord_send": ("Discord", "discord_webhook"),
    "slack_send": ("Slack", "slack_webhook"),
    "notion_create_page": ("Notion", "notion"),
    "notion_query_database": ("Notion", "notion"),
    "notion_append_text": ("Notion", "notion"),
    "github_list_issues": ("GitHub", "github"),
    "github_create_issue": ("GitHub", "github"),
    "github_read_file": ("GitHub", "github"),
}


def get_connected_status() -> tuple[set[str], bool]:
    """Return (enabled_connector_types, has_paired_local_machine)."""
    enabled_connector_types: set[str] = set()
    has_paired_machine = False
    try:
        from core import connectors as conn_db, db
        enabled_connector_types = {c["type"] for c in conn_db.list_connectors() if c.get("enabled")}
        has_paired_machine = len(db.list_machines()) > 0
    except Exception:
        pass
    return enabled_connector_types, has_paired_machine


def tool_connector_status(
    tool_name: str,
    enabled_connector_types: set[str] | None = None,
    has_paired_machine: bool | None = None,
) -> dict:
    """Return {'ready': bool, 'missing_connector': str | None} for a single tool."""
    if enabled_connector_types is None or has_paired_machine is None:
        enabled_connector_types, has_paired_machine = get_connected_status()
    if tool_name.startswith("local_"):
        if has_paired_machine:
            return {"ready": True, "missing_connector": None}
        return {"ready": False, "missing_connector": "Máy cá nhân (tempo-local)"}
    req = _TOOL_CONNECTOR_MAP.get(tool_name)
    if not req:
        return {"ready": True, "missing_connector": None}
    label, ctype = req
    if ctype in enabled_connector_types:
        return {"ready": True, "missing_connector": None}
    return {"ready": False, "missing_connector": label}


def _extract_tool_dicts(available_tools: list[ToolSpec] | list[dict]) -> list[dict]:
    out = []
    for t in available_tools or []:
        if isinstance(t, dict):
            name = str(t.get("name") or "").strip()
            if name:
                out.append({
                    "name": name,
                    "label": t.get("label") or friendly_tool_label(name),
                    "description": str(t.get("description") or ""),
                })
        else:
            out.append({
                "name": t.name,
                "label": getattr(t, "label", "") or friendly_tool_label(t.name),
                "description": t.description or "",
            })
    return out


def detect_missing_connectors(
    prompt: str,
    available_names: set[str] | None = None,
    selected_tools: list[str] | None = None,
) -> list[str]:
    norm = _normalize(prompt)
    enabled_connector_types, has_paired_machine = get_connected_status()

    missing: list[str] = []
    for label, ctype, keywords in _CONNECTOR_HINTS:
        if any(kw in norm for kw in keywords):
            if ctype == "_local_machine":
                if not has_paired_machine and label not in missing:
                    missing.append(label)
            elif ctype not in enabled_connector_types and label not in missing:
                missing.append(label)

    # Also detect connectors required by any selected tool (e.g. LLM picked notion_create_page)
    for tname in (selected_tools or []):
        st = tool_connector_status(tname, enabled_connector_types, has_paired_machine)
        lbl = st.get("missing_connector")
        if lbl and lbl not in missing:
            missing.append(lbl)

    return missing


def heuristic_suggest_tools(prompt: str, available_tools: list[ToolSpec] | list[dict]) -> list[str]:
    """Instant, deterministic, zero-RAM keyword matching."""
    tools = _extract_tool_dicts(available_tools)
    avail_set = {t["name"] for t in tools}
    if not prompt or not avail_set:
        return []

    norm = _normalize(prompt)
    matched: list[str] = []

    # Avoid picking http_get when user clearly wants rss_fetch for an RSS URL
    wants_rss = any(kw in norm for kw in ("rss", "atom", "feed", ".xml", "diem tin", "tin tuc"))

    for tool_name, keywords in _KEYWORD_RULES:
        if tool_name not in avail_set:
            continue
        if tool_name == "http_get" and wants_rss and "rss_fetch" in avail_set:
            # Still allow http_get if they explicitly mention api / ping / status / health
            if not any(k in norm for k in ("api", "ping", "health", "status")):
                continue
        if any(kw in norm for kw in keywords):
            if tool_name not in matched:
                matched.append(tool_name)

    # Fallback for gentle reminders / summaries when nothing external matched
    if not matched and any(kw in norm for kw in ("nhac", "loi chao", "ghi nhan", "kiem tra")):
        if "desktop_notify" in avail_set and any(k in norm for k in ("nhac", "thong bao", "canh bao")):
            matched.append("desktop_notify")
        elif "log_message" in avail_set:
            matched.append("log_message")

    return matched[:6]


def _parse_llm_tool_json(raw_text: str, avail_set: set[str]) -> tuple[list[str], str]:
    text = (raw_text or "").strip()
    if not text:
        return [], ""
    # Strip markdown code fences if present
    fence = re.search(r"\{[\s\S]*\}", text)
    candidate = fence.group(0) if fence else text
    try:
        data: Any = json.loads(candidate)
        if isinstance(data, dict):
            raw_tools = data.get("tools") or []
            reason = str(data.get("reason") or "").strip()
            if isinstance(raw_tools, list):
                valid = []
                for item in raw_tools:
                    name = str(item).strip()
                    if name in avail_set and name not in valid:
                        valid.append(name)
                return valid[:6], reason
    except Exception:
        pass
    # Fallback: scan valid tool identifiers mentioned in plain text
    found = []
    for name in avail_set:
        if re.search(rf"\b{re.escape(name)}\b", text):
            found.append(name)
    return found[:6], ""


async def suggest_tools(
    prompt: str,
    available_tools: list[ToolSpec] | list[dict],
    use_llm: bool = True,
) -> dict:
    """Suggest the best subset of tools for `prompt`.

    Returns:
      {
        "ok": True,
        "tools": ["rss_fetch", ...],
        "labels": ["Đọc tin tức RSS", ...],
        "reason": "Giải thích ngắn gọn tiếng Việt",
        "source": "llm" | "heuristic",
        "missing_connectors": ["Telegram", ...]
      }
    """
    clean_prompt = (prompt or "").strip()
    tool_dicts = _extract_tool_dicts(available_tools)
    avail_set = {t["name"] for t in tool_dicts}

    if not clean_prompt:
        return {
            "ok": False,
            "tools": [],
            "labels": [],
            "reason": "Hãy nhập nội dung việc bạn muốn AI làm trước khi bấm gợi ý.",
            "source": "heuristic",
            "missing_connectors": [],
        }

    missing = detect_missing_connectors(clean_prompt, avail_set)
    heuristic_picks = heuristic_suggest_tools(clean_prompt, tool_dicts)

    llm_ready = bool((config.llm_api_key or "").strip() or is_local_endpoint(config.llm_api_base))
    if use_llm and llm_ready and tool_dicts:
        catalog_lines = "\n".join(
            f"- {t['name']} ({t['label']}): {t['description'][:110]}"
            for t in tool_dicts
        )
        sys_msg = (
            "Bạn là trợ lý chọn công cụ tối giản cho Tempo Agent. "
            "Chỉ chọn các công cụ THỰC SỰ CẦN THIẾT từ danh sách dưới đây để thực hiện yêu cầu của người dùng. "
            "Trả về ĐÚNG MỘT JSON hợp lệ theo mẫu: "
            '{"tools": ["ten_tool_1"], "reason": "Giải thích 1 câu tiếng Việt thân thiện, dễ hiểu"} '
            "Không giải thích thêm ngoài JSON."
        )
        user_msg = f"Danh sách công cụ hiện có:\n{catalog_lines}\n\nYêu cầu của người dùng:\n{clean_prompt}"
        try:
            llm = get_llm()
            resp = await asyncio.wait_for(
                llm.chat(
                    messages=[{"role": "user", "content": user_msg}],
                    tools=None,
                    system=sys_msg,
                    max_retries=1,
                ),
                timeout=12.0,
            )
            picks, reason = _parse_llm_tool_json(resp.content, avail_set)
            if picks or (resp.content and "tools" in resp.content):
                labels = [friendly_tool_label(n) for n in picks]
                missing = detect_missing_connectors(clean_prompt, avail_set, selected_tools=picks)
                if not reason:
                    reason = (
                        "AI đã chọn sẵn: " + ", ".join(labels)
                        if labels
                        else "Yêu cầu này chỉ cần AI trả lời trực tiếp, không cần bật thêm công cụ."
                    )
                return {
                    "ok": True,
                    "tools": picks,
                    "labels": labels,
                    "reason": reason,
                    "source": "llm",
                    "missing_connectors": missing,
                }
        except Exception as exc:
            logger.debug("LLM tool suggestion fell back to heuristics: %s", exc)

    labels = [friendly_tool_label(n) for n in heuristic_picks]
    missing = detect_missing_connectors(clean_prompt, avail_set, selected_tools=heuristic_picks)
    if labels:
        reason = "Đã tự động chọn công cụ phù hợp: " + ", ".join(labels) + "."
    else:
        reason = "Không phát hiện công cụ đặc biệt nào cần bật (AI có thể trả lời/viết nội dung trực tiếp)."
    return {
        "ok": True,
        "tools": heuristic_picks,
        "labels": labels,
        "reason": reason,
        "source": "heuristic",
        "missing_connectors": missing,
    }
