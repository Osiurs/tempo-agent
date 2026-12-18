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
    from tools.net_guard import (
        MAX_REDIRECTS,
        REDIRECT_STATUSES,
        resolve_redirect_url,
        validate_public_url,
    )

    clean_url = (url or "").strip()
    url_err = validate_public_url(clean_url)
    if url_err:
        return {"ok": False, "error": url_err}

    max_bytes = 2 * 1024 * 1024  # 2 MB cap to protect low-RAM machines
    headers = {"User-Agent": "Tempo-Agent/0.8 (+https://github.com/Osiurs/tempo-agent)"}
    try:
        chunks: list[bytes] = []
        total = 0
        current_url = clean_url
        with httpx.Client(timeout=15.0, follow_redirects=False) as client:
            fetched = False
            for _ in range(MAX_REDIRECTS + 1):
                with client.stream("GET", current_url, headers=headers) as resp:
                    loc = resp.headers.get("location") if hasattr(resp, "headers") else None
                    if resp.status_code in REDIRECT_STATUSES and loc:
                        nxt, rerr = resolve_redirect_url(current_url, loc)
                        if rerr or not nxt:
                            return {"ok": False, "error": rerr or "Chuyển hướng RSS bị chặn."}
                        current_url = nxt
                        continue
                    if resp.status_code >= 400:
                        return {"ok": False, "status": resp.status_code, "error": f"Máy chủ RSS trả về lỗi HTTP {resp.status_code}"}
                    for chunk in resp.iter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= max_bytes:
                            break
                    fetched = True
                    break
            if not fetched:
                return {"ok": False, "error": "Địa chỉ RSS chuyển hướng quá nhiều lần (tối đa 5 bước)."}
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
