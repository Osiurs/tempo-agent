"""HTTP tools (GET/POST JSON) with SSRF & redirect-hop protection."""
from __future__ import annotations

import httpx

from agent.tools import tool
from tools.net_guard import (
    MAX_REDIRECTS,
    REDIRECT_STATUSES,
    resolve_redirect_url,
    validate_public_url,
)


_MAX_DOWNLOAD_BYTES = 256 * 1024  # 256 KB cap to protect low-RAM machines


def _check_url(url: str) -> str | None:
    return validate_public_url(url)


@tool(
    name="http_get",
    description="Gọi HTTP GET tới một địa chỉ URL công khai. Trả về mã trạng thái + nội dung (cắt ngắn nếu quá dài).",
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
    err = _check_url(url)
    if err:
        return {"ok": False, "error": err}
    current_url = url.strip()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url, headers=headers or {}) as r:
                    loc = r.headers.get("location") if hasattr(r, "headers") else None
                    if r.status_code in REDIRECT_STATUSES and loc:
                        nxt, rerr = resolve_redirect_url(current_url, loc)
                        if rerr or not nxt:
                            return {"ok": False, "error": rerr or "Chuyển hướng bị chặn."}
                        current_url = nxt
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in r.aiter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= _MAX_DOWNLOAD_BYTES:
                            break
                    text = b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
                    return {
                        "ok": r.is_success,
                        "status": r.status_code,
                        "headers": dict(r.headers),
                        "body": text[:20000],
                        "truncated": total >= _MAX_DOWNLOAD_BYTES or len(text) > 20000,
                    }
            return {"ok": False, "error": "Trang web chuyển hướng quá nhiều lần (tối đa 5 bước)."}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@tool(
    name="http_post_json",
    description="Gọi HTTP POST với dữ liệu JSON tới một URL công khai. Trả về mã trạng thái + nội dung phản hồi.",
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
    err = _check_url(url)
    if err:
        return {"ok": False, "error": err}
    current_url = url.strip()
    try:
        import json as _json
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("POST", current_url, json=json_body, headers=headers or {}) as r:
                    loc = r.headers.get("location") if hasattr(r, "headers") else None
                    if r.status_code in REDIRECT_STATUSES and loc:
                        nxt, rerr = resolve_redirect_url(current_url, loc)
                        if rerr or not nxt:
                            return {"ok": False, "error": rerr or "Chuyển hướng bị chặn."}
                        current_url = nxt
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in r.aiter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= _MAX_DOWNLOAD_BYTES:
                            break
                    raw_text = b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
                    try:
                        body = _json.loads(raw_text) if total < _MAX_DOWNLOAD_BYTES else raw_text[:20000]
                    except Exception:  # noqa: BLE001
                        body = raw_text[:20000]
                    return {"ok": r.is_success, "status": r.status_code, "body": body}
            return {"ok": False, "error": "Trang web chuyển hướng quá nhiều lần (tối đa 5 bước)."}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
