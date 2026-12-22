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
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from agent import mcp_bridge
from core import db

log = logging.getLogger(__name__)
router = APIRouter()

PAIR_CODE_TTL_SECONDS = 15 * 60       # 15 minutes

# --- Brute-force guard for /ws/mcp pairing (6-digit code = 900k space) ---
# A failed code/token auth is throttled per client IP so an attacker cannot
# hammer the public WebSocket to guess a live pairing code within its 15-min
# window. Mirrors the in-memory sliding-window limiter used for /login.
_PAIR_FAIL_LIMIT = 10            # max failed auths per IP within the window
_PAIR_FAIL_WINDOW = 60.0        # seconds
_PAIR_FAIL_BACKOFF_S = 0.75     # deliberate delay added to each failed attempt
_MAX_TRACKED_PAIR_IPS = 1024
_pair_fail: dict[str, deque[float]] = {}
_pair_fail_lock = Lock()


def _ws_client_ip(ws: WebSocket) -> str:
    from api.auth import _is_trusted_proxy_peer
    peer = ws.client.host if ws.client else ""
    if _is_trusted_proxy_peer(peer):
        xff = (ws.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff[:64]
    return (peer or "unknown")[:64]


def _pair_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    with _pair_fail_lock:
        dq = _pair_fail.get(ip)
        if not dq:
            return False
        while dq and (now - dq[0]) > _PAIR_FAIL_WINDOW:
            dq.popleft()
        if not dq:
            _pair_fail.pop(ip, None)
            return False
        return len(dq) >= _PAIR_FAIL_LIMIT


def _record_pair_failure(ip: str) -> None:
    now = time.monotonic()
    with _pair_fail_lock:
        if len(_pair_fail) >= _MAX_TRACKED_PAIR_IPS or len(_pair_fail) % 64 == 0:
            for k in [k for k, dq in _pair_fail.items() if not dq or (now - dq[-1]) > _PAIR_FAIL_WINDOW]:
                _pair_fail.pop(k, None)
            while len(_pair_fail) >= _MAX_TRACKED_PAIR_IPS:
                _pair_fail.pop(next(iter(_pair_fail)), None)
        dq = _pair_fail.setdefault(ip, deque())
        while dq and (now - dq[0]) > _PAIR_FAIL_WINDOW:
            dq.popleft()
        dq.append(now)


def _reset_pair_failures(ip: str) -> None:
    with _pair_fail_lock:
        _pair_fail.pop(ip, None)


def reset_pair_failures_all() -> None:
    """Clear the per-IP pairing brute-force throttle. Used by tests to avoid
    cross-test state leaking (every TestClient shares one client IP)."""
    with _pair_fail_lock:
        _pair_fail.clear()


def normalize_pair_code(raw: str | None) -> str:
    """Normalize a 6-digit (or legacy alphanumeric) pair code by stripping spaces and hyphens."""
    import re
    return re.sub(r"[\s\-]+", "", (raw or "").strip().upper())


def format_pair_code_display(code: str | None) -> str:
    clean = normalize_pair_code(code)
    if len(clean) == 6:
        return f"{clean[:3]}-{clean[3:]}"
    return clean


def _new_pair_code() -> str:
    """Generate a TV/Zalo-style 6-digit numeric pairing code (e.g. '482915', displayed as '482-915')."""
    for _ in range(12):
        cand = f"{secrets.randbelow(900_000) + 100_000:06d}"
        if db.get_machine_by_pair_code(cand) is None:
            return cand
    return f"{secrets.randbelow(900_000) + 100_000:06d}"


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
    pair_code_display: str | None = None
    pair_expires_at: str | None = None
    queued_count: int = 0


class MachineUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None


def _to_public(row: dict) -> dict:
    online = mcp_bridge.get_session(row["id"]) is not None
    raw_code = row.get("pair_code")
    try:
        q_cnt = db.count_queued_machine_tasks(row["id"])
    except Exception:
        q_cnt = 0
    return {
        "id": row["id"],
        "name": row["name"],
        "platform": row.get("platform") or "",
        "hostname": row.get("hostname") or "",
        "enabled": bool(row.get("enabled")),
        "last_seen_at": row.get("last_seen_at"),
        "online": online,
        "tools": row.get("tools") or [],
        "pair_code": raw_code,
        "pair_code_display": format_pair_code_display(raw_code) if raw_code else None,
        "pair_expires_at": row.get("pair_expires_at"),
        "queued_count": q_cnt,
    }


@router.get("/api/machines")
def list_machines() -> list[dict]:
    return [_to_public(m) for m in db.list_machines()]


@router.post("/api/machines")
def create_machine_pairing(data: MachineCreate) -> dict:
    """Generate a one-time 6-digit pair code + long-lived token for a new machine."""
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
    public["token"] = token
    return public


@router.post("/api/machines/{machine_id}/refresh-code")
def refresh_machine_code(machine_id: int) -> dict:
    """Issue a fresh 15-minute 6-digit pairing code for an existing machine card."""
    if not db.get_machine(machine_id):
        raise HTTPException(404, "Không thấy máy")
    code = _new_pair_code()
    expires_at = _utc_iso(datetime.now(timezone.utc) + timedelta(seconds=PAIR_CODE_TTL_SECONDS))
    db.refresh_machine_pair_code(machine_id, pair_code=code, pair_expires_at=expires_at)
    row = db.get_machine(machine_id) or {}
    return _to_public(row)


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
        norm_code = normalize_pair_code(code)
        row = db.get_machine_by_pair_code(norm_code) if norm_code else None
        if row is None:
            return None, "mã ghép 6 số không hợp lệ"
        expires_at = row.get("pair_expires_at")
        if expires_at:
            try:
                exp = datetime.fromisoformat(expires_at)
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) > exp:
                    return None, "mã ghép đã hết hạn (15 phút) — hãy bấm Lấy mã 6 số mới trên trang web"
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

    client_ip = _ws_client_ip(ws)
    if _pair_rate_limited(client_ip):
        await _send(ws, {"jsonrpc": "2.0", "method": "auth/failed",
                         "params": {"reason": "quá nhiều lần thử mã ghép sai — vui lòng chờ 1 phút rồi thử lại"}})
        await ws.close(code=4429)
        return

    row, failure = _authenticate(code, token)
    if row is None:
        _record_pair_failure(client_ip)
        await asyncio.sleep(_PAIR_FAIL_BACKOFF_S)
        await _send(ws, {"jsonrpc": "2.0", "method": "auth/failed",
                         "params": {"reason": failure}})
        await ws.close(code=4401)
        return
    _reset_pair_failures(client_ip)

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
        await mcp_bridge.flush_offline_queue(session)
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
    norm = normalize_pair_code(code)
    m = re.match(r"^([A-Z0-9]{1,12})", norm)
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


