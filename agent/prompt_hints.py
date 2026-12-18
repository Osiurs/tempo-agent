"""Prompt coaching — three layers of help for non-tech users.

Layer 1 (passive): detect_missing_fields() runs on every keystroke via regex,
no LLM. Returns which of {time, action, destination} is missing so the UI can
show a one-line tip chip under the textarea.

Layer 2 (active): generate_clarification_questions() turns missing fields into
at most 2 questions with 3 concrete answer chips each, so the user can keep
typing or click a chip to append.

Layer 3 lives in activity_wizard.enhance_prompt (needs LLM, so it stays in
that module).

All logic here is pure regex / Python — no network, no LLM, safe to run on
every keystroke. Bilingual (Vietnamese first, English fallback).
"""
from __future__ import annotations

import re


# Lowercased, tested with .search on a lowercased + accent-stripped-optional
# text. We don't strip accents: Vietnamese keywords are matched with accents
# intact. `\b` is unreliable around Vietnamese characters, so we use lookarounds
# or substring matching where that matters.

_TIME_PATTERNS = [
    # Vietnamese scheduling words
    r"\bmỗi\b", r"\bhàng (ngày|tuần|tháng|giờ|phút|sáng|chiều|tối|đêm)\b",
    r"\b(sáng|trưa|chiều|tối|đêm)\b",
    r"\bthứ\s?[2-7cC]\b", r"\bthứ\s?(hai|ba|tư|năm|sáu|bảy)\b",
    r"\bchủ\s?nhật\b", r"\bcn\b",
    r"\bt[2-7]\b",
    # Clock times (7h, 7:30, 7h30, 15 phút)
    r"\d{1,2}\s?h(\s?\d{1,2})?\b",
    r"\d{1,2}:\d{2}\b",
    r"\d+\s?(giờ|phút|giây|tiếng)\b",
    r"\b(ngày|tuần|tháng)\b",
    # English fallback — use the long day names only. The 3-letter short forms
    # (`mon`, `thu`, `sun`) collide with real Vietnamese words ("doanh thu",
    # "chủ nhật" written as mon, "sun" in brand names) and create far more
    # false positives than they help with.
    r"\bevery\b", r"\bdaily\b", r"\bweekly\b", r"\bhourly\b",
    r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    r"\bat\s+\d{1,2}(am|pm|:\d{2})\b",
]
_TIME_RE = re.compile("|".join(_TIME_PATTERNS), re.IGNORECASE)

_ACTION_VERBS = [
    # Vietnamese
    "gửi", "ghi", "tạo", "đọc", "tóm", "tóm tắt", "kiểm", "kiểm tra", "check", "nhắc",
    "cập nhật", "xoá", "xóa", "backup", "sao lưu", "thông báo", "lưu",
    "tổng hợp", "phân tích", "log", "lấy", "tải", "theo dõi", "giám sát",
    "báo", "báo cáo", "dự báo", "xem", "tra cứu", "dọn", "quét", "tìm",
    # English
    "send", "log", "create", "fetch", "download", "backup", "notify",
    "remind", "summarize", "summarise", "scrape", "track", "monitor",
    "analyze", "analyse", "report", "clean", "scan", "post",
]
_ACTION_RE = re.compile(
    r"(?:^|\W)(" + "|".join(re.escape(v) for v in _ACTION_VERBS) + r")(?:\W|$)",
    re.IGNORECASE,
)

_DESTINATION_KEYWORDS = [
    # Where the result goes (not where it comes from)
    "telegram", "discord", "slack", "email", "gmail", "thư", "hộp thư", "notion",
    "file", "log", "notes", "note", "md", "markdown",
    "desktop", "màn hình", "màn hình chính",
    "notification", "thông báo",
    "qua ", "sang ", "vào ", "lên ",  # "gửi QUA telegram"
    "cho tôi", "cho mình", "gửi cho",
    "to me", "to my",
]
_DEST_RE = re.compile(
    "(" + "|".join(re.escape(d) for d in _DESTINATION_KEYWORDS) + ")",
    re.IGNORECASE,
)


