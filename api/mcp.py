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

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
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
"""Tempo Local Companion — ứng dụng kết nối máy tính cá nhân gọn nhẹ (Thin-Client).

- Nhấp đúp (hoặc chạy `python tempo_local_client.py`) để mở giao diện cửa sổ tiếng Việt,
  nhập mã 6 ký tự và chọn thư mục cho phép bằng chuột — KHÔNG cần gõ lệnh Terminal!
- Toàn bộ xử lý AI và trích xuất tài liệu (.docx, .xlsx, .pptx, .pdf) đều thực hiện trên Server;
  máy cá nhân chỉ tốn vài MB RAM cho kết nối WebSocket.

Dành cho người dùng nâng cao (CLI):
    python tempo_local_client.py pair --server https://<dia-chi-tempo> --code ABC123
    python tempo_local_client.py run --allow-dir ~/Documents/Tempo
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import inspect
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

try:
    import websockets
except ImportError:
    print("→ Đang tự động cài đặt thư viện kết nối gọn nhẹ (websockets)...", flush=True)
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "--user", "websockets"])
    import websockets

DEFAULT_SERVER = "__TEMPO_DEFAULT_SERVER__"
CONFIG_PATH = Path.home() / ".config" / "tempo-local" / "client.json"
DEFAULT_ALLOW_DIR = Path.home() / "Documents" / "Tempo"
BINARY_DOC_EXTS = {".docx", ".xlsx", ".pptx", ".pdf"}
MAX_BINARY_DOC_BYTES = 4 * 1024 * 1024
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
        os.write(fd, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    finally:
        os.close(fd)


def _load_cfg() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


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
    st_size = target.stat().st_size
    ext = target.suffix.lower()
    if ext in BINARY_DOC_EXTS:
        if st_size > MAX_BINARY_DOC_BYTES:
            return {"ok": False, "error": f"Tệp tài liệu quá lớn ({st_size // 1024} KB, tối đa 4 MB)."}
        raw = target.read_bytes()
        return {
            "ok": True,
            "path": str(target),
            "size": st_size,
            "encoding": "base64",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        }
    max_b = max(1, min(int(args.get("max_bytes") or 65536), 262144))
    with target.open("rb") as fp:
        data = fp.read(max_b)
    return {"ok": True, "path": str(target), "size": st_size, "content": data.decode("utf-8", errors="replace")}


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
        "description": "Đọc tệp văn bản hoặc tài liệu (.docx, .xlsx, .pptx, .pdf) trong thư mục cho phép trên máy cá nhân (Server sẽ tự trích xuất nội dung).",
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


async def do_pair(server: str, code: str, on_log=None) -> int:
    def _emit(msg: str) -> None:
        print(msg, flush=True)
        if on_log:
            on_log(msg)

    clean_code = (code or "").strip().upper()
    async with websockets.connect(_ws_url(server), max_size=8 * 2**20, **_ws_headers(code=clean_code)) as ws:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if msg.get("method") != "auth/ok":
            reason = (msg.get("params") or {}).get("reason", msg)
            _emit(f"✗ Ghép máy thất bại: {reason}")
            return 1
        params = msg.get("params") or {}
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {
            "platform": sys.platform, "hostname": socket.gethostname(), "python": platform.python_version(),
        }}))
        await asyncio.sleep(0.05)
        old = _load_cfg()
        _save_cfg({"server": server.strip(), "token": params["token"], "allow_dirs": old.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)]})
        _emit(f"✓ Đã ghép máy '{params.get('machine_name')}' thành công!")
        return 0


async def do_run(extra_dirs: list[str] | None = None, stop_event: asyncio.Event | None = None, on_status=None, on_log=None) -> int:
    def _emit(msg: str) -> None:
        print(msg, flush=True)
        if on_log:
            on_log(msg)

    cfg = _load_cfg()
    if not cfg.get("server") or not cfg.get("token"):
        _emit("✗ Chưa ghép máy. Hãy nhập Mã ghép nối 6 ký tự trước.")
        if on_status:
            on_status("unpaired")
        return 1
    raw_dirs = list(extra_dirs or cfg.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)])
    roots = [Path(d).expanduser().resolve() for d in raw_dirs]
    for r in roots:
        r.mkdir(parents=True, exist_ok=True)
    delay = 2.0
    _emit(f"→ Đang kết nối tới {cfg['server']} | Thư mục: {', '.join(str(r) for r in roots)}")
    while not (stop_event and stop_event.is_set()):
        try:
            if on_status:
                on_status("connecting")
            async with websockets.connect(_ws_url(cfg["server"]), max_size=8 * 2**20, ping_interval=20, **_ws_headers(token=cfg["token"])) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if first.get("method") == "auth/failed":
                    _emit("✗ Mã kết nối hết hiệu lực hoặc máy đã bị tắt trên Tempo.")
                    if on_status:
                        on_status("auth_failed")
                    return 1
                delay = 2.0
                await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {
                    "platform": sys.platform, "hostname": socket.gethostname(), "python": platform.python_version(),
                }}))
                if on_status:
                    on_status("online")
                _emit("✓ Đã trực tuyến! Sẵn sàng nhận thông báo & hỗ trợ tệp trên máy bạn.")
                while not (stop_event and stop_event.is_set()):
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.5)
                    except asyncio.TimeoutError:
                        continue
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
                        _emit(f"⚡ Trợ lý thực hiện: {tname}")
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
            if stop_event and stop_event.is_set():
                break
            if on_status:
                on_status("reconnecting")
            _emit(f"! Tạm mất kết nối ({exc}), tự thử lại sau {delay:.0f}s...")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
    return 0


def _set_autostart(enabled: bool) -> bool:
    script_path = Path(__file__).resolve()
    try:
        if sys.platform in ("win32", "cygwin"):
            appdata = os.environ.get("APPDATA")
            if not appdata:
                return False
            bat = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "TempoCompanion.bat"
            if enabled:
                pyw = Path(sys.executable).with_name("pythonw.exe")
                exe = str(pyw if pyw.exists() else Path(sys.executable))
                bat.write_text(f\'@echo off\\r\\nstart "" "{exe}" "{script_path}" gui\\r\\n\', encoding="utf-8")
            elif bat.exists():
                bat.unlink()
            return True
        if sys.platform == "darwin":
            plist = Path.home() / "Library" / "LaunchAgents" / "com.tempo.companion.plist"
            if enabled:
                plist.parent.mkdir(parents=True, exist_ok=True)
                plist.write_text(
                    \'<?xml version="1.0" encoding="UTF-8"?>\'
                    \'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\'
                    \'<plist version="1.0"><dict><key>Label</key><string>com.tempo.companion</string>\'
                    f\'<key>ProgramArguments</key><array><string>{sys.executable}</string><string>{script_path}</string><string>gui</string></array>\'
                    \'<key>RunAtLoad</key><true/></dict></plist>\',
                    encoding="utf-8",
                )
            elif plist.exists():
                plist.unlink()
            return True
        desktop = Path.home() / ".config" / "autostart" / "tempo-companion.desktop"
        if enabled:
            desktop.parent.mkdir(parents=True, exist_ok=True)
            desktop.write_text(
                f"[Desktop Entry]\\nType=Application\\nName=Tempo Companion\\nExec={sys.executable} {script_path} gui\\nX-GNOME-Autostart-enabled=true\\n",
                encoding="utf-8",
            )
        elif desktop.exists():
            desktop.unlink()
        return True
    except Exception:
        return False


def run_gui(initial_server: str = "", initial_code: str = "") -> int:
    try:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            raise RuntimeError("No GUI display")
        import tkinter as tk
        from tkinter import filedialog, messagebox
    except Exception:
        cfg = _load_cfg()
        srv = initial_server or cfg.get("server") or (DEFAULT_SERVER if not DEFAULT_SERVER.startswith("__") else "")
        if initial_code and srv:
            rc = asyncio.run(do_pair(srv, initial_code))
            if rc != 0:
                return rc
        return asyncio.run(do_run())

    cfg = _load_cfg()
    default_srv = initial_server or cfg.get("server") or ("" if DEFAULT_SERVER.startswith("__") else DEFAULT_SERVER)
    allow_dirs: list[str] = list(cfg.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)])

    root = tk.Tk()
    root.title("Tempo Companion — Kết nối Máy tính cá nhân")
    root.geometry("500x460")
    root.configure(padx=16, pady=14)

    status_var = tk.StringVar(value="⚪ Chưa kết nối")
    server_var = tk.StringVar(value=default_srv)
    code_var = tk.StringVar(value=(initial_code or "").strip().upper())
    dir_var = tk.StringVar(value=allow_dirs[0])
    autostart_var = tk.BooleanVar(value=bool(cfg.get("autostart", False)))

    tk.Label(root, text="Tempo Companion", font=("Segoe UI", 14, "bold")).pack(anchor="w")
    status_lbl = tk.Label(root, textvariable=status_var, font=("Segoe UI", 10, "bold"), fg="#047857")
    status_lbl.pack(anchor="w", pady=(2, 10))

    frm = tk.Frame(root)
    frm.pack(fill="x")
    tk.Label(frm, text="Địa chỉ máy chủ Tempo:").grid(row=0, column=0, sticky="w", pady=3)
    tk.Entry(frm, textvariable=server_var, width=42).grid(row=0, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=3)

    tk.Label(frm, text="Mã ghép máy (6 ký tự):").grid(row=1, column=0, sticky="w", pady=3)
    tk.Entry(frm, textvariable=code_var, width=18, font=("Consolas", 11, "bold")).grid(row=1, column=1, sticky="w", padx=(8, 0), pady=3)

    tk.Label(frm, text="Thư mục cho phép AI:").grid(row=2, column=0, sticky="w", pady=3)
    tk.Entry(frm, textvariable=dir_var, width=30).grid(row=2, column=1, sticky="ew", padx=(8, 4), pady=3)

    def _pick_folder():
        chosen = filedialog.askdirectory(initialdir=dir_var.get() or str(Path.home()))
        if chosen:
            dir_var.set(chosen)
            cur = _load_cfg()
            if cur:
                cur["allow_dirs"] = [chosen]
                _save_cfg(cur)

    tk.Button(frm, text="Chọn...", command=_pick_folder).grid(row=2, column=2, sticky="e", pady=3)
    frm.columnconfigure(1, weight=1)

    def _toggle_autostart():
        ok = _set_autostart(autostart_var.get())
        cur = _load_cfg()
        if cur:
            cur["autostart"] = bool(autostart_var.get() and ok)
            _save_cfg(cur)

    tk.Checkbutton(root, text="Tự động mở kết nối khi bật máy tính", variable=autostart_var, command=_toggle_autostart).pack(anchor="w", pady=(8, 6))

    log_box = tk.Text(root, height=9, state="disabled", font=("Consolas", 9), bg="#f4f4f5")
    log_box.pack(fill="both", expand=True, pady=(4, 10))

    worker_state: dict = {"loop": None, "stop": None, "thread": None}

    def _append_log(line: str):
        def _ui():
            log_box.configure(state="normal")
            log_box.insert("end", line + "\\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(0, _ui)

    def _update_status(st: str):
        mapping = {
            "online": ("🟢 Đang trực tuyến — Trợ lý Tempo đã sẵn sàng!", "#047857"),
            "connecting": ("🟡 Đang kết nối tới máy chủ Tempo...", "#b45309"),
            "reconnecting": ("🟡 Mất mạng tạm thời — đang tự kết nối lại...", "#b45309"),
            "auth_failed": ("🔴 Mã kết nối hết hạn — hãy nhập mã ghép 6 ký tự mới", "#be123c"),
            "unpaired": ("⚪ Chưa ghép nối — nhập mã 6 ký tự rồi bấm Kết nối", "#52525b"),
        }
        txt, col = mapping.get(st, ("⚪ Đã dừng", "#52525b"))
        root.after(0, lambda: (status_var.set(txt), status_lbl.configure(fg=col)))

    def _stop_worker():
        lp, st = worker_state.get("loop"), worker_state.get("stop")
        if lp and st and not lp.is_closed():
            lp.call_soon_threadsafe(st.set)

    def _start_connect():
        srv = server_var.get().strip()
        code = code_var.get().strip().upper()
        folder = dir_var.get().strip() or str(DEFAULT_ALLOW_DIR)
        if not srv:
            messagebox.showwarning("Thiếu địa chỉ", "Vui lòng nhập địa chỉ trang web Tempo của bạn.")
            return
        _stop_worker()

        def _bg():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_ev = asyncio.Event()
            worker_state["loop"] = loop
            worker_state["stop"] = stop_ev
            try:
                cur = _load_cfg()
                if code:
                    rc = loop.run_until_complete(do_pair(srv, code, on_log=_append_log))
                    if rc == 0:
                        root.after(0, lambda: code_var.set(""))
                    elif not cur.get("token"):
                        _update_status("auth_failed")
                        return
                cur = _load_cfg()
                cur["server"] = srv
                cur["allow_dirs"] = [folder]
                if cur.get("token"):
                    _save_cfg(cur)
                loop.run_until_complete(do_run([folder], stop_event=stop_ev, on_status=_update_status, on_log=_append_log))
            finally:
                loop.close()

        t = threading.Thread(target=_bg, daemon=True)
        worker_state["thread"] = t
        t.start()

    btn_row = tk.Frame(root)
    btn_row.pack(fill="x")
    tk.Button(btn_row, text="⚡ Ghép & Kết nối ngay", bg="#047857", fg="white", font=("Segoe UI", 10, "bold"), padx=14, pady=5, command=_start_connect).pack(side="left")
    tk.Button(btn_row, text="Tạm ngắt", padx=10, pady=5, command=lambda: (_stop_worker(), _update_status("stopped"))).pack(side="left", padx=8)

    if (cfg.get("token") and default_srv) or (initial_code and default_srv):
        root.after(250, _start_connect)

    root.protocol("WM_DELETE_WINDOW", lambda: (_stop_worker(), root.destroy()))
    root.mainloop()
    return 0


def main() -> None:
    if len(sys.argv) == 1:
        sys.exit(run_gui())
    ap = argparse.ArgumentParser(description="Tempo Local Companion")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_pair = sub.add_parser("pair")
    p_pair.add_argument("--server", "-s", required=True)
    p_pair.add_argument("--code", "-c", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--allow-dir", action="append", help="Thư mục cho phép AI đọc/ghi (mặc định ~/Documents/Tempo)")
    p_gui = sub.add_parser("gui")
    p_gui.add_argument("--server", "-s", default="")
    p_gui.add_argument("--code", "-c", default="")
    args = ap.parse_args()
    if args.cmd == "gui":
        sys.exit(run_gui(args.server, args.code))
    sys.exit(asyncio.run(do_pair(args.server, args.code) if args.cmd == "pair" else do_run(args.allow_dir)))


if __name__ == "__main__":
    main()
'''


def _safe_public_http_base(request) -> str:
    """Derive a clean, injection-safe http(s)://host[:port] URL from the incoming request."""
    import re
    from api.auth import is_https_request
    scheme = "https" if is_https_request(request) else "http"
    raw_host = (
        (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
        or (request.headers.get("host") or request.url.netloc or "").strip()
    )
    safe_host = re.sub(r"[^a-zA-Z0-9.\-:\[\]]", "", raw_host)[:120] or "127.0.0.1:8000"
    return f"{scheme}://{safe_host}"


def _sanitize_pair_code_param(code: str | None) -> str:
    import re
    m = re.match(r"^([A-Z0-9]{1,12})", (code or "").strip().upper())
    return m.group(1) if m else ""


@router.get("/tempo-local/client.py")
def download_standalone_local_client(request: Request):
    """Serve a single-file standalone companion client with the server URL pre-filled."""
    from fastapi.responses import PlainTextResponse
    base_url = _safe_public_http_base(request)
    rendered = _STANDALONE_CLIENT_PY.replace("__TEMPO_DEFAULT_SERVER__", base_url)
    return PlainTextResponse(
        content=rendered,
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="tempo_local_client.py"'},
    )


@router.get("/tempo-local/install.bat")
def download_windows_one_click_launcher(request: Request, code: str = ""):
    """1-click double-clickable Windows `.bat` launcher for non-technical users."""
    from fastapi.responses import PlainTextResponse
    base_url = _safe_public_http_base(request)
    safe_code = _sanitize_pair_code_param(code)
    code_arg = f' --code "{safe_code}"' if safe_code else ""
    bat = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title Tempo Companion - Ket noi May tinh ca nhan\r\n"
        "echo ======================================================\r\n"
        "echo   TEMPO COMPANION - DANG THIET LAP KET NOI TU DONG\r\n"
        "echo ======================================================\r\n"
        'set "TEMPO_DIR=%USERPROFILE%\\.tempo-local"\r\n'
        'if not exist "%TEMPO_DIR%" mkdir "%TEMPO_DIR%"\r\n'
        "where python >nul 2>nul\r\n"
        "if %ERRORLEVEL% EQU 0 (set \"PY_CMD=python\") else (\r\n"
        "  where py >nul 2>nul\r\n"
        "  if %ERRORLEVEL% EQU 0 (set \"PY_CMD=py -3\") else (\r\n"
        "    echo [!] May tinh chua cai Python. Dang mo trang tai Python chinh thuc...\r\n"
        "    start https://www.python.org/downloads/\r\n"
        "    pause\r\n"
        "    exit /b 1\r\n"
        "  )\r\n"
        ")\r\n"
        f'curl.exe -fsSL -H "ngrok-skip-browser-warning: 1" "{base_url}/tempo-local/client.py" -o "%TEMPO_DIR%\\tempo_local_client.py"\r\n'
        '%PY_CMD% -c "import websockets" >nul 2>nul || %PY_CMD% -m pip install --quiet --user websockets\r\n'
        f'%PY_CMD% "%TEMPO_DIR%\\tempo_local_client.py" gui --server "{base_url}"{code_arg}\r\n'
    )
    fname = f"Ket-noi-Tempo-{safe_code}.bat" if safe_code else "Ket-noi-Tempo.bat"
    return PlainTextResponse(
        content=bat,
        media_type="application/x-bat; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/tempo-local/install.command")
