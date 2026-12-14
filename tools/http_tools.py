"""HTTP tools (GET/POST JSON)."""
from __future__ import annotations

import httpx

from agent.tools import tool


@tool(
    name="http_get",
    description="Perform an HTTP GET request. Returns status + body text (truncated).",
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "headers": {"type": "object"},
            "timeout": {"type": "number", "default": 15},
        },
        "required": ["url"],
    },
)
async def http_get(url: str, headers: dict | None = None, timeout: float = 15.0) -> dict:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(url, headers=headers or {})
            return {
                "ok": r.is_success,
                "status": r.status_code,
                "headers": dict(r.headers),
                "body": r.text[:20000],
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@tool(
    name="http_post_json",
    description="POST JSON payload. Returns status + response body.",
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "json_body": {"type": "object"},
            "headers": {"type": "object"},
            "timeout": {"type": "number", "default": 15},
        },
        "required": ["url", "json_body"],
    },
)
async def http_post_json(url: str, json_body: dict,
                         headers: dict | None = None, timeout: float = 15.0) -> dict:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(url, json=json_body, headers=headers or {})
            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                body = r.text[:20000]
            return {"ok": r.is_success, "status": r.status_code, "body": body}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