# Default public GitHub repo whose Releases host the pre-built companion binaries.
# Overridable via env so forks/self-hosters can point elsewhere.
_DEFAULT_COMPANION_REPO = "Osiurs/tempo-agent"


def configured_installer_urls() -> dict[str, str]:
    """Return direct download URLs for pre-built `.exe` / `.dmg` / Linux installers.

    Resolution order (first hit wins per OS):
    1. Per-OS override env (`TEMPO_COMPANION_WINDOWS_URL`, ...).
    2. A custom release base dir env (`TEMPO_COMPANION_RELEASES_URL`).
    3. The GitHub Releases *latest* asset URL of the configured repo
       (`TEMPO_COMPANION_REPO`, default `Osiurs/tempo-agent`) — a stable
       `releases/latest/download/<asset>` link the browser downloads directly,
       so a non-technical user never has to browse GitHub by hand.

    Set `TEMPO_COMPANION_REPO=""` (empty) to disable the GitHub default entirely.
    """
    import os
    env_map = {
        "windows": (os.getenv("TEMPO_COMPANION_WINDOWS_URL") or "").strip(),
        "macos": (os.getenv("TEMPO_COMPANION_MACOS_URL") or "").strip(),
        "linux": (os.getenv("TEMPO_COMPANION_LINUX_URL") or "").strip(),
    }
    base_rel = (os.getenv("TEMPO_COMPANION_RELEASES_URL") or "").strip().rstrip("/")
    if "TEMPO_COMPANION_REPO" in os.environ:
        repo = os.environ["TEMPO_COMPANION_REPO"].strip().strip("/")
    else:
        repo = _DEFAULT_COMPANION_REPO
    gh_base = f"https://github.com/{repo}/releases/latest/download" if repo else ""
    for k, (fname, _) in _NATIVE_BIN_CANDIDATES.items():
        if env_map[k]:
            continue
        if base_rel:
            env_map[k] = f"{base_rel}/{fname}"
        elif gh_base:
            env_map[k] = f"{gh_base}/{fname}"
    return env_map


