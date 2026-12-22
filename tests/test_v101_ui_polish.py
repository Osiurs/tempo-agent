"""v1.0.1 UX polish + friendly 404 + version bump.

Covers the QA-report Section-3 UI fixes that are server-observable:
- Friendly HTML 404 for browser page requests; JSON 404 preserved for /api.
- App version badge bumped to 1.0.1 (was stuck at 0.9.0).
- PWA service-worker cache name bumped so clients refetch new assets/HTML.
- Sidebar "Chi phí AI" label no longer truncates ("Chưa giới hạn").
- Primary-nav /activities label unified to "Công việc tự động".
- /machines pair-code & copy button no longer wrap (whitespace-nowrap);
  OS-tab switch keeps the Step-2 default machine name in sync (selectOs).
- /chat: "+ Hội thoại mới" has a loading state; desktop app-shell layout
  (viewport flexes, composer pinned) replaces the double-scrollbar.
- Home one-prompt textarea gets a taller mobile min-height.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent import alerts, health, llm as llm_mod, tools as tool_registry
from tools import everyday
from api import auth
from api.main import app
from core import db
from core.config import config


@pytest.fixture(autouse=True)
def _clean_state():
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()
    health.invalidate_llm_health()
    everyday.clear_everyday_caches()
    llm_mod.reset_client()
    yield
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()
    health.invalidate_llm_health()
    everyday.clear_everyday_caches()
    llm_mod.reset_client()


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "")
    monkeypatch.setattr(config, "fernet_key", "")
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.setattr(config, "llm_api_key", "sk-test-v101")
    monkeypatch.setattr(config, "failure_alert_channel", "off")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()
    tool_registry.load_builtin_tools()
    with TestClient(app) as c:
        yield c


# ==================== Friendly 404 ====================

def test_unknown_browser_path_serves_friendly_html_404(client):
    r = client.get("/settings", headers={"Accept": "text/html"})
    assert r.status_code == 404
    assert "text/html" in r.headers.get("content-type", "")
    # Friendly copy + at least one escape hatch link, not a raw JSON blob.
    assert "Không tìm thấy trang" in r.text
    assert 'href="/"' in r.text


def test_api_unknown_path_still_returns_json_404(client):
    r = client.get("/api/does-not-exist", headers={"Accept": "application/json"})
    assert r.status_code == 404
    assert "application/json" in r.headers.get("content-type", "")
    assert r.json().get("detail")


def test_htmx_request_for_unknown_path_not_given_full_html_page(client):
    # HTMX swaps would break if we returned a whole <html> document.
    r = client.get("/nope", headers={"Accept": "text/html", "HX-Request": "true"})
    assert r.status_code == 404
    assert "Không tìm thấy trang" not in r.text


# ==================== Version + service worker ====================

def test_app_version_bumped_to_101():
    assert app.version == "1.0.3"


def test_version_badge_renders_on_sidebar(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "v1.0.3" in r.text


def test_service_worker_cache_name_bumped(client):
    sw = client.get("/sw.js")
    assert sw.status_code == 200
    assert "tempo-v1.0.3" in sw.text
    # old cache names must be gone so activate() purges them
    assert "tempo-v1.0.2" not in sw.text and "tempo-v0.9.0" not in sw.text


# ==================== Sidebar labels ====================

def test_sidebar_cost_label_not_truncated(client):
    r = client.get("/")
    assert "Chưa giới hạn" in r.text
    assert "Không giới hạn · Đặt mức" not in r.text


def test_primary_nav_activities_label_unified(client):
    r = client.get("/")
    assert "Công việc tự động" in r.text
    assert "Lịch hẹn &amp; Mẫu" not in r.text
    assert "Lịch hẹn & Mẫu" not in r.text


# ==================== /machines pair-code + OS tab ====================

def test_machines_paircode_and_copy_button_nowrap(client):
    html = client.get("/machines").text
    assert "whitespace-nowrap" in html
    # The OS-tab -> default-name sync helper is wired in.
    assert "selectOs(" in html
    assert "_defaultNames" in html


def test_machines_os_tabs_call_selectos(client):
    html = client.get("/machines").text
    for os_key in ("windows", "macos", "linux"):
        assert f"selectOs('{os_key}')" in html
    # tab buttons must go through selectOs(), not reassign detectedOs inline
    assert "@click=\"detectedOs = '" not in html


def test_machines_download_is_direct_not_a_github_redirect(client):
    html = client.get("/machines").text
    # New flow: fetch the installer through our own server + blob download,
    # with a spinner — never a top-level navigation to GitHub.
    assert "downloadingOs" in html
    assert "window.location.href = '/tempo-local/installer" not in html
    assert "createObjectURL" in html
    # On a server-relay failure, fall back to the browser downloading the asset
    # directly via direct_url (still a download, not a GitHub page).
    assert "direct_url" in html


# ==================== /chat layout + new-thread loading ====================

def test_chat_new_thread_has_loading_state(client):
    html = client.get("/chat").text
    assert "creatingThread" in html
    assert "Đang mở..." in html


def test_chat_desktop_appshell_layout(client):
    html = client.get("/chat").text
    # root column is viewport-height on desktop, only the viewport scrolls
    assert "md:h-[calc(100dvh-4rem)]" in html
    assert "md:flex-1" in html


# ==================== Home prompt textarea ====================

def test_home_prompt_textarea_has_responsive_min_height(client):
    html = client.get("/").text
    assert "min-h-[96px] sm:min-h-[64px]" in html
