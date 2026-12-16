"""Comprehensive tests for v0.4.0 features & bugfixes:
- Security & RAM fixes: /login XSS escaping, X-Forwarded-For spoofing defense, bounded rate-limit RAM, /api/docs CSP
- Schema fix: PATCH /api/activities/{id} changing profile_id
- #A2: Smart tool suggestion (heuristic + LLM + missing connector detection)
- TB1: Expanded 19-template library (Telegram, Email, RSS, Notion, Discord/Slack)
- TB2: Automatic failure notifications + cooldown + test-alert endpoint
- TB3: Dry-run activity preview (in-memory, zero DB clutter)
- Phụ: Friendly Vietnamese tool labels, Dashboard empty-state hints, Activity Chaining (with cycle guard), Natural-language Cron
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from agent import alerts, tools as tool_registry
from agent.llm import LLMResponse
from api import auth
from api.main import app
from core import db
from core.activity_templates import TEMPLATES
from core.config import config
from core.natural_cron import parse_natural_cron
from scheduler.engine import _build_trigger


@pytest.fixture(autouse=True)
def _clean_state():
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()
    yield
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()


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
    with TestClient(app) as c:
        yield c


# ==================== 1. Security, RAM & Schema Fixes ====================

def test_login_page_escapes_xss_in_next_param(client, monkeypatch):
    monkeypatch.setattr(config, "app_password", "mat-khau-123")
    payload = '/activities"><script>alert(1)</script>'
    r = client.get("/login", params={"next": payload})
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in r.text
    assert "&quot;&gt;&lt;script&gt;" in r.text


def test_login_rate_limiter_ignores_spoofed_xff_from_untrusted_public_peer(monkeypatch):
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    assert auth._is_trusted_proxy_peer("203.0.113.42") is False
    assert auth._is_trusted_proxy_peer("127.0.0.1") is True
    assert auth._is_trusted_proxy_peer("172.18.0.2") is True


def test_login_rate_limiter_bounds_memory_under_ip_flood():
    for i in range(auth._MAX_TRACKED_IPS + 300):
        auth._login_record_failure(f"198.51.100.{i}")
    assert len(auth._login_attempts) <= auth._MAX_TRACKED_IPS


def test_api_docs_csp_allows_swagger_bundle_while_app_csp_stays_strict(client):
    docs_res = client.get("/api/docs")
    assert docs_res.status_code == 200
    assert "cdn.jsdelivr.net" in docs_res.headers.get("content-security-policy", "")

    home_csp = client.get("/").headers.get("content-security-policy", "")
    assert "cdn.jsdelivr.net" not in home_csp
    assert "connect-src 'self'" in home_csp


def test_patch_activity_can_change_profile_id(client):
    p1 = db.create_profile("Cá nhân")
    p2 = db.create_profile("Công việc")
    aid = db.create_activity(profile_id=p1, name="Việc đổi nhóm", prompt="Xin chào")

    r = client.patch(f"/api/activities/{aid}", json={"profile_id": p2})
    assert r.status_code == 200
    assert r.json()["profile_id"] == p2
    assert db.get_activity(aid)["profile_id"] == p2


def test_compiled_tailwind_css_contains_all_onboarding_and_modal_utilities():
    css = (Path(__file__).resolve().parent.parent / "web" / "static" / "app.tailwind.css").read_text()
    for required_cls in ("hover\\:shadow-md", "group-hover\\:translate-x-0\\.5", "transition-all", "shadow-lg"):
        assert required_cls in css, f"Missing compiled CSS class {required_cls}"


# ==================== 2. #A2 Smart Tool Suggestion ====================

def test_suggest_tools_heuristic_and_missing_connector_hint(client):
    r = client.post("/api/tools/suggest", json={
        "prompt": "Đọc tin tức mới nhất từ RSS VnExpress rồi gửi bản tóm tắt qua Telegram cho tôi",
        "use_llm": False,
    })
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert "rss_fetch" in data["tools"]
    # Telegram is not connected in fresh DB -> should gently warn in missing_connectors
    assert "Telegram" in data["missing_connectors"]


def test_suggest_tools_llm_path_filters_unknown_tools(client, monkeypatch):
    monkeypatch.setattr(config, "llm_api_key", "sk-fake-key")
    fake_resp = LLMResponse(
        content='{"tools": ["rss_fetch", "write_file", "hallucinated_tool_xyz"], "reason": "Cần đọc RSS và lưu file."}',
        tool_calls=[],
        stop_reason="end_turn",
        input_tokens=30,
        output_tokens=15,
    )
    fake_client = AsyncMock()
    fake_client.chat = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr("agent.suggest.get_llm", lambda: fake_client)

    r = client.post("/api/tools/suggest", json={
        "prompt": "Lấy tin RSS và lưu vào file",
        "use_llm": True,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["source"] == "llm"
    assert body["tools"] == ["rss_fetch", "write_file"]
    assert "hallucinated_tool_xyz" not in body["tools"]


# ==================== 3. TB1 Expanded Template Library ====================

def test_all_19_templates_have_valid_triggers_and_instantiate_cleanly(client):
    assert len(TEMPLATES) >= 18
    categories = {t["category"] for t in TEMPLATES}
    assert {"Telegram", "Email", "Tin tức & RSS", "Notion & Nhóm chat"}.issubset(categories)

    for tpl in TEMPLATES:
        if tpl["trigger_type"] == "schedule":
            trig = _build_trigger(tpl["trigger_config"])
            assert trig is not None, f"Template {tpl['id']} has invalid trigger"
        res = client.post("/api/activities/from-template", json={"template_id": tpl["id"]})
        assert res.status_code == 200, f"Failed creating template {tpl['id']}"

    html = client.get("/templates").text
    assert "Bắn điểm tin RSS sáng qua Telegram" in html
    assert "Tóm tắt Email chưa đọc buổi sáng" in html
    assert "Tạo trang Nhật ký ngày mới trên Notion" in html


# ==================== 4. TB3 Dry-Run Preview ====================

def test_dry_run_executes_tools_and_leaves_zero_db_rows(client, monkeypatch):
    calls = [
        LLMResponse(
            content="",
            tool_calls=[{"id": "call_1", "name": "log_message", "arguments": {"message": "dry-run ping"}}],
            stop_reason="tool_use",
            input_tokens=12,
            output_tokens=8,
        ),
        LLMResponse(
            content="Kết quả xem trước OK!",
            tool_calls=[],
            stop_reason="end_turn",
            input_tokens=10,
            output_tokens=5,
        ),
    ]
    fake_llm = AsyncMock()
    fake_llm.chat = AsyncMock(side_effect=calls)
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    res = client.post("/api/activities/dry-run", json={
        "name": "Bản nháp",
        "prompt": "Ghi log thử rồi báo lại",
        "tools": ["log_message"],
    })
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["output"] == "Kết quả xem trước OK!"
    assert len(data["actions"]) == 1
    assert data["actions"][0]["tool_name"] == "log_message"
    assert data["actions"][0]["tool_label"] == "Ghi chú vào nhật ký"

    # Must NOT pollute DB tables!
    assert db.list_activities() == []
    assert db.list_executions() == []


# ==================== 5. TB2 Automatic Failure Notifications ====================

def test_failure_alert_triggers_on_failed_activity_with_cooldown(client, monkeypatch):
    monkeypatch.setattr(config, "failure_alert_channel", "desktop")
    delivered = []

    def fake_desktop_notify(title: str, body: str) -> dict:
        delivered.append((title, body))
        return {"ok": True}

    monkeypatch.setattr("tools.notification.desktop_notify", fake_desktop_notify)

    pid = db.create_profile("Mặc định")
    aid = db.create_activity(profile_id=pid, name="Việc Lỗi Key", prompt="Chạy thử")

    # No LLM key configured -> run fails -> sends 1st alert
    r1 = client.post(f"/api/activities/{aid}/run")
    assert r1.status_code == 200
    assert r1.json()["status"] == "failed"
    assert len(delivered) == 1
    assert "Việc Lỗi Key" in delivered[0][0]

    # Immediate 2nd failure on same activity is throttled by 5-min cooldown
    r2 = client.post(f"/api/activities/{aid}/run")
    assert r2.json()["status"] == "failed"
    assert len(delivered) == 1

    # Manual test-alert button from /setup bypasses cooldown (force=True)
    t_res = client.post("/api/settings/test-alert", json={"FAILURE_ALERT_CHANNEL": "desktop"})
    assert t_res.status_code == 200
    assert t_res.json()["ok"] is True
    assert len(delivered) == 2


# ==================== 6. Phụ: Chaining, Natural Cron, Friendly Labels ====================

def test_activity_chaining_passes_output_and_prevents_cycles(client, monkeypatch):
    seen_prompts: list[str] = []

    async def fake_chat(messages, tools=None, system=None, max_retries=None):
        user_msg = messages[0]["content"]
        seen_prompts.append(user_msg)
        return LLMResponse(
            content=f"Xử lý xong ({len(seen_prompts)})",
            tool_calls=[],
            stop_reason="end_turn",
            input_tokens=5,
            output_tokens=5,
        )

    fake_llm = AsyncMock()
    fake_llm.chat = fake_chat
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    pid = db.create_profile("Chuỗi việc")
    b_id = db.create_activity(profile_id=pid, name="Bước 2: Gửi báo cáo", prompt="Tóm tắt kết quả trước")
    a_id = db.create_activity(
        profile_id=pid,
        name="Bước 1: Thu thập",
        prompt="Lấy dữ liệu",
        conditions={"on_success_activity_id": b_id},
    )
    # Create a cycle B -> A to verify cycle guard stops cleanly!
    db.update_activity(b_id, conditions={"on_success_activity_id": a_id})

    res = client.post(f"/api/activities/{a_id}/run")
    assert res.status_code == 200
    payload = res.json()
    assert payload["status"] == "success"
    assert payload["chained"]["activity_id"] == b_id
    # Exactly 2 runs (A then B; B->A blocked because A is already in _chain_visited!)
    assert len(seen_prompts) == 2
    assert "Xử lý xong (1)" in seen_prompts[1]

    # Self-chaining via API must return friendly 400
    bad = client.patch(f"/api/activities/{a_id}", json={"conditions": {"on_success_activity_id": a_id}})
    assert bad.status_code == 400


@pytest.mark.parametrize(
    "phrase,expected_cron",
    [
        ("mỗi 15 phút", "*/15 * * * *"),
        ("moi 2 tieng", "0 */2 * * *"),
        ("7h30 sáng mỗi ngày", "30 7 * * *"),
        ("8h sáng thứ 2 đến thứ 6", "0 8 * * 1-5"),
        ("20h tối chủ nhật", "0 20 * * 0"),
        ("8h30 t2, t4, t6", "30 8 * * 1,3,5"),
        ("9h sáng cuối tuần", "0 9 * * 6,0"),
        ("8h ngày 15 hàng tháng", "0 8 15 * *"),
    ],
)
def test_natural_language_vietnamese_cron_parser(client, phrase, expected_cron):
    parsed = parse_natural_cron(phrase)
    assert parsed["ok"] is True
    assert parsed["cron"] == expected_cron

    api_res = client.post("/api/cron/parse", json={"text": phrase})
    assert api_res.status_code == 200
    body = api_res.json()
    assert body["ok"] is True
    assert body["cron"] == expected_cron
    assert body["human_vi"]


def test_tools_endpoint_returns_friendly_vietnamese_labels(client):
    r = client.get("/api/tools")
    assert r.status_code == 200
    by_name = {t["name"]: t for t in r.json()}
    assert by_name["read_file"]["label"] == "Đọc file dữ liệu"
    assert by_name["rss_fetch"]["label"] == "Đọc tin tức RSS"
    assert by_name["desktop_notify"]["label"] == "Hiện thông báo màn hình"
