"""MCP bridge — holds live WebSocket sessions to paired local machines.

Each paired machine runs the `tempo-local` companion, which connects out
to Tempo (outbound TCP, so NAT-safe) and speaks a minimal JSON-RPC 2.0
protocol modelled on MCP:
    - `initialize`   : handshake; local side announces platform + hostname
    - `tools/list`   : local side returns the tool specs it offers
    - `tools/call`   : remote invocation, we push, local executes, we wait

This module is transport-agnostic in the sense that it does not import
FastAPI/WebSocket — api/mcp.py wires the actual socket to a MCPSession
instance here. That keeps the business logic unit-testable.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)


# -------- protocol constants --------

PROTOCOL_VERSION = "tempo-mcp/0.1"
CALL_TIMEOUT_DEFAULT = 60.0   # seconds; a slow tool_call fails rather than hangs the LLM loop


# -------- in-memory session --------

@dataclass
class MCPSession:
    """One live connection to a paired machine.

    `send_raw` is a coroutine supplied by the transport layer (api/mcp.py)
    that writes a JSON frame to the WebSocket. Everything else lives here.
    """
    machine_id: int
    machine_name: str
    send_raw: Callable[[dict], Awaitable[None]]
    tools: list[dict] = field(default_factory=list)   # cached tools/list result
    connected_at: float = field(default_factory=time.time)
    loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)
    _pending: dict[str, asyncio.Future] = field(default_factory=dict)

    # ---------- inbound ----------

    def on_message(self, msg: dict) -> None:
        """Called by the transport for every frame from the companion."""
        # Only responses come back here — the companion is server-side in MCP terms,
        # so it answers requests we initiated. We never expect it to initiate.
        mid = msg.get("id")
        if mid is None:
            # Companion is not supposed to send notifications yet; log & drop.
            log.debug("machine %s sent id-less frame: %s", self.machine_id, msg)
            return
        fut = self._pending.pop(str(mid), None)
        if fut is None or fut.done():
            return
        if "error" in msg:
            err = msg["error"] or {}
            fut.set_exception(MCPRemoteError(
                code=err.get("code", -1),
                message=err.get("message", "unknown error"),
                data=err.get("data"),
            ))
        else:
            fut.set_result(msg.get("result"))

    # ---------- outbound ----------

    async def _request(self, method: str, params: dict | None = None,
                       timeout: float = CALL_TIMEOUT_DEFAULT) -> Any:
        running_loop = asyncio.get_running_loop()
        if self.loop is not None and self.loop is not running_loop and not self.loop.is_closed() and self.loop.is_running():
            cfut = asyncio.run_coroutine_threadsafe(
                self._request(method, params=params, timeout=timeout),
                self.loop,
            )
            return await asyncio.wrap_future(cfut)
        rid = secrets.token_hex(6)
        frame = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            frame["params"] = params
        fut: asyncio.Future = running_loop.create_future()
        self._pending[rid] = fut
        try:
            await self.send_raw(frame)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise MCPRemoteError(code=-32001, message=f"timeout after {timeout}s")
        finally:
            self._pending.pop(rid, None)

    async def initialize(self) -> dict:
        return await self._request("initialize", {"protocolVersion": PROTOCOL_VERSION})

    async def list_tools(self) -> list[dict]:
        res = await self._request("tools/list", {}, timeout=15.0)
        tools = (res or {}).get("tools", [])
        self.tools = tools
        return tools

    async def call_tool(self, name: str, arguments: dict,
                        timeout: float = CALL_TIMEOUT_DEFAULT) -> Any:
        return await self._request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
        )

    def close(self, reason: str = "disconnected") -> None:
        """Cancel all pending calls. Called by the transport on socket close."""
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(MCPRemoteError(code=-32000, message=reason))
        self._pending.clear()


class MCPRemoteError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


# -------- global session registry (one process = one dict) --------

_sessions: dict[int, MCPSession] = {}


def register_session(session: MCPSession) -> None:
    if session.loop is None:
        try:
            session.loop = asyncio.get_running_loop()
        except RuntimeError:
            session.loop = None
    prev = _sessions.pop(session.machine_id, None)
    if prev is not None:
        # Same machine reconnected; cancel the stale one's pending calls.
        prev.close(reason="replaced by new connection")
    _sessions[session.machine_id] = session


def unregister_session(machine_id: int) -> None:
    s = _sessions.pop(machine_id, None)
    if s is not None:
        s.close(reason="disconnected")


def get_session(machine_id: int) -> MCPSession | None:
    return _sessions.get(machine_id)


def list_online_machines() -> list[int]:
    return list(_sessions.keys())


def enqueue_for_offline_machines(tool_name: str, arguments: dict) -> list[int]:
    """Queue a lightweight task (`desktop_notify` or `write_file`) for enabled paired
    machines that are currently offline, so it runs automatically on next reconnect."""
    try:
        from core import db as _db
        machines = _db.list_machines()
    except Exception:
        return []

    queued_for: list[int] = []
    for m in machines:
        mid = int(m["id"])
        # Only queue for enabled, already-paired machines (pair_code consumed) that are currently offline
        if not m.get("enabled") or m.get("pair_code") is not None or mid in _sessions:
            continue
        cached_tools = m.get("tools") or []
        if cached_tools and not any(t.get("name") == tool_name for t in cached_tools):
            continue
        try:
            _db.enqueue_machine_task(mid, tool_name, arguments)
            queued_for.append(mid)
        except Exception as exc:  # noqa: BLE001
            log.debug("enqueue_for_offline_machines failed for machine %s: %s", mid, exc)
    return queued_for


async def flush_offline_queue(session: MCPSession) -> int:
    """Deliver all queued tasks (notifications, generated Office files) to a machine
    immediately after it reconnects and discovers its tools."""
    from core import db as _db
    try:
        pending = _db.list_queued_machine_tasks(session.machine_id, limit=50)
    except Exception:
        return 0
    if not pending:
        return 0

    supported = {t.get("name") for t in (session.tools or []) if isinstance(t, dict)}
    delivered = 0
    for item in pending:
        qid = int(item["id"])
        tname = str(item.get("tool_name") or "")
        targs = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
        if supported and tname not in supported:
            _db.resolve_queued_machine_task(qid, status="failed")
            continue
        try:
            res = await session.call_tool(tname, targs, timeout=20.0)
            ok = not (isinstance(res, dict) and res.get("ok") is False)
            _db.resolve_queued_machine_task(qid, status="delivered" if ok else "failed")
            if ok:
                delivered += 1
        except Exception as exc:  # noqa: BLE001
            log.debug("flush_offline_queue item #%s on machine %s deferred: %s", qid, session.machine_id, exc)
            break
    if delivered:
        log.info("machine %s flushed %d queued offline tasks", session.machine_id, delivered)
    return delivered


def push_desktop_notify(title: str, body: str, timeout: float = 8.0, queue_if_offline: bool = True) -> int:
    """Push a desktop toast to all online paired local machines (and optionally queue
    for enabled paired offline machines so reminders arrive when the PC turns back on).

    Safe to call from synchronous worker threads (`asyncio.to_thread`) as well
    as from an active event loop. Returns the number of online machines notified.
    """
    payload = {"title": str(title or "")[:200], "body": str(body or "")[:500]}
    sessions = list(_sessions.values())
    if not sessions:
        if queue_if_offline:
            enqueue_for_offline_machines("desktop_notify", payload)
        return 0

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    async def _fire_and_forget(sess: MCPSession) -> None:
        try:
            await sess.call_tool("desktop_notify", payload, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            log.debug("async push_desktop_notify to machine %s failed: %s", sess.machine_id, exc)

    delivered = 0
    for s in sessions:
        # If tools were already discovered and desktop_notify isn't supported, skip
        if s.tools and not any(t.get("name") == "desktop_notify" for t in s.tools):
            continue
        target_loop = s.loop
        if target_loop is None or target_loop.is_closed():
            continue
        try:
            if running_loop is target_loop:
                target_loop.create_task(_fire_and_forget(s))
                delivered += 1
            elif target_loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(
                    s.call_tool("desktop_notify", payload, timeout=timeout),
                    target_loop,
                )
                res = fut.result(timeout=timeout + 0.5)
                if not (isinstance(res, dict) and res.get("ok") is False):
                    delivered += 1
        except Exception as exc:  # noqa: BLE001
            log.debug("push_desktop_notify to machine %s skipped: %s", s.machine_id, exc)
    if queue_if_offline:
        enqueue_for_offline_machines("desktop_notify", payload)
    return delivered


# -------- integration with Tempo's tool registry --------

# One tool per capability, shared by every paired machine. The agent picks a
# target by passing `machine_id` (optional; if exactly one machine is online
# or paired, it's chosen automatically).

TOOL_PREFIX = "local_"


def _reg_name(remote_tool: str) -> str:
    return f"{TOOL_PREFIX}{remote_tool}"


def _inject_machine_id_prop(schema: dict) -> dict:
    """Return a copy of the tool's inputSchema with an optional `machine_id` property."""
    out = dict(schema or {"type": "object", "properties": {}})
    props = dict(out.get("properties") or {})
    if "machine_id" not in props:
        props["machine_id"] = {
            "type": "integer",
            "description": "ID của máy local cần chạy (xem trong UI 'Máy của tôi'). "
                           "Bỏ qua nếu chỉ có 1 máy Online — hệ thống tự chọn.",
        }
    out["properties"] = props
    return out


