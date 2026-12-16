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
        rid = secrets.token_hex(6)
        frame = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            frame["params"] = params
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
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


# -------- integration with Tempo's tool registry --------

def _machine_tool_name(machine_id: int, tool_name: str) -> str:
    # Mirror the connectors' __<id> suffix pattern so UI/log parsing stays consistent.
    return f"local_{tool_name}__m{machine_id}"


def refresh_machine_tools(machine_id: int, tools: list[dict]) -> None:
    """Register (or refresh) tools for one machine in the agent registry.

    Called by api/mcp.py after a successful tools/list exchange.
    """
    from agent.tools import _registry, ToolSpec
    from core import db as _db

    _db.update_machine_tools(machine_id, tools)
    machine = _db.get_machine(machine_id) or {}
    label = machine.get("name") or f"máy #{machine_id}"

    # Remove any stale entries for this machine first.
    _clear_machine_tools(machine_id)

    for t in tools:
        remote_name = t.get("name")
        if not remote_name or not isinstance(remote_name, str):
            continue
        reg_name = _machine_tool_name(machine_id, remote_name)
        params = t.get("inputSchema") or t.get("parameters") or {"type": "object", "properties": {}}
        description = t.get("description") or f"{remote_name} trên máy local"
        _registry[reg_name] = ToolSpec(
            name=reg_name,
            description=f"[{label}] {description}",
            parameters=params,
            handler=_make_handler(machine_id, remote_name),
            is_async=True,
        )


def _clear_machine_tools(machine_id: int) -> None:
    from agent.tools import _registry
    suffix = f"__m{machine_id}"
    for name in list(_registry.keys()):
        if name.endswith(suffix) and name.startswith("local_"):
            _registry.pop(name, None)


def forget_machine(machine_id: int) -> None:
    """Called when a machine is deleted or its session ends and we want tools gone."""
    _clear_machine_tools(machine_id)


def _make_handler(machine_id: int, remote_tool: str):
    async def handler(**kwargs):
        session = _sessions.get(machine_id)
        if session is None:
            return {"ok": False, "error": "Máy chưa online — mở companion app trên máy đó rồi thử lại."}
        try:
            result = await session.call_tool(remote_tool, kwargs)
        except MCPRemoteError as e:
            return {"ok": False, "error": e.message, "code": e.code}
        # Companion returns {"ok": True/False, ...} by convention; pass it through unchanged
        # so the LLM sees the same shape as native connectors.
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}
    return handler


# -------- restore cached tools on startup (so UI shows them while machine is offline) --------

def register_cached_tools_from_db() -> None:
    """At process start, re-register tool stubs for every known machine so the LLM
    can plan with them. The handler will say "máy chưa online" until the machine
    actually connects and refresh_machine_tools gets called with fresh data."""
    from core import db as _db
    try:
        for m in _db.list_machines():
            if m.get("enabled") and m.get("tools"):
                refresh_machine_tools(m["id"], m["tools"])
    except Exception:
        log.exception("could not restore cached machine tools")


__all__ = [
    "MCPSession",
    "MCPRemoteError",
    "register_session",
    "unregister_session",
    "get_session",
    "list_online_machines",
    "refresh_machine_tools",
    "forget_machine",
    "register_cached_tools_from_db",
    "PROTOCOL_VERSION",
]
