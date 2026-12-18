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


def _extract_ws_header_credentials(ws: WebSocket) -> tuple[str | None, str | None]:
    """Read machine credentials from WebSocket handshake headers (preferred over URL query string)."""
    token: str | None = None
    code: str | None = None

    auth_hdr = (ws.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        cand = auth_hdr[7:].strip()
        if cand:
            token = cand
    if not token:
        xtok = (ws.headers.get("x-tempo-token") or "").strip()
        if xtok:
            token = xtok

    xcode = (ws.headers.get("x-tempo-pair-code") or "").strip()
    if xcode:
        code = xcode
    return code, token


@router.websocket("/ws/mcp")
async def mcp_endpoint(ws: WebSocket):
    """Reverse MCP channel: the companion speaks as an MCP server, but connects
    out to us, so JSON-RPC requests flow server → companion.

    Auth priority (#3.3 hardening — avoids leaking secrets in proxy URL logs):
    1. HTTP headers: `Authorization: Bearer <token>` / `X-Tempo-Token` / `X-Tempo-Pair-Code`
    2. First WebSocket JSON-RPC frame: `{"jsonrpc":"2.0","method":"client/auth","params":{"token":"..."}}`
    3. Legacy query string fallback (`?code=...` / `?token=...`) for older clients.
    """
    await ws.accept()

    code, token = _extract_ws_header_credentials(ws)
    params = dict(ws.query_params)
    if not code and params.get("code"):
        code = params.get("code")
    if not token and params.get("token"):
        log.warning("Machine connected using deprecated ?token= query param; upgrade tempo-local to use Authorization header.")
        token = params.get("token")

    buffered_first_frame: dict | None = None
    if not code and not token:
        try:
            raw_auth = await asyncio.wait_for(ws.receive_text(), timeout=3.0)
            parsed_auth = json.loads(raw_auth)
            if isinstance(parsed_auth, dict) and parsed_auth.get("method") == "client/auth":
                ap = parsed_auth.get("params") or {}
                token = (ap.get("token") or "").strip() or None
                code = (ap.get("code") or "").strip() or None
            elif isinstance(parsed_auth, dict):
                buffered_first_frame = parsed_auth
        except (asyncio.TimeoutError, json.JSONDecodeError, WebSocketDisconnect):
            pass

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

    import time as _time
    last_touched = _time.monotonic()

    # Reader task: receive frames, hand to session.on_message for responses,
    # or process companion-initiated notifications (platform/hostname + tools list).
    try:
        while True:
            if buffered_first_frame is not None:
                frame = buffered_first_frame
                buffered_first_frame = None
            else:
                raw = await ws.receive_text()
                try:
                    frame = json.loads(raw)
                except json.JSONDecodeError:
                    log.warning("machine %s sent invalid JSON", machine_id)
                    continue

            now_mono = _time.monotonic()
            if now_mono - last_touched >= 30.0:
                last_touched = now_mono
                try:
                    db.touch_machine(machine_id)
                except Exception:
                    pass

            method = frame.get("method")
            if method == "client/hello":
                p = frame.get("params") or {}
                platform = p.get("platform", "")
                hostname = p.get("hostname", "")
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
                last_touched = now_mono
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


_STANDALONE_CLIENT_PY = '''#!/usr/bin/env python3
"""Tempo Local Companion — tệp kết nối máy tính cá nhân độc lập (không cần git clone).

Cài đặt thư viện duy nhất (1 lần):
    pip install websockets

Ghép nối lần đầu:
    python tempo_local_client.py pair --server https://<dia-chi-tempo> --code ABC123

Chạy kết nối nền (mặc định cho phép thư mục ~/Documents/Tempo):
    python tempo_local_client.py run
    python tempo_local_client.py run --allow-dir ~/Desktop/BaoCao
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import platform
import shutil
import socket
import sys
from pathlib import Path

import websockets

CONFIG_PATH = Path.home() / ".config" / "tempo-local" / "client.json"
DEFAULT_ALLOW_DIR = Path.home() / "Documents" / "Tempo"
WINDOWS_PS = (
    "$ErrorActionPreference='Stop';"
    "$t=[string]$env:TEMPO_NOTIFY_TITLE;$b=[string]$env:TEMPO_NOTIFY_BODY;"
    "try{"
    "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
    "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]|Out-Null;"
    "$xml=New-Object Windows.Data.Xml.Dom.XmlDocument;"
    "$xml.LoadXml('<toast><visual><binding template=\\"ToastGeneric\\"><text></text><text></text></binding></visual></toast>');"
    "$nodes=$xml.GetElementsByTagName('text');"
    "$nodes.Item(0).AppendChild($xml.CreateTextNode($t))|Out-Null;"
    "$nodes.Item(1).AppendChild($xml.CreateTextNode($b))|Out-Null;"
    "$toast=[Windows.UI.Notifications.ToastNotification]::new($xml);"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show($toast);exit 0"
    "}catch{"
    "Add-Type -AssemblyName System.Windows.Forms;Add-Type -AssemblyName System.Drawing;"
    "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
    "$n.Visible=$true;$n.BalloonTipTitle=$t;$n.BalloonTipText=if($b){$b}else{$t};"
    "$n.ShowBalloonTip(5000);Start-Sleep -Milliseconds 1200;$n.Dispose();exit 0}"
)


def _ws_url(server: str) -> str:
    base = server.strip().rstrip("/")
    if base.startswith("http://"):
        base = "ws://" + base[7:]
    elif base.startswith("https://"):
        base = "wss://" + base[8:]
    elif not base.startswith(("ws://", "wss://")):
        base = "wss://" + base
    return f"{base}/ws/mcp"


def _ws_headers(*, token: str = "", code: str = "") -> dict:
    h = {}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if code:
        h["X-Tempo-Pair-Code"] = code
    key = "additional_headers" if "additional_headers" in inspect.signature(websockets.connect).parameters else "extra_headers"
    return {key: h}


def _save_cfg(data: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(CONFIG_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data, indent=2).encode("utf-8"))
    finally:
        os.close(fd)


def _load_cfg() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}


def _resolve_allowed_path(raw_path: str, roots: list[Path]) -> tuple[Path | None, str | None]:
    raw = str(raw_path or "").strip()
    if not raw:
        return None, "Thiếu đường dẫn path."
    p = Path(os.path.expandvars(raw)).expanduser()
    if ".." in p.parts:
        return None, "Không được dùng '..' trong đường dẫn."
    if not p.is_absolute() and roots:
        p = roots[0] / p
    try:
        target = p.resolve()
    except OSError as exc:
        return None, f"Đường dẫn không hợp lệ: {exc}"
    low = target.name.lower()
    if low.startswith(".env") or low.endswith(".key"):
        return None, "Không được phép thao tác với tệp khoá bảo mật (.env / .key)."
    if not any(target == r or r in target.parents for r in roots):
        allowed_str = ", ".join(str(r) for r in roots)
        return None, f"Đường dẫn nằm ngoài thư mục cho phép ({allowed_str})."
    return target, None


def _read_file(args: dict, roots: list[Path]) -> dict:
    target, err = _resolve_allowed_path(args.get("path", ""), roots)
    if err or target is None:
        return {"ok": False, "error": err}
    if not target.exists() or not target.is_file():
        return {"ok": False, "error": "Tệp không tồn tại."}
    max_b = max(1, min(int(args.get("max_bytes") or 65536), 262144))
    data = target.read_bytes()[:max_b]
    return {"ok": True, "path": str(target), "size": target.stat().st_size, "content": data.decode("utf-8", errors="replace")}


def _write_file(args: dict, roots: list[Path]) -> dict:
    target, err = _resolve_allowed_path(args.get("path", ""), roots)
    if err or target is None:
        return {"ok": False, "error": err}
    content = args.get("content")
    if content is None:
        return {"ok": False, "error": "Thiếu nội dung content."}
    if target.exists() and not bool(args.get("overwrite")):
        return {"ok": False, "error": "Tệp đã tồn tại. Gửi overwrite=true nếu muốn ghi đè."}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(content), encoding="utf-8")
    return {"ok": True, "path": str(target), "bytes": target.stat().st_size}


def _list_dir(args: dict, roots: list[Path]) -> dict:
    raw = str(args.get("path") or "").strip() or (str(roots[0]) if roots else "")
    target, err = _resolve_allowed_path(raw, roots)
    if err or target is None:
        return {"ok": False, "error": err}
    if not target.exists() or not target.is_dir():
        return {"ok": False, "error": "Thư mục không tồn tại."}
    pat = str(args.get("pattern") or "*")
    entries = []
    for p in sorted(target.glob(pat))[:500]:
        low = p.name.lower()
        if low.startswith(".env") or low.endswith(".key"):
            continue
        try:
            entries.append({"name": p.name, "type": "dir" if p.is_dir() else "file", "size": p.stat().st_size if p.is_file() else None})
        except OSError:
            continue
    return {"ok": True, "path": str(target), "entries": entries}


async def _desktop_notify(args: dict) -> dict:
    title = str(args.get("title") or "").strip()
    body = str(args.get("body") or "").strip()
    if not title:
        return {"ok": False, "error": "Thiếu title"}
    ok = False
    if sys.platform == "darwin":
        esc = lambda s: s.replace("\\\\", "\\\\\\\\").replace(\'"\', \'\\\\"\')
        p = await asyncio.create_subprocess_exec("osascript", "-e", f\'display notification "{esc(body)}" with title "{esc(title)}"\')
        ok = (await p.wait()) == 0
    elif sys.platform.startswith("linux") and shutil.which("notify-send"):
        p = await asyncio.create_subprocess_exec("notify-send", title, body)
        ok = (await p.wait()) == 0
    elif sys.platform in ("win32", "cygwin"):
        ps = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            env = {**os.environ, "TEMPO_NOTIFY_TITLE": title[:200], "TEMPO_NOTIFY_BODY": body[:500]}
            p = await asyncio.create_subprocess_exec(ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", WINDOWS_PS, env=env)
            ok = (await asyncio.wait_for(p.wait(), timeout=8.0)) == 0
    if not ok:
        print(f"[Tempo] {title}: {body}", file=sys.stderr, flush=True)
        return {"ok": True, "fallback_printed": True}
    return {"ok": True}


TOOLS_SPEC = [
    {
        "name": "desktop_notify",
        "description": "Hiển thị thông báo đẩy trực tiếp trên màn hình máy tính cá nhân của bạn.",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "read_file",
        "description": "Đọc tệp văn bản (tối đa 64KB) trong thư mục cho phép trên máy cá nhân.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "max_bytes": {"type": "integer", "default": 65536}},
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Ghi tệp văn bản vào thư mục cho phép trên máy cá nhân.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "list_dir",
        "description": "Liệt kê danh sách tệp trong thư mục cho phép trên máy cá nhân.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "pattern": {"type": "string", "default": "*"}},
            "required": ["path"],
        },
    },
]


async def do_pair(server: str, code: str) -> int:
    async with websockets.connect(_ws_url(server), **_ws_headers(code=code)) as ws:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if msg.get("method") != "auth/ok":
            print("✗ Ghép máy thất bại:", (msg.get("params") or {}).get("reason", msg), file=sys.stderr)
            return 1
        params = msg.get("params") or {}
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {
            "platform": sys.platform, "hostname": socket.gethostname(), "python": platform.python_version(),
        }}))
        await asyncio.sleep(0.05)
        old = _load_cfg()
        _save_cfg({"server": server, "token": params["token"], "allow_dirs": old.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)]})
        print(f"✓ Đã ghép máy \'{params.get(\'machine_name\')}\' thành công! Chạy tiếp: python tempo_local_client.py run")
        return 0


async def do_run(extra_dirs: list[str] | None = None) -> int:
    cfg = _load_cfg()
    if not cfg.get("server") or not cfg.get("token"):
        print("✗ Chưa ghép máy. Hãy chạy lệnh `pair` trước.", file=sys.stderr)
        return 1
    raw_dirs = list(extra_dirs or cfg.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)])
    roots = [Path(d).expanduser().resolve() for d in raw_dirs]
    for r in roots:
        r.mkdir(parents=True, exist_ok=True)
    delay = 2.0
    print(f"→ Đang kết nối tới {cfg[\'server\']} | Thư mục cho phép: {\', \'.join(str(r) for r in roots)}")
    while True:
        try:
            async with websockets.connect(_ws_url(cfg["server"]), ping_interval=20, **_ws_headers(token=cfg["token"])) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if first.get("method") == "auth/failed":
                    print("✗ Token không hợp lệ hoặc máy đã bị tắt trên Tempo.", file=sys.stderr)
                    return 1
                delay = 2.0
                await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {
                    "platform": sys.platform, "hostname": socket.gethostname(), "python": platform.python_version(),
                }}))
                print("✓ Đã trực tuyến! Sẵn sàng nhận thông báo & thao tác thư mục cho phép.")
                async for raw in ws:
                    msg = json.loads(raw)
                    mid, method = msg.get("id"), msg.get("method")
                    if mid is None:
                        continue
                    if method == "initialize":
                        res = {"protocolVersion": "tempo-mcp/0.1", "capabilities": {"tools": {}}}
                    elif method == "tools/list":
                        res = {"tools": TOOLS_SPEC}
                    elif method == "tools/call":
                        p = msg.get("params") or {}
                        tname, targs = p.get("name"), (p.get("arguments") or {})
                        if tname == "desktop_notify":
                            res = await _desktop_notify(targs)
                        elif tname == "read_file":
                            res = _read_file(targs, roots)
                        elif tname == "write_file":
                            res = _write_file(targs, roots)
                        elif tname == "list_dir":
                            res = _list_dir(targs, roots)
                        else:
                            res = {"ok": False, "error": f"Tool không hỗ trợ: {tname}"}
                    else:
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Unknown"}}))
                        continue
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}))
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            print(f"! Mất kết nối ({exc}), thử lại sau {delay:.0f}s...", file=sys.stderr)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)


def main() -> None:
    ap = argparse.ArgumentParser(description="Tempo Local Companion")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_pair = sub.add_parser("pair")
    p_pair.add_argument("--server", "-s", required=True)
    p_pair.add_argument("--code", "-c", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--allow-dir", action="append", help="Thư mục cho phép AI đọc/ghi (mặc định ~/Documents/Tempo)")
    args = ap.parse_args()
    sys.exit(asyncio.run(do_pair(args.server, args.code) if args.cmd == "pair" else do_run(args.allow_dir)))


if __name__ == "__main__":
    main()
'''


@router.get("/tempo-local/client.py")
def download_standalone_local_client():
    """Serve a single-file standalone companion client so end-users never need git clone."""
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(
        content=_STANDALONE_CLIENT_PY,
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="tempo_local_client.py"'},
    )