def refresh_machine_tools(machine_id: int, tools: list[dict]) -> None:
    """Cache this machine's tool list in the DB and re-aggregate the universal
    tool registry so the LLM sees one tool per capability across every machine."""
    from core import db as _db
    _db.update_machine_tools(machine_id, tools)
    _rebuild_universal_tools()


def forget_machine(machine_id: int) -> None:
    """Called when a machine is deleted or its session ends — re-aggregates so
    tools offered only by that machine disappear from the registry."""
    _rebuild_universal_tools()


def _rebuild_universal_tools() -> None:
    """Take the union of (name, inputSchema, description) across every enabled
    machine in the DB and register one ToolSpec per unique remote tool name."""
    from agent.tools import _registry, ToolSpec
    from core import db as _db

    # Drop every current local_* tool so stale ones are gone.
    for name in list(_registry.keys()):
        if name.startswith(TOOL_PREFIX):
            _registry.pop(name, None)

    aggregate: dict[str, dict] = {}   # remote_tool_name → {description, inputSchema, machine_ids}
    try:
        machines = _db.list_machines()
    except Exception:
        return

    for m in machines:
        if not m.get("enabled"):
            continue
        for t in m.get("tools") or []:
            rname = t.get("name")
            if not rname:
                continue
            entry = aggregate.setdefault(rname, {
                "description": t.get("description") or rname,
                "inputSchema": t.get("inputSchema") or t.get("parameters") or {"type": "object", "properties": {}},
                "machine_ids": [],
            })
            entry["machine_ids"].append(m["id"])

    for rname, entry in aggregate.items():
        reg = _reg_name(rname)
        desc = entry["description"]
        # Make it clear the tool runs on the user's machine and how to target one.
        if len(entry["machine_ids"]) > 1:
            desc = f"[máy local] {desc} — nhiều máy đã ghép, dùng `machine_id` để chọn."
        else:
            desc = f"[máy local] {desc}"
        _registry[reg] = ToolSpec(
            name=reg,
            description=desc,
            parameters=_inject_machine_id_prop(entry["inputSchema"]),
            handler=_make_universal_handler(rname),
            is_async=True,
        )


