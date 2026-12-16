"""RSS / Atom feed reader — no connector credentials needed.

Registered as a plain tool via @tool so it's available always.
"""
from __future__ import annotations

from agent.tools import tool


@tool(
    name="rss_fetch",
    description="Lấy N bài mới nhất từ RSS/Atom feed. "
                "Trả về tiêu đề, link, thời gian đăng, tóm tắt từng bài.",
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Địa chỉ URL của RSS/Atom feed"},
            "limit": {"type": "integer", "default": 10,
                      "description": "Số bài tối đa muốn lấy"},
        },
        "required": ["url"],
    },
)
def rss_fetch(url: str, limit: int = 10) -> dict:
    import feedparser  # lazy import
    import httpx

    clean_url = (url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        return {"ok": False, "error": "Địa chỉ RSS phải bắt đầu bằng http:// hoặc https://"}

    max_bytes = 2 * 1024 * 1024  # 2 MB cap to protect low-RAM machines
    headers = {"User-Agent": "Tempo-Agent/0.2 (+https://github.com/Osiurs/tempo-agent)"}
    try:
        chunks: list[bytes] = []
        total = 0
        with httpx.stream("GET", clean_url, headers=headers, timeout=15.0, follow_redirects=True) as resp:
            if resp.status_code >= 400:
                return {"ok": False, "status": resp.status_code, "error": f"Máy chủ RSS trả về lỗi HTTP {resp.status_code}"}
            for chunk in resp.iter_bytes():
                chunks.append(chunk)
                total += len(chunk)
                if total >= max_bytes:
                    break
        raw_xml = b"".join(chunks)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Không tải được RSS feed: {exc}"}

    feed = feedparser.parse(raw_xml)
    if feed.bozo and not feed.entries:
        return {
            "ok": False,
            "error": f"Không đọc được định dạng RSS/Atom: {getattr(feed.bozo_exception, 'getMessage', lambda: str(feed.bozo_exception))()}",
        }
    safe_limit = max(1, min(int(limit or 10), 50))
    entries = []
    for e in feed.entries[:safe_limit]:
        entries.append({
            "title": getattr(e, "title", ""),
            "link": getattr(e, "link", ""),
            "published": getattr(e, "published", getattr(e, "updated", "")),
            "summary": (getattr(e, "summary", "") or "")[:500],
        })
    return {
        "ok": True,
        "feed_title": feed.feed.get("title", ""),
        "count": len(entries),
        "entries": entries,
    }