def download_unix_one_click_launcher(request: Request, code: str = ""):
    """1-click double-clickable macOS `.command` / Linux `.sh` launcher for non-technical users."""
    from fastapi.responses import PlainTextResponse
    base_url = _safe_public_http_base(request)
    safe_code = _sanitize_pair_code_param(code)
    code_arg = f' --code "{safe_code}"' if safe_code else ""
    script = (
        "#!/usr/bin/env bash\n"
        "set -e\n"
        'echo "======================================================"\n'
        'echo "  TEMPO COMPANION — ĐANG THIẾT LẬP KẾT NỐI TỰ ĐỘNG"\n'
        'echo "======================================================"\n'
        'TEMPO_DIR="$HOME/.tempo-local"\n'
        'mkdir -p "$TEMPO_DIR"\n'
        "if ! command -v python3 >/dev/null 2>&1; then\n"
        '  echo "✗ Máy chưa có Python 3. Vui lòng cài từ https://www.python.org/downloads/"\n'
        "  read -r -p 'Nhấn Enter để đóng...'\n"
        "  exit 1\n"
        "fi\n"
        'if [ ! -x "$TEMPO_DIR/venv/bin/python" ]; then\n'
        '  python3 -m venv "$TEMPO_DIR/venv" || true\n'
        "fi\n"
        'PY_BIN="$TEMPO_DIR/venv/bin/python"\n'
        'if [ ! -x "$PY_BIN" ]; then PY_BIN="python3"; fi\n'
        f'curl -fsSL -H "ngrok-skip-browser-warning: 1" "{base_url}/tempo-local/client.py" -o "$TEMPO_DIR/tempo_local_client.py"\n'
        '"$PY_BIN" -c "import websockets" >/dev/null 2>&1 || "$PY_BIN" -m pip install --quiet websockets\n'
        f'exec "$PY_BIN" "$TEMPO_DIR/tempo_local_client.py" gui --server "{base_url}"{code_arg}\n'
    )
    fname = f"Ket-noi-Tempo-{safe_code}.command" if safe_code else "Ket-noi-Tempo.command"
    return PlainTextResponse(
        content=script,
        media_type="application/x-sh; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
