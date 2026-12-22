"""Comprehensive regression & security test suite for Tempo Agent v0.8.3.

Covers every item raised in the dual v0.8.2 independent reviews:
1. #3.3 WebSocket Machine Auth via Headers (`Authorization: Bearer`, `X-Tempo-Pair-Code`) &
   first JSON-RPC `client/auth` frame — zero `?token=` in `tempo-local` WebSocket URLs.
2. #3.4 Fernet Key Separation from `tempo.db` — stored in external `0600` `.fernet.key`
   (or `FERNET_KEY` env var / `REQUIRE_ENV_FERNET_KEY=true`), legacy DB migration & purge,
   and `tools/file_ops.py` sandbox protection against reading/writing/listing `.fernet.key` / `*.key`.
3. Public Tunnel / Domain Exposure Warning Banner when `APP_PASSWORD` is empty (`ngrok`, VPS),
   while remaining silent on `localhost` / RFC1918 LAN / authenticated instances.
4. N2 CSRF Legacy `Referer` fallback check & N5 Pydantic schema bounds on `/api/activities`
   (`max_retries` [0..10], `timeout_seconds` [10..3600], string lengths).
5. #1 Connector-specific Vietnamese error translation (empty Telegram/Notion/GitHub/Mail creds,
   HTTP 401/403/404 never misreporting LLM `"Model không tồn tại"`, SMTP/IMAP auth App Password hints).
6. #2 Windows `local_desktop_notify` (`_notify_windows`) via injection-proof env-passed PowerShell.
7. #3 1-Click Standalone Companion `/tempo-local/client.py` (valid Python syntax, header auth, `/machines` UI).
8. #4 Dry-run `output_html` sanitized Markdown rendering, #5/#6 One-Prompt mobile responsive layout &
   `"Phân tích lại"` label alignment, #7 mobile header flex-wrap, and #12 accented Vietnamese seed data.
"""
from __future__ import annotations

import asyncio
import imaplib
import json
import smtplib
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from agent import alerts, health, mcp_bridge, tools as tool_registry
from agent.llm import LLMResponse
from api import auth
from api.main import app
from core import connectors as conn_db, db
from core.config import config
from tools import everyday, file_ops
from tools.connectors import testing as conn_testing

# Add tempo-local package path so we can unit-test server._ws_url and notify._notify_windows directly
_TEMPO_LOCAL_ROOT = Path(__file__).resolve().parent.parent / "tempo-local"
if str(_TEMPO_LOCAL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEMPO_LOCAL_ROOT))

from tempo_local import server as tl_server  # noqa: E402
from tempo_local.tools import notify as tl_notify  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_state():
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()
    health.invalidate_llm_health()
    everyday.clear_everyday_caches()
    yield
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()
    health.invalidate_llm_health()
    everyday.clear_everyday_caches()


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "")
    monkeypatch.setattr(config, "fernet_key", "")
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.delenv("FERNET_KEY_FILE", raising=False)
    monkeypatch.delenv("REQUIRE_ENV_FERNET_KEY", raising=False)
    monkeypatch.setattr(config, "llm_api_key", "")
    monkeypatch.setattr(config, "failure_alert_channel", "off")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()
    tool_registry.load_builtin_tools()
    with TestClient(app) as c:
        yield c


# ==================== 1. WebSocket Header & Frame Auth (#3.3) ====================

def test_tempo_local_ws_url_never_exposes_token_on_query_string():
    url = tl_server._ws_url("https://demo.ngrok-free.app")
    assert url == "wss://demo.ngrok-free.app/ws/mcp"
    assert "?" not in url
    assert "token" not in url

    kw_tok = tl_server._ws_connect_kwargs(token="secret_tok_123")
    hdrs = kw_tok.get("additional_headers") or kw_tok.get("extra_headers")
    assert hdrs == {"Authorization": "Bearer secret_tok_123"}

    kw_code = tl_server._ws_connect_kwargs(code="ABCDEF")
    hdrs_code = kw_code.get("additional_headers") or kw_code.get("extra_headers")
    assert hdrs_code == {"X-Tempo-Pair-Code": "ABCDEF"}


