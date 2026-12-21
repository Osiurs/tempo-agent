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


from pathlib import Path

_COMPANION_SOURCE_PATH = Path(__file__).resolve().parent.parent / "tempo-local" / "tempo_local" / "companion.py"


def _load_companion_template() -> str:
    """Read the single-source-of-truth companion script from `tempo-local/tempo_local/companion.py`."""
    return _COMPANION_SOURCE_PATH.read_text(encoding="utf-8")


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


_NATIVE_BIN_CANDIDATES: dict[str, tuple[str, str]] = {
    "windows": ("TempoCompanion.exe", "application/vnd.microsoft.portable-executable"),
    "macos":   ("TempoCompanion.dmg", "application/x-apple-diskimage"),
    "linux":   ("TempoCompanion-linux", "application/octet-stream"),
}


def find_native_binary(platform_key: str) -> Path | None:
    """Locate a pre-built zero-Python System Tray executable if placed in `storage/bin/` or `tempo-local/dist/`."""
    spec = _NATIVE_BIN_CANDIDATES.get((platform_key or "").strip().lower())
    if not spec:
        return None
    fname, _ = spec
    from core.config import config
    storage_bin = Path(config.database_path).expanduser().resolve().parent / "bin" / fname
    dist_bin = Path(__file__).resolve().parent.parent / "tempo-local" / "dist" / fname
    for cand in (storage_bin, dist_bin):
        if cand.exists() and cand.is_file():
            return cand
    return None


def available_native_installers() -> dict[str, bool]:
    return {k: (find_native_binary(k) is not None) for k in _NATIVE_BIN_CANDIDATES}


@router.get("/tempo-local/native/{platform_key}")
def download_native_companion_binary(platform_key: str):
    """Serve pre-built standalone System Tray executable (.exe / .dmg / Linux binary) when built."""
    from fastapi.responses import FileResponse
    key = (platform_key or "").strip().lower()
    spec = _NATIVE_BIN_CANDIDATES.get(key)
    path = find_native_binary(key)
    if not spec or path is None:
        raise HTTPException(
            404,
            "Chưa có bản đóng gói sẵn cho hệ điều hành này trên máy chủ (hãy dùng bộ mở 1 chạm .bat / .command hoặc chạy tempo-local/build_companion.py).",
        )
    fname, media = spec
    return FileResponse(path=str(path), filename=fname, media_type=media)


@router.get("/tempo-local/client.py")
def download_standalone_local_client(request: Request, code: str = ""):
    """Serve the unified standalone companion client with the server URL (and optional pair code) pre-filled."""
    from fastapi.responses import PlainTextResponse
    base_url = _safe_public_http_base(request)
    safe_code = _sanitize_pair_code_param(code)
    rendered = (
        _load_companion_template()
        .replace("__TEMPO_DEFAULT_SERVER__", base_url)
        .replace("__TEMPO_DEFAULT_CODE__", safe_code or "__TEMPO_DEFAULT_CODE__")
    )
    fname = f"tempo_local_client_{safe_code}.py" if safe_code else "tempo_local_client.py"
    return PlainTextResponse(
        content=rendered,
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/tempo-local/install.bat")
def download_windows_one_click_launcher(request: Request, code: str = ""):
    """1-click double-clickable Windows `.bat` launcher for non-technical users."""
    from fastapi.responses import PlainTextResponse
    base_url = _safe_public_http_base(request)
    safe_code = _sanitize_pair_code_param(code)
    code_arg = f' --code "{safe_code}"' if safe_code else ""
    code_qs = f"?code={safe_code}" if safe_code else ""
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
        "    echo [!] May tinh chua cai Python. Dang thu tai phien ban TempoCompanion.exe doc lap...\r\n"
        f'    curl.exe -fsSL -H "ngrok-skip-browser-warning: 1" "{base_url}/tempo-local/native/windows" -o "%TEMPO_DIR%\\TempoCompanion.exe" >nul 2>nul\r\n'
        '    if exist "%TEMPO_DIR%\\TempoCompanion.exe" (\r\n'
        f'      start "" "%TEMPO_DIR%\\TempoCompanion.exe" gui --server "{base_url}"{code_arg}\r\n'
        "      exit /b 0\r\n"
        "    )\r\n"
        "    echo [!] Dang mo trang tai Python chinh thuc (nho tich Add Python to PATH)...\r\n"
        "    start https://www.python.org/downloads/\r\n"
        "    pause\r\n"
        "    exit /b 1\r\n"
        "  )\r\n"
        ")\r\n"
        f'curl.exe -fsSL -H "ngrok-skip-browser-warning: 1" "{base_url}/tempo-local/client.py{code_qs}" -o "%TEMPO_DIR%\\tempo_local_client.py"\r\n'
        '%PY_CMD% -c "import websockets" >nul 2>nul || %PY_CMD% -m pip install --quiet --user websockets\r\n'
        'where pythonw >nul 2>nul\r\n'
        'if %ERRORLEVEL% EQU 0 (\r\n'
        f'  start "" pythonw "%TEMPO_DIR%\\tempo_local_client.py" gui --server "{base_url}"{code_arg}\r\n'
        ') else (\r\n'
        f'  %PY_CMD% "%TEMPO_DIR%\\tempo_local_client.py" gui --server "{base_url}"{code_arg}\r\n'
        ')\r\n'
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
    code_qs = f"?code={safe_code}" if safe_code else ""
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
        f'curl -fsSL -H "ngrok-skip-browser-warning: 1" "{base_url}/tempo-local/client.py{code_qs}" -o "$TEMPO_DIR/tempo_local_client.py"\n'
        '"$PY_BIN" -c "import websockets" >/dev/null 2>&1 || "$PY_BIN" -m pip install --quiet websockets\n'
        f'exec "$PY_BIN" "$TEMPO_DIR/tempo_local_client.py" gui --server "{base_url}"{code_arg}\n'
    )
    fname = f"Ket-noi-Tempo-{safe_code}.command" if safe_code else "Ket-noi-Tempo.command"
    return PlainTextResponse(
        content=script,
        media_type="application/x-sh; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )

