"""Notion API wrapper — Internal Integration token."""
from __future__ import annotations

import httpx

API = "https://api.notion.com/v1"
VERSION = "2022-06-28"


def _headers(creds: dict) -> dict:
    return {
        "Authorization": f"Bearer {creds['integration_token']}",
        "Notion-Version": VERSION,
        "Content-Type": "application/json",
    }


def notion_create_page(creds: dict, parent_page_id: str, title: str,
                       body: str = "") -> dict:
    """Create a page under an existing page you've shared with the integration."""
    children = []
    if body:
        for para in body.split("\n\n"):
            children.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": para[:2000]}}]},
            })
    payload = {
        "parent": {"page_id": parent_page_id},
        "properties": {"title": {"title": [{"text": {"content": title}}]}},
        "children": children,
    }
    r = httpx.post(f"{API}/pages", headers=_headers(creds), json=payload, timeout=30)
    if r.status_code == 200:
        return {"ok": True, "page_id": r.json().get("id"), "url": r.json().get("url")}
    return {"ok": False, "status": r.status_code, "error": r.text[:500]}


def notion_query_database(creds: dict, database_id: str, page_size: int = 20) -> dict:
    """Return the first N rows of a database."""
    r = httpx.post(f"{API}/databases/{database_id}/query",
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


def notion_append_text(creds: dict, block_id: str, text: str) -> dict:
    """Append a paragraph to a page/block."""
    payload = {
        "children": [{
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": text[:2000]}}]},
        }]
    }
    r = httpx.patch(f"{API}/blocks/{block_id}/children",
                    headers=_headers(creds), json=payload, timeout=30)
    if r.status_code == 200:
        return {"ok": True}
    return {"ok": False, "status": r.status_code, "error": r.text[:500]}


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
    try:
        r = httpx.get(f"{API}/users/me", headers=_headers(creds), timeout=15)
        if r.status_code == 200:
            me = r.json()
            return {"ok": True, "info": f"{me.get('name','?')} ({me.get('type','?')})"}
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