def test_ws_mcp_authenticates_via_headers_and_client_auth_frame_without_query_params(client):
    create_res = client.post("/api/machines", json={"name": "PC Không Lộ Token"})
    assert create_res.status_code == 200
    info = create_res.json()
    code = info["pair_code"]
    mid = info["id"]

    try:
        # 1. Pair using X-Tempo-Pair-Code header (clean /ws/mcp URL!)
        with client.websocket_connect("/ws/mcp", headers={"X-Tempo-Pair-Code": code}) as ws:
            hello = json.loads(ws.receive_text())
            assert hello["method"] == "auth/ok"
            issued_token = hello["params"]["token"]
            ws.send_text(json.dumps({
                "jsonrpc": "2.0",
                "method": "client/hello",
                "params": {"platform": "win32", "hostname": "win11-pc"},
            }))
            req = json.loads(ws.receive_text())
            assert req["method"] == "tools/list"
            ws.send_text(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": []}}))

        # 2. Reconnect using Authorization: Bearer <token> header (clean /ws/mcp URL!)
        with client.websocket_connect("/ws/mcp", headers={"Authorization": f"Bearer {issued_token}"}) as ws2:
            ok = json.loads(ws2.receive_text())
            assert ok["method"] == "auth/ok"
            assert "token" not in ok["params"]

        # 3. Reconnect using first JSON-RPC frame client/auth (clean /ws/mcp URL, no custom headers!)
        with client.websocket_connect("/ws/mcp") as ws3:
            ws3.send_text(json.dumps({
                "jsonrpc": "2.0",
                "method": "client/auth",
                "params": {"token": issued_token},
            }))
            ok3 = json.loads(ws3.receive_text())
            assert ok3["method"] == "auth/ok"
    finally:
        mcp_bridge.unregister_session(mid)
        mcp_bridge.forget_machine(mid)


# ==================== 2. Fernet Key Separation & Sandbox (#3.4) ====================

def test_fernet_key_migrates_out_of_legacy_db_and_protects_keyfile_in_sandbox(tmp_path, monkeypatch):
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "fernet_key", "")
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.delenv("FERNET_KEY_FILE", raising=False)
    db.init_db()

    # Simulate a legacy v0.8.2 DB where FERNET_KEY was stored in the settings table
    legacy_key = Fernet.generate_key().decode("ascii")
    db.set_settings({"FERNET_KEY": legacy_key})
    legacy_cipher = Fernet(legacy_key.encode("ascii"))
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO connectors (type, name, credentials, enabled) VALUES (?, ?, ?, 1)",
            ("telegram", "Legacy Bot", legacy_cipher.encrypt(b'{"bot_token":"legacy-secret-999"}')),
        )
        cid = cur.lastrowid

    # Reset cipher cache so _get_cipher runs migration
    conn_db._cipher = None
    conn_db._cipher_scope = None

    # Reading credentials must seamlessly migrate key to .fernet.key (0600) AND delete from SQLite!
    creds = conn_db.get_credentials(cid)
    assert creds["bot_token"] == "legacy-secret-999"
    assert db.get_setting("FERNET_KEY") is None
    kf = db_path.parent / ".fernet.key"
    assert kf.exists()
    assert kf.read_text(encoding="ascii").strip() == legacy_key
    assert (kf.stat().st_mode & 0o777) == 0o600
    assert conn_db.fernet_key_source() == "keyfile"

    # File sandbox must strictly block reading, writing, deleting, or listing .fernet.key / *.key
    assert "error" in file_ops.read_file(".fernet.key")
    assert "error" in file_ops.read_file(str(kf))
    assert "error" in file_ops.write_file(".fernet.key", "hacked")
    assert "error" in file_ops.write_file("other.key", "hacked")
    assert file_ops.delete_storage_file(".fernet.key")["ok"] is False
    listed = [f["name"] for f in file_ops.list_storage_files()]
    assert ".fernet.key" not in listed

    # REQUIRE_ENV_FERNET_KEY=true enforces env-only key in strict production setups
    monkeypatch.setenv("REQUIRE_ENV_FERNET_KEY", "true")
    conn_db._cipher = None
    conn_db._cipher_scope = None
    with pytest.raises(RuntimeError):
        conn_db.fernet_key_source()

    env_k = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("FERNET_KEY", env_k)
    conn_db._cipher = None
    conn_db._cipher_scope = None
    assert conn_db.fernet_key_source() == "env"


# ==================== 3. Public Tunnel Warning, CSRF Referer & Schema Bounds ====================