def _make_universal_handler(remote_tool: str):
    async def handler(**kwargs):
        machine_id = kwargs.pop("machine_id", None)

        # Target selection — if none given, auto-pick when there's no ambiguity.
        if machine_id is None:
            online = list_online_machines()
            if len(online) == 1:
                machine_id = online[0]
            elif len(online) == 0:
                return {"ok": False,
                        "error": "Không có máy local nào đang Online. Mở companion (tempo-local run) rồi thử lại."}
            else:
                return {"ok": False,
                        "error": f"Có {len(online)} máy Online. Thêm `machine_id` vào tham số để chọn (các id: {online})."}

        session = _sessions.get(machine_id)
        if session is None:
            return {"ok": False,
                    "error": f"Máy #{machine_id} chưa Online — mở tempo-local trên máy đó rồi thử lại."}

        try:
            result = await session.call_tool(remote_tool, kwargs)
        except MCPRemoteError as e:
            return {"ok": False, "error": e.message, "code": e.code}
        if isinstance(result, dict):
            # Thin-Client Server Offload: if the lightweight companion streamed raw base64
            # bytes for an Office/PDF document (.docx, .xlsx, .pptx, .pdf) or image (.png, .jpg...),
            # parse/OCR it right here on the Server so the user's PC needs zero heavy libraries!
            if (
                remote_tool == "read_file"
                and result.get("ok") is True
                and result.get("encoding") == "base64"
                and isinstance(result.get("content_b64"), str)
            ):
                from tools.doc_reader import decode_and_extract_b64, image_mime_for_path, is_image_path
                fname = str(result.get("path") or kwargs.get("path") or "")
                if is_image_path(fname):
                    mime = str(result.get("mime_type") or image_mime_for_path(fname))
                    try:
                        from agent.llm import get_llm
                        llm = get_llm()
                        if hasattr(llm, "analyze_image_b64"):
                            v_resp = await llm.analyze_image_b64(result["content_b64"], mime_type=mime)
                            return {
                                "ok": True,
                                "path": result.get("path") or fname,
                                "size": result.get("size"),
                                "format": "image_vision_ocr",
                                "mime_type": mime,
                                "content": (v_resp.content or "").strip(),
                                "parsed_on_server": True,
                            }
                    except Exception as exc:  # noqa: BLE001
                        return {
                            "ok": False,
                            "error": f"Mô hình AI hiện tại chưa hỗ trợ đọc hình ảnh trực tiếp (Vision): {exc}",
                        }
                parsed = decode_and_extract_b64(result["content_b64"], filename=fname)
                if not parsed.get("ok"):
                    return parsed
                return {
                    "ok": True,
                    "path": result.get("path") or fname,
                    "size": result.get("size", parsed.get("size")),
                    "format": parsed.get("format"),
                    "content": parsed["content"],
                    "truncated": parsed.get("truncated", False),
                    "parsed_on_server": True,
                }
            return result
        return {"ok": True, "result": result}

    return handler


# -------- restore cached tools on startup (so UI shows them while machine is offline) --------

def register_cached_tools_from_db() -> None:
    """At process start, aggregate the universal tool set from every paired
    machine's cached tool list. Offline machines' handlers will say so until
    their companion reconnects."""
    try:
        _rebuild_universal_tools()
    except Exception:
        log.exception("could not restore cached machine tools")


__all__ = [
    "MCPSession",
    "MCPRemoteError",
    "register_session",
    "unregister_session",
    "get_session",
    "list_online_machines",
    "push_desktop_notify",
    "refresh_machine_tools",
    "forget_machine",
    "register_cached_tools_from_db",
    "PROTOCOL_VERSION",
]
