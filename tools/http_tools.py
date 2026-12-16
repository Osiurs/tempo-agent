"""HTTP tools (GET/POST JSON)."""
from __future__ import annotations

import httpx

from agent.tools import tool


_MAX_DOWNLOAD_BYTES = 256 * 1024  # 256 KB cap to protect low-RAM machines


def _check_url(url: str) -> str | None:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return "Địa chỉ URL phải bắt đầu bằng http:// hoặc https://"
    return None


@tool(
    name="http_get",
    description="Gọi HTTP GET tới một địa chỉ URL. Trả về mã trạng thái + nội dung (cắt ngắn nếu quá dài).",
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
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream("GET", url.strip(), headers=headers or {}) as r:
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
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@tool(
    name="http_post_json",
    description="Gọi HTTP POST với dữ liệu JSON. Trả về mã trạng thái + nội dung phản hồi.",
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
    try:
        import json as _json
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream("POST", url.strip(), json=json_body, headers=headers or {}) as r:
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
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