def test_public_unprotected_banner_alerts_on_ngrok_host_until_password_set(client, monkeypatch):
    # Localhost / LAN / testserver -> no public exposure alarm
    assert "Cảnh báo bảo mật: Tempo đang mở qua tên miền công khai" not in client.get("/").text
    assert "Cảnh báo bảo mật: Tempo đang mở qua tên miền công khai" not in client.get(
        "/", headers={"Host": "192.168.1.25:8000"}
    ).text

    # Public ngrok / domain without APP_PASSWORD -> shows clear warning banner + /setup#security link
    r_pub = client.get("/", headers={"Host": "my-tempo.ngrok-free.app"})
    assert r_pub.status_code == 200
    assert "Cảnh báo bảo mật: Tempo đang mở qua tên miền công khai" in r_pub.text
    assert "/setup#security" in r_pub.text


def test_csrf_referer_fallback_and_activity_schema_clamping(client):
    # N2: Legacy browser sending foreign Referer (without Origin or Sec-Fetch-Site) -> 403
    r_bad_ref = client.post(
        "/api/profiles",
        json={"name": "From Evil Referer"},
        headers={"Referer": "https://attacker.example/exploit.html"},
    )
    assert r_bad_ref.status_code == 403

    # Same-origin Referer -> allowed
    r_good_ref = client.post(
        "/api/profiles",
        json={"name": "From Local UI"},
        headers={"Referer": "http://testserver/profiles"},
    )
    assert r_good_ref.status_code in (200, 201)
    pid = r_good_ref.json()["id"]

    # N5: ActivityCreate / ActivityUpdate enforce max_retries [0..10] and timeout_seconds [10..3600]
    assert client.post("/api/activities", json={
        "profile_id": pid, "name": "Bad Retries", "prompt": "hi", "max_retries": 99999,
    }).status_code == 422
    assert client.post("/api/activities", json={
        "profile_id": pid, "name": "Bad Timeout Low", "prompt": "hi", "timeout_seconds": 1,
    }).status_code == 422
    assert client.post("/api/activities", json={
        "profile_id": pid, "name": "Bad Timeout High", "prompt": "hi", "timeout_seconds": 99999,
    }).status_code == 422

    r_ok = client.post("/api/activities", json={
        "profile_id": pid, "name": "Valid Bounds", "prompt": "hi", "max_retries": 5, "timeout_seconds": 120,
    })
    assert r_ok.status_code in (200, 201)
    aid = r_ok.json()["id"]
    assert client.patch(f"/api/activities/{aid}", json={"max_retries": 50}).status_code == 422


