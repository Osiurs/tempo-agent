"""Reverse-MCP server: connects out to Tempo via WebSocket and answers tool calls.

Protocol summary (JSON-RPC 2.0):

Tempo sends us requests we answer:
    method "initialize"              → respond with capabilities
    method "tools/list"              → respond with public tool specs
    method "tools/call"              → run tool handler, respond with result

We send Tempo one notification right after auth:
    method "client/hello"            → platform + hostname

Transport auth happens via a query string on the WebSocket URL:
    ?code=ABCDEF    (one-time, during pairing)
    ?token=...      (long-lived, afterwards)

Tempo answers with either a notification `auth/failed` (then closes) or
`auth/ok` (then we send `client/hello` and wait for requests).
"""
from __future__ import annotations

import asyncio
import json
import logging
import platform
import socket
import sys
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from . import config as config_mod
from .tools import by_name, public_specs

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "tempo-mcp/0.1"
CLIENT_NAME = "tempo-local"
RECONNECT_MIN = 2.0
RECONNECT_MAX = 60.0


def _hello_params() -> dict[str, Any]:
    return {
        "name": CLIENT_NAME,
        "version": "0.1.0",
        "platform": sys.platform,
        "hostname": socket.gethostname(),
        "python": platform.python_version(),
    }


def _ws_url(server: str) -> str:
    """Build the clean WebSocket URL without credentials in the query string.

    `server` can be given as http(s)://, ws(s)://, or a bare host; we normalise."""
    base = server.strip().rstrip("/")
    if base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    elif base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif not (base.startswith("ws://") or base.startswith("wss://")):
        base = "wss://" + base
    return f"{base}/ws/mcp"


def _ws_connect_kwargs(*, token: str | None = None, code: str | None = None) -> dict[str, Any]:
    """Build `websockets.connect` header kwargs compatible with websockets 10..17+."""
    import inspect
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if code:
        headers["X-Tempo-Pair-Code"] = code
    params = inspect.signature(websockets.connect).parameters
    if "additional_headers" in params:
        return {"additional_headers": headers}
    return {"extra_headers": headers}


class CompanionServer:
    """Owns one lifetime of connect + serve-forever."""

    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        self.tools = by_name()

    async def _serve_one(self, ws) -> None:
        # Announce ourselves (notification, no id).
        await ws.send(json.dumps({
            "jsonrpc": "2.0",
            "method": "client/hello",
            "params": _hello_params(),
        }))
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                log.warning("bad JSON from server: %r", raw[:200])
                continue
            await self._handle(ws, msg)

    async def _handle(self, ws, msg: dict) -> None:
        method = msg.get("method")
        mid = msg.get("id")
        if mid is None:
            # Tempo-initiated notifications: auth/ok, auth/failed handled before _serve_one.
            # Nothing else expected mid-session; log & drop.
            log.debug("server notification: %s", method)
            return

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "serverInfo": {"name": CLIENT_NAME, "version": "0.1.0"},
                    "capabilities": {"tools": {}},
                }
            elif method == "tools/list":
                result = {"tools": public_specs()}
            elif method == "tools/call":
                result = await self._call_tool(msg.get("params") or {})
            else:
                await ws.send(json.dumps({
                    "jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32601, "message": f"Unknown method: {method}"},
                }))
                return
        except Exception as e:
            log.exception("handler %s crashed", method)
            await ws.send(json.dumps({
                "jsonrpc": "2.0", "id": mid,
                "error": {"code": -32000, "message": str(e)},
            }))
            return

        await ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}))

    async def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        tool = self.tools.get(name)
        if tool is None:
            return {"ok": False, "error": f"Tool không tồn tại: {name}"}
        # Reload config each call so edits to the YAML take effect immediately.
        try:
            cfg = config_mod.load()
        except Exception:
            cfg = self.cfg
        return await tool["handler"](cfg, args)


async def pair_once(server: str, code: str) -> dict[str, Any]:
    """Open a short-lived WS using a pair code header and expect the token back.

    Returns {"ok": True, "token": "...", "machine_name": "..."} or {"ok": False, ...}.
    """
    url = _ws_url(server)
    hdr_kw = _ws_connect_kwargs(code=code)
    try:
        async with websockets.connect(url, max_size=2**20, **hdr_kw) as ws:
            # Server sends auth/ok (with token) or auth/failed.
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=15)
            except asyncio.TimeoutError:
                return {"ok": False, "error": "Timeout khi chờ phản hồi từ Tempo"}
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                return {"ok": False, "error": "Server trả về dữ liệu không đọc được"}
            if msg.get("method") == "auth/failed":
                return {"ok": False, "error": (msg.get("params") or {}).get("reason") or "auth failed"}
            if msg.get("method") == "auth/ok":
                params = msg.get("params") or {}
                token = params.get("token")
                if not token:
                    return {"ok": False, "error": "Server không trả token khi pair"}
                # Send client/hello so the server can consume the pair code
                # immediately (otherwise the UI still shows it until first run).
                try:
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "method": "client/hello",
                        "params": _hello_params(),
                    }))
                    await asyncio.sleep(0.05)
                except Exception:
                    pass
                return {"ok": True, "token": token,
                        "machine_name": params.get("machine_name") or "",
                        "machine_id": params.get("machine_id")}
            return {"ok": False, "error": f"Khung dữ liệu lạ: {msg.get('method')}"}
    except InvalidStatus as e:
        return {"ok": False, "error": f"HTTP {e.response.status_code} khi mở WebSocket"}
    except Exception as e:
        return {"ok": False, "error": f"Không kết nối được: {e}"}


async def run_forever(cfg: config_mod.Config) -> None:
    """Connect, serve, reconnect with exponential backoff."""
    if not cfg.server or not cfg.token:
        raise RuntimeError("Chưa pair: chạy `tempo-local pair --server ... --code ...` trước.")

    delay = RECONNECT_MIN
    srv = CompanionServer(cfg)
    while True:
        url = _ws_url(cfg.server)
        hdr_kw = _ws_connect_kwargs(token=cfg.token)
        try:
            async with websockets.connect(
                url, max_size=8 * 2**20, ping_interval=20, ping_timeout=20, **hdr_kw,
            ) as ws:
                # Check for auth/failed on first frame.
                first = await asyncio.wait_for(ws.recv(), timeout=20)
                msg = json.loads(first)
                if msg.get("method") == "auth/failed":
                    reason = (msg.get("params") or {}).get("reason") or "auth failed"
                    log.error("Server từ chối: %s. Pair lại hoặc kiểm tra token.", reason)
                    return
                if msg.get("method") != "auth/ok":
                    log.warning("Frame đầu không phải auth/ok: %s", msg)
                log.info("Đã kết nối Tempo. Phục vụ tool call…")
                delay = RECONNECT_MIN
                await srv._serve_one(ws)
        except ConnectionClosed as e:
            log.warning("Mất kết nối (%s). Thử lại sau %.1fs.", e, delay)
        except Exception as e:
            log.warning("Lỗi kết nối: %s. Thử lại sau %.1fs.", e, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX)
