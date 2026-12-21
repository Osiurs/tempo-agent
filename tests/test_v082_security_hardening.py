"""Security hardening & regression test suite for Tempo Agent v0.8.2.

Verifies all pre-pentest hardening fixes:
1. SSRF & Redirect Bypass Protection (loopback, RFC1918, CGNAT, Cloud Metadata, IPv4-mapped IPv6,
   302 open redirects across http_get, http_post_json, web_read_page, rss_fetch).
2. Webhook Domain Allowlist (Discord & Slack) + IMAP/SMTP Host SSRF + LLM Metadata SSRF
   (while preserving localhost / host.docker.internal Ollama support).
3. DOM & Stored XSS Hardening on `/inbox` (fileError via x-text) and `_output_md` link sanitizer.
4. Session Cookie `Secure` flag over HTTPS + CSRF `Origin`/`Sec-Fetch-Site` defense-in-depth.
5. `/api/backup/import` 1 MiB body ceiling, record count caps, field clamping, and safe setting checks.
6. Token Budget visibility on Sidebar & Dashboard KPI tile.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from agent import alerts, health, tools as tool_registry
from api import auth
from api.main import app
from api.web import _output_md
from core import connectors as conn_db, db, token_budget
from core.config import config
from tools import everyday, http_tools, net_guard
from tools.connectors import mail as mail_conn, messaging as msg_conn, rss as rss_conn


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
    monkeypatch.setattr(config, "llm_api_key", "")
    monkeypatch.setattr(config, "failure_alert_channel", "off")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()
    tool_registry.load_builtin_tools()
    with TestClient(app) as c:
        yield c


# ==================== 1. SSRF & Redirect Protection ====================

@pytest.mark.parametrize("bad_url", [
    "http://127.0.0.1:8000/api/healthz",
    "http://localhost:8000/api/settings",
    "http://0.0.0.0:8000/",
    "http://169.254.169.254/latest/meta-data/",
    "http://169.254.169.254/computeMetadata/v1/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://[::1]:8000/",
    "http://[::ffff:169.254.169.254]/computeMetadata/v1/",
    "http://[::ffff:127.0.0.1]:8000/",
    "http://[fd00:ec2::254]/latest/meta-data/",
    "http://10.0.0.1/admin",
    "http://172.16.0.5/internal",
    "http://192.168.1.1/router",
    "http://100.64.0.1/cgnat",
    "file:///etc/passwd",
    "gopher://127.0.0.1:6379/_INFO",
    "ftp://example.org/secret.txt",
])
def test_ssrf_direct_blocked_across_http_web_and_rss(bad_url):
    assert net_guard.validate_public_url(bad_url) is not None

    r_get = asyncio.run(http_tools.http_get(bad_url))
    assert "error" in r_get

    r_post = asyncio.run(http_tools.http_post_json(bad_url, {"a": 1}))
    assert "error" in r_post

    r_web = asyncio.run(everyday.web_read_page(bad_url))
    assert r_web["ok"] is False

    r_rss = rss_conn.rss_fetch(bad_url)
    assert r_rss.get("ok") is False and "error" in r_rss


def test_ssrf_dns_rebinding_to_metadata_blocked(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(2, 1, 6, "", ("169.254.169.254", 0))]

    monkeypatch.setattr("tools.net_guard.socket.getaddrinfo", fake_getaddrinfo)
    err = net_guard.validate_public_url("https://rebind.attacker.example/feed.xml")
    assert err is not None and "metadata" in err.lower()


def test_ssrf_open_redirect_blocked_before_second_hop(monkeypatch):
    """A public URL returning 302 -> http://169.254.169.254/... must be aborted BEFORE hitting hop 2."""
    called_urls: list[str] = []

    class _FakeRedirectResp:
        def __init__(self, status_code: int, location: str = ""):
            self.status_code = status_code
            self.headers = {"location": location} if location else {}
            self.text = ""
            self.encoding = "utf-8"
            self.is_success = 200 <= status_code < 300
            self.url = "https://example.org/start"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def iter_bytes(self):
            yield b""

        async def aiter_bytes(self):
            yield b""

    async def fake_request(self, method, url, **kwargs):
        called_urls.append(str(url))
        return _FakeRedirectResp(302, "http://169.254.169.254/computeMetadata/v1/")

    def fake_sync_stream(self, method, url, **kwargs):
        called_urls.append(str(url))
        return _FakeRedirectResp(302, "http://127.0.0.1:8000/api/settings")

    def fake_async_stream(self, method, url, **kwargs):
        called_urls.append(str(url))
        return _FakeRedirectResp(301, "http://[::ffff:169.254.169.254]/latest/meta-data/")

    monkeypatch.setattr(
        "tools.net_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    monkeypatch.setattr("tools.http_tools.httpx.AsyncClient.request", fake_request)
    monkeypatch.setattr("httpx.Client.stream", fake_sync_stream)
    monkeypatch.setattr("tools.everyday.httpx.AsyncClient.stream", fake_async_stream)

    r1 = asyncio.run(http_tools.http_get("https://example.org/start"))
    assert "error" in r1 and "chuyển hướng" in r1["error"].lower()

    r2 = asyncio.run(http_tools.http_post_json("https://example.org/start", {"x": 1}))
    assert "error" in r2 and "chuyển hướng" in r2["error"].lower()

    r3 = rss_conn.rss_fetch("https://example.org/rss.xml")
    assert r3.get("ok") is False and "chuyển hướng" in r3["error"].lower()

    r4 = asyncio.run(everyday.web_read_page("https://example.org/page"))
    assert r4["ok"] is False and "chuyển hướng" in r4["error"].lower()

    # Confirm the internal/metadata URLs were NEVER requested!
    assert all("169.254.169.254" not in u and "127.0.0.1" not in u for u in called_urls)


# ==================== 2. Webhook, Mail & LLM Endpoint SSRF ====================

@pytest.mark.parametrize("ctype,bad_url", [
    ("discord_webhook", "http://169.254.169.254/computeMetadata/v1/"),
    ("discord_webhook", "http://127.0.0.1:8000/api/healthz"),
    ("discord_webhook", "https://evil.example/api/webhooks/1/2"),
    ("discord_webhook", "http://discord.com/api/webhooks/1/2"),
    ("discord_webhook", "https://discord.com/channels/1/2"),
    ("slack_webhook", "http://169.254.169.254/latest/meta-data/"),
    ("slack_webhook", "https://evil.example/services/T1/B2/X3"),
    ("slack_webhook", "https://hooks.slack.com/other/path"),
])
def test_webhook_ssrf_blocked_on_save_test_and_send(client, ctype, bad_url):
    # 1. Blocked at connector save time
    r_save = client.post("/api/connectors", json={
        "type": ctype,
        "name": "Evil Webhook",
        "credentials": {"webhook_url": bad_url},
    })
    assert r_save.status_code == 400

    # 2. Blocked at connector test endpoint
    r_test = client.post("/api/connectors/test", json={
        "type": ctype,
        "credentials": {"webhook_url": bad_url},
    })
    assert r_test.status_code == 200
    assert r_test.json()["ok"] is False

    # 3. Blocked directly in send helper
    if ctype == "discord_webhook":
        assert "error" in msg_conn.discord_send({"webhook_url": bad_url}, "hi")
    else:
        assert "error" in msg_conn.slack_send({"webhook_url": bad_url}, "hi")


def test_webhook_update_patch_also_validates_domain(client):
    r_ok = client.post("/api/connectors", json={
        "type": "discord_webhook",
        "name": "Good Discord",
        "credentials": {"webhook_url": "https://discord.com/api/webhooks/111/aaa"},
    })
    assert r_ok.status_code == 200
    cid = r_ok.json()["id"]

    r_bad_patch = client.patch(f"/api/connectors/{cid}", json={
        "credentials": {"webhook_url": "http://169.254.169.254/latest/meta-data/"},
    })
    assert r_bad_patch.status_code == 400


def test_mail_imap_smtp_ssrf_blocked(client):
    for mtype in ("imap", "smtp"):
        r = client.post("/api/connectors", json={
            "type": mtype,
            "name": "Internal Mail Probe",
            "credentials": {"host": "169.254.169.254", "port": 25, "username": "u@x.com", "password": "pw"},
        })
        assert r.status_code == 400

    assert mail_conn.test_smtp({"host": "127.0.0.1", "port": 25, "username": "a@b.c", "password": "pw"})["ok"] is False
    assert mail_conn.test_imap({"host": "169.254.169.254", "port": 993, "username": "a@b.c", "password": "pw"})["ok"] is False
    res_send = mail_conn.smtp_send_mail(
        {"host": "127.0.0.1", "port": 25, "username": "a@b.c", "password": "pw"},
        to="x@y.com", subject="s", body="b",
    )
    assert res_send["ok"] is False


def test_llm_settings_blocks_cloud_metadata_but_allows_local_ollama(client, monkeypatch):
    # Metadata endpoints must be rejected on save, test, models, and health check
    for bad_base in (
        "http://169.254.169.254/computeMetadata/v1",
        "http://metadata.google.internal/v1",
        "http://[::ffff:169.254.169.254]/v1",
        "file:///etc/passwd",
    ):
        assert client.post("/api/settings", json={"LLM_API_BASE": bad_base}).status_code == 400
        rt = client.post("/api/settings/test", json={"LLM_API_BASE": bad_base, "LLM_API_KEY": "sk-x"})
        assert rt.status_code == 200 and rt.json()["ok"] is False
        rm = client.post("/api/settings/models", json={"LLM_API_BASE": bad_base, "LLM_API_KEY": "sk-x"})
        assert rm.status_code == 200 and rm.json()["ok"] is False

    # Local Ollama (localhost & host.docker.internal) MUST still pass net_guard(allow_local=True)!
    assert net_guard.validate_public_url("http://localhost:11434/v1", allow_local=True) is None
    assert client.post("/api/settings", json={"LLM_API_BASE": "http://localhost:11434/v1"}).status_code == 200


# ==================== 3. DOM & Stored XSS Hardening ====================

def _assert_safe_rendered_html(rendered: str) -> None:
    """Parse rendered HTML with stdlib HTMLParser and assert strictly safe tag/attribute allowlist."""
    from html.parser import HTMLParser

    allowed_tags = {"a", "strong", "em", "code", "div", "br"}
    allowed_attrs = {"href", "target", "rel", "class"}

    class _AuditParser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            assert tag.lower() in allowed_tags, f"Unexpected HTML tag rendered: <{tag}>"
            for k, v in attrs:
                kl = k.lower()
                assert kl in allowed_attrs, f"Unexpected attribute rendered: {k}={v!r}"
                assert not kl.startswith("on"), f"Event handler attribute rendered: {k}"
                if kl == "href":
                    vl = (v or "").strip().lower()
                    assert vl.startswith(("http://", "https://")), f"Unsafe href scheme: {v!r}"

    _AuditParser().feed(rendered)


def test_output_md_blocks_script_img_javascript_and_attribute_breakout():
    payloads = [
        '<script>alert("xss")</script>',
        '<img src=x onerror=alert(1)>',
        '<svg/onload=alert(1)>',
        '[Click me](javascript:alert(1))',
        '[Click me](data:text/html,<script>alert(1)</script>)',
        '[Breakout](https://example.org"onclick="alert(1))',
        "[Single](https://example.org'onmouseover='alert(1))",
        '[Entity](https://example.org&quot;onclick=alert(1))',
    ]
    for raw in payloads:
        rendered = str(_output_md(raw))
        _assert_safe_rendered_html(rendered)

    # Legitimate markdown links still render safely with rel="noopener noreferrer"
    safe_link = str(_output_md("Xem [VnExpress](https://vnexpress.net/tin-tuc?a=1&b=2)"))
    _assert_safe_rendered_html(safe_link)
    assert 'href="https://vnexpress.net/tin-tuc?a=1&amp;b=2"' in safe_link
    assert 'rel="noopener noreferrer"' in safe_link


def test_inbox_template_uses_safe_xtext_for_file_errors_and_sanitizes_stored_file(client, tmp_path, monkeypatch):
    # Store a malicious .md file inside storage/ first so the file viewer pane renders on /inbox
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    (storage_dir / "xss_test.md").write_text(
        '# Hello\n<script>alert(1)</script>\n<img src=x onerror=alert(1)>\n[bad](https://example.org"onclick="alert(1))\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("tools.file_ops._storage_root", lambda: storage_dir.resolve())

    r = client.get("/inbox")
    assert r.status_code == 200
    html = r.text
    assert 'x-text="fileError"' in html
    assert "+ d.error +" not in html

    read_r = client.get("/api/files/content", params={"path": "xss_test.md"})
    assert read_r.status_code == 200
    body = read_r.json()
    assert body["ok"] is True
    _assert_safe_rendered_html(body["html"])


# ==================== 4. Session Cookie Secure Flag & CSRF Origin Check ====================

def test_session_cookie_secure_flag_matches_https_transport(client, monkeypatch):
    monkeypatch.setattr(config, "app_password", "super-secret-pw")

    # 1. Behind HTTPS proxy -> Secure flag MUST be present
    r_https = client.post(
        "/login",
        content="password=super-secret-pw&next=/",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Forwarded-Proto": "https",
        },
        follow_redirects=False,
    )
    assert r_https.status_code == 303
    cookie_https = r_https.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie_https
    assert "samesite=lax" in cookie_https
    assert "secure" in cookie_https

    # 2. Local plain HTTP -> Secure flag omitted so http://localhost works smoothly
    r_http = client.post(
        "/login",
        content="password=super-secret-pw&next=/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert r_http.status_code == 303
    cookie_http = r_http.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie_http
    assert "samesite=lax" in cookie_http
    assert "secure" not in cookie_http

    # 3. Setting password via /api/settings over HTTPS also sets Secure cookie
    r_set = client.post(
        "/api/settings",
        json={"APP_PASSWORD": "new-password-123"},
        headers={
            "Authorization": "Bearer super-secret-pw",
            "X-Forwarded-Proto": "https",
        },
    )
    assert r_set.status_code == 200
    cookie_set = r_set.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie_set
    assert "secure" in cookie_set


def test_csrf_cross_site_mutations_blocked_even_without_password(client, monkeypatch):
    # Cross-site POST with foreign Origin -> 403
    r_evil_origin = client.post(
        "/api/profiles",
        json={"name": "Pwned"},
        headers={"Origin": "https://evil-site.example"},
    )
    assert r_evil_origin.status_code == 403

    # Sandboxed iframe Origin: null -> 403
    r_null_origin = client.post(
        "/api/profiles",
        json={"name": "Pwned Null"},
        headers={"Origin": "null"},
    )
    assert r_null_origin.status_code == 403

    # Modern browser Sec-Fetch-Site: cross-site -> 403
    r_sfs = client.post(
        "/api/profiles",
        json={"name": "Pwned SFS"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_sfs.status_code == 403

    # Same-origin browser request succeeds
    r_same = client.post(
        "/api/profiles",
        json={"name": "Legit Profile"},
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r_same.status_code in (200, 201)

    # Bearer-authenticated API request bypasses browser CSRF check
    monkeypatch.setattr(config, "app_password", "api-token-xyz")
    r_bearer = client.post(
        "/api/profiles",
        json={"name": "API Profile"},
        headers={"Authorization": "Bearer api-token-xyz", "Origin": "https://external-tool.example"},
    )
    assert r_bearer.status_code in (200, 201)


# ==================== 5. Backup Import Bounds & Validation ====================

def test_backup_import_enforces_size_record_caps_and_url_checks(client):
    # 1. Oversized payload (> 1 MiB) -> 413
    huge = b'{"activities": [], "pad": "' + (b"A" * (1_048_576 + 100)) + b'"}'
    r_big = client.post("/api/backup/import", content=huge, headers={"Content-Type": "application/json"})
    assert r_big.status_code == 413

    # 2. Malformed JSON / non-object JSON -> 400
    assert client.post("/api/backup/import", content=b"{bad json", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/backup/import", content=b"[1, 2, 3]", headers={"Content-Type": "application/json"}).status_code == 400

    # 3. Exceeds profile count limit (> 50) -> 400
    too_many_profiles = {"profiles": [{"name": f"P{i}"} for i in range(51)], "activities": []}
    assert client.post("/api/backup/import", json=too_many_profiles).status_code == 400

    # 4. Exceeds activity count limit (> 200) -> 400
    too_many_acts = {
        "profiles": [],
        "activities": [{"name": f"A{i}", "prompt": "do something"} for i in range(201)],
    }
    assert client.post("/api/backup/import", json=too_many_acts).status_code == 400

    # 5. Malicious metadata LLM_API_BASE inside backup settings -> 400
    evil_backup = {
        "profiles": [],
        "activities": [],
        "settings": {"LLM_API_BASE": "http://169.254.169.254/computeMetadata/v1"},
    }
    assert client.post("/api/backup/import", json=evil_backup).status_code == 400

    # 6. Malformed types (non-numeric id / max_retries) safely handled & clamped
    messy_valid = {
        "profiles": [{"id": "not-an-int", "name": "A" * 200}],
        "activities": [{
            "profile_id": "bad",
            "name": "B" * 200,
            "prompt": "C" * 9000,
            "max_retries": "999",
            "timeout_seconds": "999999",
            "trigger_type": "invalid_type",
        }],
    }
    r_ok = client.post("/api/backup/import", json=messy_valid)
    assert r_ok.status_code == 200
    acts = db.list_activities()
    assert len(acts) == 1
    assert len(acts[0]["name"]) <= 120
    assert len(acts[0]["prompt"]) <= 8000
    assert acts[0]["max_retries"] == 10
    assert acts[0]["timeout_seconds"] == 3600
    assert acts[0]["trigger_type"] == "manual"


# ==================== 6. Token Budget Surface on Sidebar & Dashboard ====================

def test_token_budget_visible_on_sidebar_and_dashboard(client):
    # Default disabled state still prominently shows link to /setup#budget
    r1 = client.get("/")
    assert r1.status_code == 200
    assert "/setup#budget" in r1.text
    assert "Không giới hạn · Đặt mức" in r1.text
    assert "Đặt hạn mức →" in r1.text

    # Once configured, Sidebar & Dashboard KPI tile display active percentage & compact limit
    token_budget.save_config(limit=100_000, period="day", action="auto_pause")
    r2 = client.get("/")
    assert r2.status_code == 200
    assert "0% · 0/100K" in r2.text
    assert "trần 100K" in r2.text
