"""Notion API wrapper — Internal Integration token."""
from __future__ import annotations

import re
import httpx

API = "https://api.notion.com/v1"
VERSION = "2022-06-28"

_UUID_RE = re.compile(r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")


def extract_notion_id(raw: str | None) -> str:
    """Accept either a raw Notion ID or a full https://www.notion.so/... URL and return clean UUID."""
    s = (raw or "").strip()
    if not s:
        return ""
    matches = _UUID_RE.findall(s)
    if matches:
        # In Notion URLs with ?v=..., the page/db ID comes first before query string
        before_q = s.split("?", 1)[0]
        m_main = _UUID_RE.findall(before_q)
        return m_main[-1] if m_main else matches[0]
    return s


def _headers(creds: dict) -> dict:
    tok = str(creds.get("integration_token") or "").strip()
    return {
        "Authorization": f"Bearer {tok}",
        "Notion-Version": VERSION,
        "Content-Type": "application/json",
    }


def notion_create_page(creds: dict, parent_page_id: str = "", title: str = "",
                       body: str = "") -> dict:
    """Create a page under an existing page you've shared with the integration."""
    pid = extract_notion_id(parent_page_id) or extract_notion_id(creds.get("default_parent_page_id"))
    if not pid:
        return {
            "ok": False,
            "error": "Thiếu trang Notion gốc (parent_page_id). Bạn có thể dán trực tiếp link trang Notion hoặc chọn Trang mặc định trong mục Dịch vụ kết nối → Notion.",
        }
    children = []
    if body:
        for para in body.split("\n\n"):
            if para.strip():
                children.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": para[:2000]}}]},
                })
    payload = {
        "parent": {"page_id": pid},
        "properties": {"title": {"title": [{"text": {"content": title or "Trang mới từ Tempo"}}]}},
        "children": children,
    }
    r = httpx.post(f"{API}/pages", headers=_headers(creds), json=payload, timeout=30)
    if r.status_code == 200:
        return {"ok": True, "page_id": r.json().get("id"), "url": r.json().get("url")}
    return {"ok": False, "status": r.status_code, "error": r.text[:500]}


def notion_query_database(creds: dict, database_id: str, page_size: int = 20) -> dict:
    """Return the first N rows of a database."""
    db_id = extract_notion_id(database_id)
    r = httpx.post(f"{API}/databases/{db_id}/query",
                   headers=_headers(creds),
                   json={"page_size": min(page_size, 100)}, timeout=30)
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "error": r.text[:500]}
    rows = []
    for page in r.json().get("results", []):
        row = {"id": page["id"], "url": page.get("url", "")}
        for name, prop in (page.get("properties") or {}).items():
            row[name] = _summarize_prop(prop)
        rows.append(row)
    return {"ok": True, "rows": rows}


def notion_append_text(creds: dict, block_id: str = "", text: str = "") -> dict:
    """Append a paragraph to a page/block."""
    bid = extract_notion_id(block_id) or extract_notion_id(creds.get("default_parent_page_id"))
    if not bid:
        return {"ok": False, "error": "Thiếu ID hoặc đường link trang Notion cần ghi thêm."}
    payload = {
        "children": [{
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": text[:2000]}}]},
        }]
    }
    r = httpx.patch(f"{API}/blocks/{bid}/children",
                    headers=_headers(creds), json=payload, timeout=30)
    if r.status_code == 200:
        return {"ok": True}
    return {"ok": False, "status": r.status_code, "error": r.text[:500]}


def list_shared_pages(creds: dict, limit: int = 25) -> dict:
    """List pages & databases shared with this Notion integration for friendly UI dropdown."""
    try:
        r = httpx.post(
            f"{API}/search",
            headers=_headers(creds),
            json={"page_size": min(limit, 50)},
            timeout=15,
        )
        if r.status_code != 200:
            return {"ok": False, "error": f"Notion trả về mã {r.status_code}: {r.text[:200]}"}
        items = []
        for obj in r.json().get("results", []):
            kind = obj.get("object", "page")
            oid = obj.get("id", "")
            title = ""
            if kind == "database":
                title = "".join(t.get("plain_text", "") for t in (obj.get("title") or []))
            else:
                for prop in (obj.get("properties") or {}).values():
                    if prop.get("type") == "title":
                        title = "".join(t.get("plain_text", "") for t in (prop.get("title") or []))
                        break
            items.append({
                "id": oid,
                "kind": kind,
                "title": title.strip() or f"({kind} không tiêu đề)",
                "url": obj.get("url", ""),
            })
        return {"ok": True, "items": items}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300]}


def _summarize_prop(prop: dict) -> str:
    t = prop.get("type")
    v = prop.get(t)
    if v is None: return ""
    if t == "title":        return "".join(r.get("plain_text", "") for r in v)
    if t == "rich_text":    return "".join(r.get("plain_text", "") for r in v)
    if t == "number":       return str(v)
    if t == "select":       return v.get("name", "") if v else ""
    if t == "multi_select": return ", ".join(x.get("name", "") for x in v)
    if t == "date":         return (v or {}).get("start", "")
    if t == "checkbox":     return "☑" if v else "☐"
    if t == "url":          return v or ""
    if t == "email":        return v or ""
    return str(v)[:120]


def test_notion(creds: dict) -> dict:
    tok = str(creds.get("integration_token") or "").strip()
    if not tok:
        return {"ok": False, "error": "Vui lòng dán Internal Integration Secret của Notion trước khi bấm kiểm tra."}
    r = httpx.get(f"{API}/users/me", headers=_headers(creds), timeout=15)
    if r.status_code == 200:
        me = r.json()
        return {"ok": True, "info": f"{me.get('name','?')} ({me.get('type','?')})"}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}
