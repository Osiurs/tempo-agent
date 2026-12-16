"""WebSocket endpoint for paired local machines + REST endpoints for pairing.

Flow:
1. UI calls POST /api/machines to request a pair code; Tempo returns a 6-char
   code and a long-lived token. The companion gets the code from the user
   (the UI displays it) and uses it to open the WebSocket.
2. Companion connects to  ws://<tempo-host>/ws/mcp?code=ABCDEF  with an
   `initialize` request. On success, Tempo returns the token and the session
   is authed.
3. Reconnects use  ws://<tempo-host>/ws/mcp?token=<token>  directly.

The WebSocket carries JSON-RPC 2.0 frames; agent/mcp_bridge.py owns the
protocol state machine.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from agent import mcp_bridge
from core import db

log = logging.getLogger(__name__)
router = APIRouter()

PAIR_CODE_TTL_SECONDS = 15 * 60       # 15 minutes
PAIR_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # dropped look-alikes 0/O/1/I/L


def _new_pair_code() -> str:
    return "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(6))


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _utc_iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


# ====================== REST ======================

class MachineCreate(BaseModel):
    name: str


class MachineReadPublic(BaseModel):
    id: int
    name: str
    platform: str
    hostname: str
    enabled: bool
    last_seen_at: str | None = None
    online: bool
    tools: list[dict]
    pair_code: str | None = None
    pair_expires_at: str | None = None


class MachineUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None


def _to_public(row: dict) -> dict:
    online = mcp_bridge.get_session(row["id"]) is not None
    return {
        "id": row["id"],
        "name": row["name"],
        "platform": row.get("platform") or "",
        "hostname": row.get("hostname") or "",
        "enabled": bool(row.get("enabled")),
        "last_seen_at": row.get("last_seen_at"),
        "online": online,
        "tools": row.get("tools") or [],
        "pair_code": row.get("pair_code"),
        "pair_expires_at": row.get("pair_expires_at"),
    }


@router.get("/api/machines")
def list_machines() -> list[dict]:
    return [_to_public(m) for m in db.list_machines()]


@router.post("/api/machines")
def create_machine_pairing(data: MachineCreate) -> dict:
    """Generate a one-time pair code + long-lived token for a new machine."""
    name = (data.name or "").strip()
    if not name:
        raise HTTPException(400, "name không được để trống")
    token = _new_token()
    code = _new_pair_code()
    expires_at = _utc_iso(datetime.now(timezone.utc) + timedelta(seconds=PAIR_CODE_TTL_SECONDS))
    mid = db.create_machine_pairing(name=name, token=token, pair_code=code,
                                    pair_expires_at=expires_at)
    row = db.get_machine(mid) or {}
    public = _to_public(row)
    # Only this response ever exposes the token — the UI needs it to show the
    # install command to the user. From here on the UI shows only the pair code.
    public["token"] = token
    return public


@router.patch("/api/machines/{machine_id}")
def update_machine(machine_id: int, data: MachineUpdate) -> dict:
    payload = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
    if not payload:
        raise HTTPException(400, "Không có trường nào để sửa")
    if not db.update_machine(machine_id, **payload):
        raise HTTPException(404, "Không thấy máy")
    row = db.get_machine(machine_id)
    if payload.get("enabled") is False:
        # Kick any live session and drop registered tools.
        mcp_bridge.unregister_session(machine_id)
        mcp_bridge.forget_machine(machine_id)
    return _to_public(row)


@router.delete("/api/machines/{machine_id}")
def delete_machine(machine_id: int) -> dict:
    if not db.get_machine(machine_id):
        raise HTTPException(404, "Không thấy máy")
    mcp_bridge.unregister_session(machine_id)
    mcp_bridge.forget_machine(machine_id)
    db.delete_machine(machine_id)
    return {"ok": True}


# ====================== WebSocket ======================

async def _send(ws: WebSocket, frame: dict) -> None:
    await ws.send_text(json.dumps(frame, ensure_ascii=False))


def _authenticate(code: str | None, token: str | None) -> tuple[dict | None, str]:
    """Return (machine_row, failure_reason). On success, failure_reason is ''."""
    if token:
        row = db.get_machine_by_token(token)
        if row is None:
            return None, "token không hợp lệ"
        if not row.get("enabled"):
            return None, "máy đã bị tắt trong Tempo"
        return row, ""
    if code:
        row = db.get_machine_by_pair_code(code.strip().upper())
        if row is None:
            return None, "mã pair không hợp lệ"
        expires_at = row.get("pair_expires_at")
        if expires_at:
            try:
                exp = datetime.fromisoformat(expires_at)
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) > exp:
                    return None, "mã pair đã hết hạn — tạo mã mới trong UI"
            except ValueError:
                pass
        return row, ""
    return None, "thiếu code hoặc token"


@router.websocket("/ws/mcp")
async def mcp_endpoint(ws: WebSocket):
    """Reverse MCP channel: the companion speaks as an MCP server, but connects
    out to us, so JSON-RPC requests flow server → companion."""
    await ws.accept()

    params = dict(ws.query_params)
    code = params.get("code")
    token = params.get("token")

    row, failure = _authenticate(code, token)
    if row is None:
        await _send(ws, {"jsonrpc": "2.0", "method": "auth/failed",
                         "params": {"reason": failure}})
        await ws.close(code=4401)
        return

    machine_id = row["id"]
    machine_name = row["name"]
    # First message after auth: tell the companion whether it needs to send
    # back its token (only on pairing) and what protocol we speak.
    is_pairing = code is not None and row.get("pair_code") is not None
    hello: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": "auth/ok",
        "params": {
            "machine_id": machine_id,
            "machine_name": machine_name,
            "protocolVersion": mcp_bridge.PROTOCOL_VERSION,
        },
    }
    if is_pairing:
        # On a fresh pair, hand over the long-lived token so the companion
        # can store it locally and reconnect later without the code.
        hello["params"]["token"] = row["token"]
    await _send(ws, hello)

    # Build the session.
    async def _send_raw(frame: dict) -> None:
        await _send(ws, frame)

    session = mcp_bridge.MCPSession(
        machine_id=machine_id,
        machine_name=machine_name,
        send_raw=_send_raw,
    )
    mcp_bridge.register_session(session)

    # Reader task: receive frames, hand to session.on_message for responses,
    # or process companion-initiated notifications (platform/hostname + tools list).
    try:
        # Companion posts `client/hello` as a notification right after auth/ok,
        # giving us platform + hostname. We don't block waiting; it comes in
        # the main receive loop below.
        while True:
            raw = await ws.receive_text()
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                log.warning("machine %s sent invalid JSON", machine_id)
                continue

            method = frame.get("method")
            if method == "client/hello":
                p = frame.get("params") or {}
                platform = p.get("platform", "")
                hostname = p.get("hostname", "")
                # Always clear the pair code on the first successful hello —
                # whether the companion authed via code OR via a token that was
                # still attached to a row holding an unconsumed code.
                fresh = db.get_machine(machine_id) or {}
                if fresh.get("pair_code"):
                    db.consume_pair_code(machine_id, platform, hostname)
                else:
                    db.touch_machine(machine_id)
                    with db.connect() as conn:
                        conn.execute(
                            "UPDATE machines SET platform = ?, hostname = ? WHERE id = ?",
                            (platform, hostname, machine_id),
                        )
                # Kick off tool discovery asynchronously so we don't block the reader.
                asyncio.create_task(_discover_tools(session))
            elif "id" in frame:
                session.on_message(frame)
            elif method:
                log.debug("machine %s sent notification %s", machine_id, method)
            else:
                log.debug("machine %s sent mystery frame %s", machine_id, frame)
    except WebSocketDisconnect:
        log.info("machine %s disconnected", machine_id)
    except Exception:
        log.exception("ws loop crashed for machine %s", machine_id)
    finally:
        mcp_bridge.unregister_session(machine_id)


async def _discover_tools(session: mcp_bridge.MCPSession) -> None:
    try:
        tools = await session.list_tools()
        mcp_bridge.refresh_machine_tools(session.machine_id, tools)
        log.info("machine %s registered %d tools", session.machine_id, len(tools))
    except mcp_bridge.MCPRemoteError as e:
        # Common & benign: pair_once closes its WS right after receiving the token,
        # so this call races with disconnect. The real serve session will try again.
        log.info("tools/list on machine %s skipped: %s", session.machine_id, e)
    except Exception:
        log.exception("tools/list failed for machine %s", session.machine_id)
