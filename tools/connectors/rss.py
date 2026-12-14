"""RSS / Atom feed reader — no connector credentials needed.

Registered as a plain tool via @tool so it's available always.
"""
from __future__ import annotations

from agent.tools import tool


@tool(
    name="rss_fetch",
    description="Fetch the latest N entries from an RSS/Atom feed. "
                "Returns title, link, published, summary per entry.",
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Feed URL (RSS or Atom)"},
            "limit": {"type": "integer", "default": 10,
                      "description": "Max entries to return"},
        },
        "required": ["url"],
    },
)
def rss_fetch(url: str, limit: int = 10) -> dict:
    import feedparser  # lazy import
    feed = feedparser.parse(url, agent="Tempo-Agent/0.2 (+https://github.com/Osiurs/tempo-agent)")
    if feed.bozo and not feed.entries:
        return {"ok": False,
                "error": f"Không parse được feed: {getattr(feed.bozo_exception, 'getMessage', lambda: str(feed.bozo_exception))()}"}
    entries = []
    for e in feed.entries[:limit]:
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