def detect_missing_fields(text: str) -> dict:
    """Which of the three core pieces is missing from `text`?

    Returns {"has_time": bool, "has_action": bool, "has_destination": bool,
             "missing": [field_names...]}.

    Called on every keystroke (debounced in UI) — must stay cheap.
    """
    t = (text or "").strip()
    if not t:
        return {
            "has_time": False, "has_action": False, "has_destination": False,
            "missing": [],  # don't nag an empty field
        }

    has_time = bool(_TIME_RE.search(t))
    has_action = bool(_ACTION_RE.search(t))
    has_destination = bool(_DEST_RE.search(t))

    missing: list[str] = []
    # Only flag missing once the user has written enough to hint at intent
    # (≥ 6 chars, at least one verb-looking word). Otherwise we'd nag "action
    # missing" on "Mỗi " which would be noise.
    if len(t) >= 6:
        if not has_action:
            missing.append("action")
        if not has_time:
            missing.append("time")
        # Destination is optional for many activities (e.g. "ghi vào file"),
        # so we only flag it when action is present AND there's no mention
        # of file/log/notes/send-to.
        if has_action and not has_destination:
            missing.append("destination")

    return {
        "has_time": has_time,
        "has_action": has_action,
        "has_destination": has_destination,
        "missing": missing,
    }


def suggest_hint(text: str) -> str | None:
    """A one-line tip (or None) shown under the textarea in Layer 1.

    Picks the single most useful thing the user could add next. Returns None
    when the sentence already reads clear.
    """
    fields = detect_missing_fields(text)
    missing = fields["missing"]
    if not missing:
        return None
    # Priority: action > time > destination. A sentence without a verb is the
    # hardest to automate.
    if "action" in missing:
        return "💡 Thử thêm hành động cụ thể: gửi, ghi, tạo, tóm tắt, kiểm tra…"
    if "time" in missing:
        return "💡 Thêm thời gian để chạy tự động: VD “mỗi sáng 7h”, “mỗi 15 phút”, “Chủ nhật 20h”"
    if "destination" in missing:
        return "💡 Nói rõ kết quả đi đâu: Telegram, file .md, log, email…"
    return None


# ---- Layer 2: clarification questions ----

_CLARIFY_TIME = {
    "field": "time",
    "ask": "Bạn muốn Tempo chạy việc này khi nào?",
    "chips": [
        "mỗi sáng 7h",
        "mỗi 15 phút",
        "chỉ chạy khi bấm nút",
    ],
}

_CLARIFY_DEST = {
    "field": "destination",
    "ask": "Kết quả nên đi đâu?",
    "chips": [
        "gửi qua Telegram",
        "ghi vào file .md",
        "chỉ cần log lại",
    ],
}

_CLARIFY_ACTION = {
    "field": "action",
    "ask": "Bạn muốn Tempo LÀM gì với dữ liệu đó?",
    "chips": [
        "tóm tắt lại",
        "gửi cho tôi",
        "ghi vào file",
    ],
}


def generate_clarification_questions(text: str, max_q: int = 2) -> list[dict]:
    """Build up to `max_q` clarification cards for Layer 2.

    Only called when the proposal confidence is 'low' AND detect_missing_fields
    reports something missing. Returns [] when the sentence is already specific
    enough — the UI then skips Layer 2.
    """
    fields = detect_missing_fields(text)
    questions: list[dict] = []
    # Order by what hurts the output most: action, then time, then destination.
    if "action" in fields["missing"]:
        questions.append(_CLARIFY_ACTION)
    if "time" in fields["missing"]:
        questions.append(_CLARIFY_TIME)
    if "destination" in fields["missing"]:
        questions.append(_CLARIFY_DEST)
    return questions[:max_q]