def available_native_installers() -> dict[str, bool]:
    ext_urls = configured_installer_urls()
    return {
        k: (find_native_binary(k) is not None or bool(ext_urls.get(k)))
        for k in _NATIVE_BIN_CANDIDATES
    }


def _proxy_remote_binary(url: str, fname: str, media: str):
    """Stream a remote installer back to the browser as a direct download, or
    return None when the upstream asset is missing/unreachable.

    The file is piped through this server (same origin) so the user's browser
    downloads it immediately without ever navigating to GitHub — and a missing
    asset becomes a friendly in-app message here instead of GitHub's 404 page.
    """
    import httpx
    from fastapi.responses import StreamingResponse
    try:
        client = httpx.Client(follow_redirects=True, timeout=httpx.Timeout(90.0, connect=15.0))
        resp = client.send(client.build_request("GET", url), stream=True)
    except httpx.HTTPError:
        try:
            client.close()
        except Exception:
            pass
        return None
    if resp.status_code != 200:
        resp.close()
        client.close()
        return None

    def _iter():
        try:
            for chunk in resp.iter_bytes(65536):
                yield chunk
        finally:
            resp.close()
            client.close()

    headers = {"Content-Disposition": f'attachment; filename="{fname}"'}
    clen = resp.headers.get("content-length")
    if clen:
        headers["Content-Length"] = clen
    return StreamingResponse(_iter(), media_type=media, headers=headers)


@router.get("/tempo-local/native/{platform_key}")
def download_native_companion_binary(platform_key: str):
    """Serve the standalone System Tray installer (.exe / .dmg / Linux binary).

    Priority: a binary placed on this server, else stream it straight from the
    configured GitHub Release through this server so the browser downloads
    immediately from Tempo's own domain — no GitHub page, no redirect.
    """
    from fastapi.responses import FileResponse
    key = (platform_key or "").strip().lower()
    spec = _NATIVE_BIN_CANDIDATES.get(key)
    path = find_native_binary(key)
    if spec and path is not None:
        fname, media = spec
        return FileResponse(path=str(path), filename=fname, media_type=media)
    ext_url = configured_installer_urls().get(key, "")
    if spec and ext_url.startswith(("https://", "http://")):
        fname, media = spec
        proxied = _proxy_remote_binary(ext_url, fname, media)
        if proxied is not None:
            return proxied
        # The server itself couldn't fetch the asset (e.g. the host has no
        # outbound access to GitHub). Hand the direct URL back so the user's own
        # browser downloads it — release assets carry attachment headers, so it
        # starts a download, not a page. The web UI uses `direct_url` for this.
        from fastapi.responses import JSONResponse
        return JSONResponse(
            {
                "detail": "Máy chủ chưa tải hộ được tệp — đang để trình duyệt tải trực tiếp từ kho phát hành.",
                "direct_url": ext_url,
            },
            status_code=502,
        )
    # No packaged binary and nothing configured to fetch. Guide the user to the
    # 1-click launcher instead of exposing GitHub Actions / pip internals.
    raise HTTPException(
        404,
        "Bộ cài cho hệ điều hành này đang được chuẩn bị (máy chủ chưa lấy được tệp). "
        "Trong lúc chờ, bạn hãy dùng nút “Tải trình kết nối 1 chạm” (tệp .bat cho Windows "
        "hoặc .command cho macOS/Linux) — chỉ cần tải về rồi bấm đúp để tự động kết nối, "
        "không cần gõ lệnh.",
    )


@router.get("/tempo-local/installer/{platform_key}")
def download_companion_installer(platform_key: str):
    """User-facing installer endpoint for `/machines` (.exe / .dmg / Linux binary)."""
    return download_native_companion_binary(platform_key)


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