def _force_client_ip(asgi_app, ip: str = "14.161.22.33", port: int = 54321):
    """Version-agnostic shim injecting ``scope['client']`` so the test can simulate
    uvicorn's ProxyHeadersMiddleware having rewritten the peer IP to a public address,
    without relying on Starlette TestClient's ``client=`` kwarg (only added in Starlette 0.41+).
    Lifespan and other scopes pass through untouched."""
    async def _app(scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = dict(scope)
            scope["client"] = (ip, port)
        await asgi_app(scope, receive, send)
    return _app


def test_ngrok_and_reverse_proxy_login_and_api_mutations_succeed_while_csrf_blocked(tmp_path, monkeypatch):
    """Regression for ngrok / Colab / reverse-proxy deployments where uvicorn's
    ProxyHeadersMiddleware already unwrapped request.client.host to the visitor's public IP,
    OR where `ngrok http 8000 --host-header=rewrite` rewrote Host: localhost:8000."""
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "colab-pass-123")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()

    # Simulate uvicorn ProxyHeadersMiddleware having already rewritten client IP to a public IP!
    with TestClient(_force_client_ip(app)) as c:
        # Case A: ngrok default (Host rewritten to localhost:8000, X-Forwarded-Host has ngrok domain or :443)
        r_login_a = c.post(
            "/login",
            content="password=colab-pass-123&next=/",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Host": "localhost:8000",
                "X-Forwarded-Host": "9a0f-34-136-227-244.ngrok-free.app:443",
                "X-Forwarded-Proto": "https",
                "Origin": "https://9a0f-34-136-227-244.ngrok-free.app",
                "Sec-Fetch-Site": "same-origin",
            },
            follow_redirects=False,
        )
        assert r_login_a.status_code == 303, r_login_a.text

        # Case B: `ngrok http 8000 --host-header=rewrite` (Host: localhost:8000, NO X-Forwarded-Host!)
        c.cookies.set(auth.COOKIE_NAME, auth.make_session_token("colab-pass-123"))
        r_api_b = c.post(
            "/api/profiles",
            json={"name": "Ngrok Rewrite Profile"},
            headers={
                "Host": "localhost:8000",
                "X-Forwarded-Proto": "https",
                "Origin": "https://9a0f-34-136-227-244.ngrok-free.app",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert r_api_b.status_code in (200, 201), r_api_b.text

        # Case C: Actual cross-site CSRF attack against the exact same ngrok instance -> STILL 403!
        r_evil_browser = c.post(
            "/api/profiles",
            json={"name": "Pwned Ngrok"},
            headers={
                "Host": "localhost:8000",
                "X-Forwarded-Host": "9a0f-34-136-227-244.ngrok-free.app",
                "X-Forwarded-Proto": "https",
                "Origin": "https://evil-attacker.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert r_evil_browser.status_code == 403

        # Case A2: Real Chromium <form method="post" action="/login"> under Referrer-Policy: no-referrer
        # sends `Origin: null` + `Sec-Fetch-Site: same-origin`!
        r_login_chromium = c.post(
            "/login",
            content="password=colab-pass-123&next=/",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Host": "localhost:8000",
                "X-Forwarded-Host": "936d-34-136-227-244.ngrok-free.app",
                "X-Forwarded-Proto": "https",
                "Origin": "null",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "navigate",
            },
            follow_redirects=False,
        )
        assert r_login_chromium.status_code == 303, r_login_chromium.text

        # Sandboxed cross-site iframe sends `Origin: null` + `Sec-Fetch-Site: cross-site` -> MUST be 403!
        r_sandbox_iframe = c.post(
            "/login",
            content="password=colab-pass-123&next=/",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "null",
                "Sec-Fetch-Site": "cross-site",
            },
            follow_redirects=False,
        )
        assert r_sandbox_iframe.status_code == 403

        r_evil_no_sfs = c.post(
            "/api/profiles",
            json={"name": "Pwned Legacy"},
            headers={
                "Host": "localhost:8000",
                "X-Forwarded-Host": "9a0f-34-136-227-244.ngrok-free.app",
                "Origin": "https://evil-attacker.example",
            },
        )
        assert r_evil_no_sfs.status_code == 403


# ==================== 4. Connector Error Translation (#1) ====================

def test_connector_test_errors_never_leak_llm_model_messages(client, monkeypatch):
    # 1. Empty Telegram token caught upfront without hitting network or saying "Model không tồn tại"
    r_empty_tg = client.post("/api/connectors/test", json={"type": "telegram", "credentials": {"bot_token": ""}})
    assert r_empty_tg.status_code == 200
    d_tg = r_empty_tg.json()
    assert d_tg["ok"] is False
    assert "bot token" in d_tg["error"].lower()
    assert "model không tồn tại" not in d_tg["error"].lower()

    # 2. Empty Notion, GitHub, IMAP, SMTP credentials caught upfront with clear guidance
    for ctype, creds in [
        ("notion", {"integration_token": ""}),
        ("github", {"personal_access_token": ""}),
        ("imap", {"host": "8.8.8.8", "username": "", "password": ""}),
        ("smtp", {"host": "8.8.8.8", "username": "u@gmail.com", "password": ""}),
    ]:
        res = conn_testing.test(ctype, creds)
        assert res["ok"] is False
        assert "model" not in res["error"].lower()

    # 3. HTTP 404 from Telegram/Notion/GitHub/Discord/Slack translates to service-specific message
    for ctype in ("telegram", "notion", "github", "discord_webhook", "slack_webhook"):
        norm = conn_testing._normalize_failure({"ok": False, "status": 404, "error": "Not Found"}, ctype=ctype)
        assert "model không tồn tại" not in norm["error"].lower()
        assert "dịch vụ ai" not in norm["error"].lower()

    # 4. SMTPAuthenticationError & IMAP4 auth error give 16-char App Password instructions
    smtp_err = conn_testing.translate_connector_exception(
        smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted"), ctype="smtp"
    )
    assert "app password" in smtp_err["error"].lower()
    imap_err = conn_testing.translate_connector_exception(
        imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials"), ctype="imap"
    )
    assert "app password" in imap_err["error"].lower()


# ==================== 5. Windows Desktop Notify & Standalone Companion (#2, #3) ====================

def test_windows_desktop_notify_passes_payload_via_env_without_shell_interpolation(monkeypatch):
    captured = {}

    class _FakeProc:
        async def wait(self):
            return 0

    async def fake_exec(*cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env") or {}
        return _FakeProc()

    monkeypatch.setattr("tempo_local.tools.notify.shutil.which", lambda name: "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe")
    monkeypatch.setattr("tempo_local.tools.notify.asyncio.create_subprocess_exec", fake_exec)

    dangerous_title = "Nhắc họp $(Start-Process calc.exe) \"'`;"
    dangerous_body = "Uống nước </text></toast><script>alert(1)</script>"
    ok = asyncio.run(tl_notify._notify_windows(dangerous_title, dangerous_body))
    assert ok is True
    # Confirm user strings are passed ONLY in env vars, NEVER interpolated into PowerShell args!
    cmd_joined = " ".join(captured["cmd"])
    assert "calc.exe" not in cmd_joined
    assert "Nhắc họp" not in cmd_joined
    assert captured["env"]["TEMPO_NOTIFY_TITLE"] == dangerous_title
    assert captured["env"]["TEMPO_NOTIFY_BODY"] == dangerous_body


def test_standalone_local_client_download_and_machines_ui(client):
    # /tempo-local/client.py compiles cleanly as valid Python and uses Authorization Bearer header
    dl = client.get("/tempo-local/client.py")
    assert dl.status_code == 200
    src = dl.text
    compile(src, "tempo_local_client.py", "exec")
    assert 'Authorization' in src and 'Bearer ' in src
    assert "?token=" not in src

    # /machines page displays 1-click standalone installer download and no longer tells end-users `pip install -e tempo-local/`
    mp = client.get("/machines")
    assert mp.status_code == 200
    assert "/tempo-local/installer/" in mp.text
    assert "pip install -e tempo-local/" not in mp.text


# ==================== 6. Dry-Run Markdown, Mobile UI & Accented Seed (#4-#7, #12) ====================

def test_dry_run_returns_sanitized_markdown_html_and_ui_fixes(client, monkeypatch):
    async def fake_chat(messages, tools=None, system=None, max_retries=None):
        return LLMResponse(
            content="**Bản tin sáng**\n- Mục 1: `An toàn`\n<script>alert(1)</script>",
            tool_calls=[],
            stop_reason="end_turn",
            input_tokens=20,
            output_tokens=22,
        )

    fake_llm = AsyncMock()
    fake_llm.chat = fake_chat
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)
    r = client.post("/api/activities/dry-run", json={"prompt": "Điểm tin sáng", "tools": []})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "<strong>Bản tin sáng</strong>" in body["output_html"]
    assert "<code" in body["output_html"]
    assert "<script" not in body["output_html"].lower()

    # Dashboard One-Prompt bar has responsive sm:pr-36, dynamic Phân tích lại label, and output_html binding
    dash_html = client.get("/").text
    assert "sm:pr-36" in dash_html
    assert 'class="w-full px-4 py-3 pr-32' not in dash_html
    assert "proposal ? 'Phân tích lại' : 'Tạo giúp tôi'" in dash_html
    assert 'x-html="previewResult.output_html"' in dash_html


def test_seed_demo_uses_accented_vietnamese_and_registered_tools(client):
    from scripts import seed_demo

    seed_demo.main()
    profiles = db.list_profiles()
    activities = db.list_activities()
    assert len(profiles) >= 3
    assert len(activities) >= 4

    all_text = " ".join(
        [p["description"] for p in profiles]
        + [a["name"] + " " + a["description"] + " " + a["prompt"] for a in activities]
    )
    assert "Goi 1 endpoint" not in all_text
    assert "Cac hoat dong" not in all_text
    assert "Các hoạt động" in all_text

    # Every tool referenced by seed_demo MUST be registered out-of-the-box even when 0 PCs are paired (R3)
    registered = set(tool_registry._registry.keys())
    eye_break = [a for a in activities if "thư giãn mắt" in a["name"]]
    assert len(eye_break) == 1
    assert "desktop_notify" in eye_break[0]["tools"]
    for a in activities:
        for t in a["tools"]:
            assert t in registered, f"Seeded activity {a['name']!r} uses unregistered tool {t!r}"


# ==================== 7. v0.8.6 Schema Contract, Standalone File Sandbox & UI Polish ====================

def test_v086_connector_schema_contract_and_notion_github_live_key_flow(client, monkeypatch):
    """R1 prevention:
    1) Static AST audit ensures every literal `creds.get("...")` / `creds["..."]` across
       `tools/connectors/` matches a declared `ConnectorField.name` in `tools.connectors.base.TYPES`.
    2) Schema-driven empty + populated credential payloads prove Notion (`integration_token`) and
       GitHub (`personal_access_token`) pass upfront checks and reach the HTTP endpoint via `/api/connectors/test`.
    """
    import ast
    from tools.connectors import base as conn_base

    declared_fields: set[str] = {
        f.name for ct in conn_base.all_types() for f in ct.fields
    }
    repo_root = Path(__file__).resolve().parent.parent
    scan_files = (
        sorted((repo_root / "tools" / "connectors").glob("*.py"))
        + sorted((repo_root / "agent").glob("*.py"))
        + sorted((repo_root / "api").glob("*.py"))
    )
    for py_file in scan_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            # Match creds.get("key")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "creds"
                and node.func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                key = node.args[0].value
                assert key in declared_fields, (
                    f"{py_file.name}:{node.lineno} reads creds.get({key!r}) which is NOT in ConnectorField schema {sorted(declared_fields)}"
                )
            # Match creds["key"]
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id == "creds"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                key = node.slice.value
                assert key in declared_fields, (
                    f"{py_file.name}:{node.lineno} reads creds[{key!r}] which is NOT in ConnectorField schema {sorted(declared_fields)}"
                )

    # Schema-driven empty check for ALL registered connector types
    for ct in conn_base.all_types():
        empty_payload = {f.name: "" for f in ct.fields}
        if "host" in empty_payload:
            empty_payload["host"] = "8.8.8.8"
        res_empty = client.post("/api/connectors/test", json={"type": ct.type, "credentials": empty_payload})
        assert res_empty.status_code == 200
        assert res_empty.json()["ok"] is False

    # Schema-driven populated check for Notion (`integration_token`) & GitHub (`personal_access_token`)
    notion_field_names = [f.name for f in conn_base.get_type("notion").fields if f.required]
    github_field_names = [f.name for f in conn_base.get_type("github").fields if f.required]
    assert notion_field_names == ["integration_token"]
    assert github_field_names == ["personal_access_token"]

    calls: list[tuple[str, dict]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    def fake_httpx_get_ok(url, headers=None, timeout=None, **kwargs):
        calls.append((url, dict(headers or {})))
        if "notion.com" in url:
            return _FakeResp(200, {"name": "Tempo Workspace Bot"})
        if "github.com" in url:
            return _FakeResp(200, {"login": "osiurs-bot"})
        return _FakeResp(200, {})

    monkeypatch.setattr("tools.connectors.notion.httpx.get", fake_httpx_get_ok)
    monkeypatch.setattr("tools.connectors.github.httpx.get", fake_httpx_get_ok)

    r_notion_ok = client.post(
        "/api/connectors/test",
        json={"type": "notion", "credentials": {notion_field_names[0]: "ntn_test_dummy_12345"}},
    )
    assert r_notion_ok.status_code == 200
    assert r_notion_ok.json()["ok"] is True
    assert "Tempo Workspace Bot" in r_notion_ok.json()["info"]
    assert any("notion.com/v1/users/me" in u and h.get("Authorization") == "Bearer ntn_test_dummy_12345" for u, h in calls)

    r_github_ok = client.post(
        "/api/connectors/test",
        json={"type": "github", "credentials": {github_field_names[0]: "ghp_test_dummy_12345"}},
    )
    assert r_github_ok.status_code == 200
    assert r_github_ok.json()["ok"] is True
    assert "@osiurs-bot" in r_github_ok.json()["info"]
    assert any("api.github.com/user" in u and h.get("Authorization") == "Bearer ghp_test_dummy_12345" for u, h in calls)

    # Also verify HTTP 401 with populated dummy tokens returns an invalid-token message, NOT "Vui lòng dán..."
    def fake_httpx_get_401(url, headers=None, timeout=None, **kwargs):
        return _FakeResp(401, {"message": "Unauthorized"})

    monkeypatch.setattr("tools.connectors.notion.httpx.get", fake_httpx_get_401)
    monkeypatch.setattr("tools.connectors.github.httpx.get", fake_httpx_get_401)

    for ctype, field_key, dummy_tok in [
        ("notion", "integration_token", "ntn_test_dummy_12345"),
        ("github", "personal_access_token", "ghp_test_dummy_12345"),
    ]:
        r_401 = client.post("/api/connectors/test", json={"type": ctype, "credentials": {field_key: dummy_tok}})
        d_401 = r_401.json()
        assert d_401["ok"] is False
        assert "vui lòng dán" not in d_401["error"].lower()
        assert "model không tồn tại" not in d_401["error"].lower()


def test_v086_standalone_client_exposes_sandboxed_file_tools(client, tmp_path):
    """R2: `/tempo-local/client.py` registers `desktop_notify`, `read_file`, `write_file`, `list_dir`
    and strictly confines file operations to `roots` while blocking `.env*` and `*.key`."""
    src = client.get("/tempo-local/client.py").text
    ns: dict = {"__name__": "tempo_local_client_test"}
    exec(compile(src, "tempo_local_client.py", "exec"), ns)

    tool_names = {t["name"] for t in ns["TOOLS_SPEC"]}
    assert {"desktop_notify", "read_file", "write_file", "list_dir"}.issubset(tool_names)
    assert "shell_run" not in tool_names

    sandbox_root = (tmp_path / "TempoAllowed").resolve()
    sandbox_root.mkdir(parents=True, exist_ok=True)
    roots = [sandbox_root]

    w = ns["_write_file"]({"path": "bao-cao/sang.md", "content": "# Điểm tin\nXin chào Tempo"}, roots)
    assert w["ok"] is True and w["bytes"] > 0
    r = ns["_read_file"]({"path": "bao-cao/sang.md"}, roots)
    assert r["ok"] is True and "Xin chào Tempo" in r["content"]

    # Secret files inside sandbox must still be hidden from list_dir and blocked on read/write
    (sandbox_root / "bao-cao" / ".env").write_text("SECRET=1", encoding="utf-8")
    (sandbox_root / "bao-cao" / "fernet.key").write_text("KEY=1", encoding="utf-8")
    ls = ns["_list_dir"]({"path": "bao-cao"}, roots)
    assert ls["ok"] is True
    listed_names = {item["name"] for item in ls["entries"]}
    assert "sang.md" in listed_names
    assert ".env" not in listed_names and "fernet.key" not in listed_names

    # Traversal and sensitive secret files must return ok=False
    for bad_path in ("../outside.txt", "/etc/passwd", ".env", "bao-cao/.env", "bao-cao/fernet.key"):
        r_bad = ns["_read_file"]({"path": bad_path}, roots)
        assert r_bad["ok"] is False
        w_bad = ns["_write_file"]({"path": bad_path, "content": "nope", "overwrite": True}, roots)
        assert w_bad["ok"] is False


def test_v086_ui_polish_escape_modals_setup_numbering_and_vietnamese_labels(client):
    """Covers UI items #6, #9, #10, #11, #12 from the v0.8.5 re-test report."""
    # #6 & #11 on Dashboard `/`
    dash = client.get("/").text
    assert 'rows="3"' in dash
    assert "whitespace-nowrap shrink-0" in dash

    # #9 Uninterrupted 1..7 numbering on `/setup` (section 3 searchable combobox stays visible in both preset & customActive modes)
    setup_html = client.get("/setup").text
    for step_no in ("1. ", "2. ", "3. ", "4. ", "5. ", "6. ", "7. "):
        assert step_no in setup_html

    # #10 `@keydown.escape.window` on every modal in `/connectors` (3 modals) and `/machines` (2 modals)
    conn_html = client.get("/connectors").text
    assert conn_html.count("@keydown.escape.window") >= 3
    assert "if (quickEmailOpen) quickEmailOpen = false" in conn_html
    assert "if (formOpen) formOpen = false" in conn_html

    mach_html = client.get("/machines").text
    assert mach_html.count("@keydown.escape.window") >= 2
    assert "if (addOpen) addOpen = false" in mach_html
    assert "if (toolsOpen) toolsOpen = false" in mach_html

    # #12 `/profiles` card and form modal use pure Vietnamese, zero mixed English labels
    db.create_profile(name="Nhóm kiểm thử v086", description="Mô tả tiếng Việt")
    prof_html = client.get("/profiles").text
    assert "Xem công việc" in prof_html
    assert "Tạo nhóm công việc mới" in prof_html
    assert "Xem activities" not in prof_html
    assert "Toggle profile" not in prof_html
    assert "EDITING PROFILE" not in prof_html
    assert "Enable ngay sau khi tạo" not in prof_html


