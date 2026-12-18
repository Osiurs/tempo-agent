"""End-to-end FastAPI REST, Web UI, PWA, Optional Auth, and WebSocket MCP tests."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agent import mcp_bridge
from api.main import app
from core import db
from core.config import config


@pytest.fixture(autouse=True)
def _reset_login_rate_limit():
    """Ensure login rate-limit state does not leak between tests."""
    from api import auth
    auth._login_attempts.clear()
    yield
    auth._login_attempts.clear()


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "")
    monkeypatch.setattr(config, "fernet_key", "")
    monkeypatch.setattr(config, "llm_api_key", "")
    db.init_db()
    with TestClient(app) as c:
        yield c


def test_security_headers_present_on_every_response(client):
    """Baseline security headers must be set on every response (not just one path)."""
    required = {
        "x-frame-options": "DENY",
        "x-content-type-options": "nosniff",
        "referrer-policy": "no-referrer",
        "permissions-policy": "camera=(), microphone=(), geolocation=()",
    }
    for path in ("/", "/activities", "/api/healthz", "/manifest.json"):
        r = client.get(path)
        for header, expected in required.items():
            assert r.headers.get(header) == expected, f"{path} missing {header}"
        assert "content-security-policy" in r.headers
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_csp_connect_src_restricted_to_self_only(client):
    """connect-src must not allow arbitrary ws:/wss: hosts — MCP uses same-origin /ws/mcp."""
    csp = client.get("/").headers.get("content-security-policy", "")
    assert "connect-src 'self'" in csp
    assert "connect-src 'self' ws" not in csp  # no dangling ws:/wss: hosts


def test_csp_script_src_allows_alpine_eval_and_inline():
    """Alpine.js standard build needs 'unsafe-eval' + 'unsafe-inline' to run.
    Regression for v0.2.1/v0.2.2 bug where CSP broke every button/modal/tab."""
    from fastapi.testclient import TestClient
    from api.main import app
    with TestClient(app) as c:
        csp = c.get("/api/healthz").headers["content-security-policy"]
    assert "'unsafe-eval'" in csp, "Alpine x-data/@click/x-show fails without unsafe-eval"
    assert "'unsafe-inline'" in csp, "Inline @click/x-show attributes fail without unsafe-inline"


def test_login_rate_limit_locks_after_repeated_wrong_passwords(tmp_path, monkeypatch):
    from api import auth
    from api.main import app
    from core.config import config

    # Fresh in-memory state so previous tests don't bleed in
    auth._login_attempts.clear()
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "right-answer")
    monkeypatch.setattr(config, "fernet_key", "")
    db.init_db()

    with TestClient(app) as c:
        # 5 failed attempts should each return 401
        for _ in range(5):
            r = c.post("/login",
                       content="password=wrong&next=/",
                       headers={"Content-Type": "application/x-www-form-urlencoded"},
                       follow_redirects=False)
            assert r.status_code == 401

        # 6th attempt — even with CORRECT password — must be blocked by rate limiter
        r6 = c.post("/login",
                    content="password=right-answer&next=/",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    follow_redirects=False)
        assert r6.status_code == 429
        assert "Retry-After" in r6.headers
        assert "Quá nhiều lần thử sai" in r6.text


def test_login_rate_limit_resets_after_successful_login(tmp_path, monkeypatch):
    from api import auth
    from api.main import app
    from core.config import config

    auth._login_attempts.clear()
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "right-answer")
    monkeypatch.setattr(config, "fernet_key", "")
    db.init_db()

    with TestClient(app) as c:
        # 3 failures
        for _ in range(3):
            c.post("/login", content="password=wrong",
                   headers={"Content-Type": "application/x-www-form-urlencoded"},
                   follow_redirects=False)

        # Success resets the counter
        ok = c.post("/login", content="password=right-answer",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    follow_redirects=False)
        assert ok.status_code == 303

        # Now 5 more fresh failures should all be 401 (not blocked)
        anon = TestClient(app)
        for _ in range(5):
            r = anon.post("/login", content="password=wrong",
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          follow_redirects=False)
            assert r.status_code == 401


def test_hsts_only_on_https_requests(client):
    # Plain HTTP (TestClient default) → no HSTS
    r = client.get("/api/healthz")
    assert "strict-transport-security" not in r.headers

    # Simulated behind an HTTPS reverse proxy (ngrok / Caddy / nginx)
    r2 = client.get("/api/healthz", headers={"X-Forwarded-Proto": "https"})
    assert "strict-transport-security" in r2.headers
    assert "max-age=15552000" in r2.headers["strict-transport-security"]


def test_all_web_pages_and_pwa_endpoints_render_200(client):
    paths = [
        "/",
        "/activities",
        "/profiles",
        "/templates",
        "/connectors",
        "/machines",
        "/executions",
        "/setup",
        "/api/healthz",
        "/manifest.json",
        "/sw.js",
    ]
    for path in paths:
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"
    sw = client.get("/sw.js")
    assert sw.headers.get("service-worker-allowed") == "/"


def test_activity_detail_live_partial_renders_stats_and_executions(client):
    """GET /activities/{id}/live must return the stats + 20-run partial for HTMX polling."""
    pid = db.create_profile("Work")
    aid = db.create_activity(profile_id=pid, name="Say hi", prompt="Hello", tools=[])
    db.create_execution(aid)  # one running execution
    r = client.get(f"/activities/{aid}/live")
    assert r.status_code == 200
    body = r.text
    assert 'id="activity-live"' in body
    assert "20 lần chạy gần nhất" in body
    assert "exec-running" in body, "must mark partial so poller keeps firing while a run is in flight"


def test_activity_success_pct_excludes_running_executions(client):
    """A single in-flight run must NOT make the success rate 0% — count only finished runs."""
    pid = db.create_profile("Work")
    aid = db.create_activity(profile_id=pid, name="Say hi", prompt="Hello", tools=[])
    db.create_execution(aid)  # running, no finish
    r = client.get(f"/activities/{aid}")
    assert r.status_code == 200
    # Should show '—' (no finished runs yet), not '0,0%'
    assert "0,0" not in r.text or "chưa tính" in r.text
    # And must mark the partial as 'exec-running' so poller stays active
    assert "exec-running" in r.text


def test_api_health_llm_endpoint_responds(client):
    """/api/health/llm must respond with ok/error shape even when no key is configured."""
    r = client.get("/api/health/llm")
    assert r.status_code == 200
    body = r.json()
    assert "ok" in body
    assert body["ok"] is False  # test fixture clears llm_api_key
    assert body.get("error"), "must return a reason when not ok"


def test_output_markdown_filter_renders_bold_without_breaking_html_escape():
    """output_md must render **bold** + *italic* + `code` but still escape raw HTML."""
    from api.web import _output_md
    out = str(_output_md("**Xin chào** *bạn* với `code` và <script>evil</script>"))
    assert "<strong>Xin chào</strong>" in out
    assert "<em>bạn</em>" in out
    assert "<code" in out
    # Raw HTML must be escaped, never passed through
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_setup_page_exposes_custom_endpoint_preset(client):
    """Users can pick a 'Custom endpoint (OpenAI-compatible)' preset on /setup
    so they do not have to open the Advanced accordion to type an API base URL."""
    r = client.get("/setup")
    assert r.status_code == 200
    body = r.text
    assert "Custom endpoint (OpenAI-compatible)" in body, \
        "Setup page must expose a 'Custom endpoint' chip in step 1"
    assert "customActive" in body, \
        "Alpine state 'customActive' must be wired so the inline URL input shows up"
    assert "OpenAI Chat Completions" in body, \
        "Hint must tell users the endpoint has to follow OpenAI Chat Completions API"


def test_action_history_tools_render_on_dashboard_detail_and_executions(client):
    """Regression for Bug B1: action_history (not action_logs) must render on all 3 pages."""
    pid = db.create_profile("Work")
    aid = db.create_activity(profile_id=pid, name="Check Web", prompt="Gọi web", tools=["http_get"])
    eid = db.create_execution(aid)
    db.log_action(eid, "http_get", {"url": "https://example.com"}, {"ok": True}, 123)
    db.finish_execution(eid, "success", output="Xong", tokens_used=42)

    for url in ("/", f"/activities/{aid}", "/executions"):
        html = client.get(url).text
        assert "http_get" in html, f"Expected tool name 'http_get' on {url}"


def test_dashboard_error_card_shows_clean_vietnamese_not_truncated_json(client):
    """Regression for Bug C1: multi-line JSON error must not break into raw '{\"user\":' text."""
    pid = db.create_profile("Work")
    aid = db.create_activity(profile_id=pid, name="Broken Key Task", prompt="Chạy thử")
    eid = db.create_execution(aid)
    stored_err = json.dumps(
        {
            "user": "API key không hợp lệ hoặc đã hết hạn — kiểm tra lại trong Cài đặt.",
            "raw": "HTTP 401 from https://api.openai.com/v1/chat/completions\n" + ("x" * 300),
            "status": 401,
        },
        ensure_ascii=False,
    )
    db.finish_execution(eid, "failed", error=stored_err)

    html = client.get("/").text
    assert "API key không hợp lệ hoặc đã hết hạn" in html
    assert '{"user":' not in html


def test_dashboard_overnight_profile_window_has_no_negative_css_width(client):
    """Regression for Bug C4: 22:00-06:00 window must split cleanly without negative width."""
    pid = db.create_profile(
        "Night Shift",
        time_window={"start": "22:00", "end": "06:00", "days": [1, 2, 3, 4, 5, 6, 7]},
    )
    db.create_activity(
        profile_id=pid,
        name="Night Backup",
        prompt="Backup",
        trigger_type="schedule",
        trigger_config={"type": "cron", "minute": "0", "hour": "23", "day_of_week": "*"},
    )
    html = client.get("/").text
    assert "width: -" not in html


def test_activities_page_auto_creates_default_profile_when_empty(client):
    """Regression for A1: loading /activities with 0 profiles must auto-create 'Mặc định'
    so the form dropdown is never empty for non-tech users."""
    assert db.list_profiles() == []
    r = client.get("/activities")
    assert r.status_code == 200
    profiles = db.list_profiles()
    assert len(profiles) == 1
    assert profiles[0]["name"] == "Mặc định"
    assert profiles[0]["enabled"] is True


def test_create_activity_without_profile_id_falls_back_to_default(client):
    """Regression for A1: POST /api/activities with no profile_id must not 404 —
    it should pick existing or auto-create 'Mặc định'."""
    r = client.post("/api/activities", json={
        "name": "Test tự động",
        "prompt": "Ghi log hello",
        "tools": ["log_message"],
    })
    assert r.status_code == 200
    created = r.json()
    assert created["profile_id"] is not None
    assert db.get_profile(created["profile_id"]) is not None


def test_one_click_template_auto_creates_default_profile_when_empty(client):
    assert db.list_profiles() == []
    r = client.post("/api/activities/from-template", json={"template_id": "reminder-water"})
    assert r.status_code == 200
    act = r.json()
    assert act["name"] == "Nhắc uống nước"
    profiles = db.list_profiles()
    assert len(profiles) == 1
    assert profiles[0]["name"] == "Mặc định"


def test_api_rejects_invalid_cron_with_friendly_400(client):
    pid = db.create_profile("General")
    r = client.post(
        "/api/activities",
        json={
            "profile_id": pid,
            "name": "Bad Cron",
            "prompt": "test",
            "trigger_type": "schedule",
            "trigger_config": {"type": "cron", "minute": "99", "hour": "25"},
        },
    )
    assert r.status_code == 400
    assert "không hợp lệ" in r.json()["detail"].lower()


def test_optional_password_protection_flow(client):
    # 1. Enable password via /api/settings — caller automatically receives session cookie
    r = client.post("/api/settings", json={"APP_PASSWORD": "mat-khau-de-nho"})
    assert r.status_code == 200
    assert config.app_password == "mat-khau-de-nho"
    assert client.get("/").status_code == 200

    # 2. Unauthenticated client is redirected on web pages and gets 401 on /api/*
    anon = TestClient(app)
    assert anon.get("/", follow_redirects=False).status_code == 303
    assert anon.get("/api/profiles").status_code == 401
    # Healthcheck and PWA SW remain accessible
    assert anon.get("/api/healthz").status_code == 200
    assert anon.get("/sw.js").status_code == 200

    # 3. Bearer token grants API access
    assert anon.get("/api/profiles", headers={"Authorization": "Bearer mat-khau-de-nho"}).status_code == 200

    # 4. Form login sets cookie for browser access
    bad_login = anon.post("/login", content="password=sai&next=/", headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False)
    assert bad_login.status_code == 401

    good_login = anon.post(
        "/login",
        content="password=mat-khau-de-nho&next=/profiles",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert good_login.status_code == 303
    assert good_login.headers["location"] == "/profiles"
    assert anon.get("/profiles").status_code == 200

    # 5. Clear password restores passwordless access
    client.post("/api/settings", json={"CLEAR_APP_PASSWORD": True})
    assert config.app_password == ""
    assert TestClient(app).get("/api/profiles").status_code == 200


def test_websocket_reverse_mcp_pairing_and_reconnect_flow(client):
    create_res = client.post("/api/machines", json={"name": "Laptop Văn Phòng"})
    assert create_res.status_code == 200
    data = create_res.json()
    code = data["pair_code"]
    mid = data["id"]

    try:
        # Step 1: Pair with 6-char code
        with client.websocket_connect(f"/ws/mcp?code={code}") as ws:
            hello = json.loads(ws.receive_text())
            assert hello["method"] == "auth/ok"
            issued_token = hello["params"]["token"]
            ws.send_text(json.dumps({
                "jsonrpc": "2.0",
                "method": "client/hello",
                "params": {"platform": "linux", "hostname": "office-box"},
            }))
            # Server triggers tools/list discovery after client/hello
            req = json.loads(ws.receive_text())
            assert req["method"] == "tools/list"
            ws.send_text(json.dumps({
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": {"tools": [{"name": "shell_run", "description": "Chạy lệnh"}]},
            }))

        # Pair code must now be consumed (one-time use!)
        row = db.get_machine(mid)
        assert row["pair_code"] is None
        assert row["hostname"] == "office-box"

        # Re-using consumed pair code must fail
        with client.websocket_connect(f"/ws/mcp?code={code}") as ws2:
            fail = json.loads(ws2.receive_text())
            assert fail["method"] == "auth/failed"

        # Step 2: Reconnect with long-lived token
        with client.websocket_connect(f"/ws/mcp?token={issued_token}") as ws3:
            ok = json.loads(ws3.receive_text())
            assert ok["method"] == "auth/ok"
            assert "token" not in ok["params"]  # token only sent during initial pair
    finally:
        mcp_bridge.unregister_session(mid)
        mcp_bridge.forget_machine(mid)


def test_connector_test_merges_saved_credentials_when_editing(client, monkeypatch):
    from tools.connectors import testing as conn_testing

    captured = {}

    def fake_test(ctype, creds):
        captured["type"] = ctype
        captured["creds"] = creds
        return {"ok": True, "info": "login OK"}

    monkeypatch.setattr("api.main._test_connector", fake_test)
    monkeypatch.setattr(
        "tools.net_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("142.250.185.109", 0))],
    )
    create_res = client.post(
        "/api/connectors",
        json={
            "type": "imap",
            "name": 'Gmail "Công ty"',
            "credentials": {
                "host": "imap.gmail.com",
                "port": 993,
                "username": "user@company.vn",
                "password": "saved-app-password-16ch",
            },
        },
    )
    assert create_res.status_code == 200
    cid = create_res.json()["id"]

    # Connectors HTML page must render safely with quotes in name
    assert client.get("/connectors").status_code == 200

    # When editing in UI, password is left blank ("") while testing connection
    test_res = client.post(
        "/api/connectors/test",
        json={
            "type": "imap",
            "connector_id": cid,
            "credentials": {"host": "imap.gmail.com", "port": 993, "username": "user@company.vn", "password": ""},
        },
    )
    assert test_res.status_code == 200
    assert test_res.json()["ok"] is True
    assert captured["creds"]["password"] == "saved-app-password-16ch"
