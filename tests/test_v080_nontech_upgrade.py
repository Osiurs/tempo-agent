"""Comprehensive end-to-end test suite for Tempo Agent v0.8.0 Non-Tech Upgrade & Bugfixes.

Covers:
1. Bugfixes:
   - External failure & budget alerts (`agent/alerts.py` `_first_enabled_creds` -> `conn_db.list_by_type`)
   - One-Prompt Mode single-LLM creation (`proposal` payload -> zero redundant LLM call) + modal `openWith` seeding
   - `local_desktop_notify` friendly label & smart tool suggestions
   - App Password whitespace stripping & Notion URL-to-UUID extraction + `default_parent_page_id` fallback
2. New User-Centric Features:
   - `/inbox` Result Feed + safe Markdown formatter (XSS-safe) + `./storage/` File Viewer & Manager
   - 22 Fill-in-the-blanks Activity Templates (`inputs` + `render_template_prompt` + `require_approval`)
   - Short-term Activity Memory (`remember_info` / `recall_info`, automatic system-prompt injection, REST API)
   - One-time Vietnamese Reminders (`sau 30 phút nữa`, `sáng mai 8h30`) + multi-hour daily cron + auto-disable after 1st run
   - Everyday Zero-Config Tools (`web_read_page`, `web_search`, `weather_forecast`)
   - Safe Dry-Run Simulation (`safe_mode=True` prevents side-effects and returns `simulated_previews`)
   - Human-in-the-loop Approvals (`require_approval`, edit draft `override_text`, approve/reject)
   - 1-Click Quick Email Wizard (Gmail/Outlook IMAP+SMTP), Telegram Chat ID auto-detect, Notion shared pages API
   - Secure 2-Way Telegram Assistant (`handle_telegram_message`: auth check, `/help`, `/status`, `/list`, `/run`, `/approve`, `/reject`, natural sentence creation)
   - AI Error Doctor (`/api/executions/{id}/diagnose` with 1-click `suggested_patch`)
   - Global Vacation / Pause-All Mode (`/api/vacation` + scheduler skip + auto-resume expiry)
   - Activity Duplication, Execution Log Pruning, In-App Bell Notifications, Live Model Fetcher, 1-Click JSON Backup & Restore
3. Frontend & JavaScript Integrity:
   - Full HTML rendering of every page with rich populated data
   - `node --check` validation of `web/static/app.js` and every inline `<script>` tag across all rendered HTML pages
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from agent import alerts, telegram_bot, tools as tool_registry
from agent.llm import LLMResponse
from api import auth
from api.main import app
from core import connectors as conn_db, db
from core.activity_templates import TEMPLATES, by_id, render_template_prompt
from core.config import config
from core.natural_cron import parse_natural_cron, parse_natural_schedule
from scheduler import engine as sched_engine
from tools import everyday
from tools.connectors import loader as conn_loader, mail as mail_conn, notion as notion_conn


@pytest.fixture(autouse=True)
def _clean_global_state():
    from agent import health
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


# ==================== 1. Critical Bugfixes ====================

@pytest.mark.parametrize("channel,ctype,creds,mock_target", [
    ("telegram", "telegram", {"bot_token": "123:ABC", "default_chat_id": "998877"}, "tools.connectors.messaging.telegram_send"),
    ("discord", "discord_webhook", {"webhook_url": "https://discord.com/api/webhooks/1/abc"}, "tools.connectors.messaging.discord_send"),
    ("slack", "slack_webhook", {"webhook_url": "https://hooks.slack.com/services/T/B/X"}, "tools.connectors.messaging.slack_send"),
    ("smtp", "smtp", {"host": "smtp.gmail.com", "port": 587, "username": "u@gmail.com", "password": "pw"}, "tools.connectors.mail.smtp_send_mail"),
])
def test_bugfix_alerts_dispatch_to_real_connectors_and_create_in_app_notification(
    client, monkeypatch, channel, ctype, creds, mock_target
):
    """Regression for bug where alerts._first_enabled_creds called nonexistent list_connectors(type_filter=...)."""
    conn_db.create_connector(ctype, f"Test {ctype}", creds)
    sent_calls = []

    def fake_send(*args, **kwargs):
        sent_calls.append((args, kwargs))
        return {"ok": True}

    monkeypatch.setattr(mock_target, fake_send)
    monkeypatch.setattr(config, "failure_alert_channel", channel)

    res = asyncio.run(alerts.send_failure_alert(
        activity_id=42,
        activity_name="Báo cáo doanh thu",
        status="failed",
        user_error="Mất kết nối mạng tạm thời",
        force=True,
    ))
    assert res["ok"] is True
    assert res["channel"] == channel
    assert len(sent_calls) == 1

    # Also test 'auto' picks the enabled connector without crashing
    alerts.reset_alert_cooldowns()
    monkeypatch.setattr(config, "failure_alert_channel", "auto")
    res_auto = asyncio.run(alerts.send_failure_alert(
        activity_id=43,
        activity_name="Điểm tin sáng",
        status="timeout",
        user_error="Quá thời gian chờ",
        force=True,
    ))
    assert res_auto["ok"] is True
    assert res_auto["channel"] == channel
    assert len(sent_calls) == 2

    # In-app bell notification must also be recorded
    notifs = db.list_notifications()
    assert any("Điểm tin sáng" in n["title"] for n in notifs)


def test_bugfix_one_prompt_creation_with_approved_proposal_makes_zero_llm_calls(client, monkeypatch):
    """Regression for bug where clicking 'Tạo & Bật ngay' called LLM a 2nd time and could diverge from preview."""
    def fail_if_llm_called():
        raise AssertionError("get_llm() must NOT be called when pre-reviewed proposal is supplied!")

    monkeypatch.setattr("agent.activity_wizard.get_llm", fail_if_llm_called)

    trig_cfg = {"type": "cron", "minute": "0", "hour": "7", "day": "*", "month": "*", "day_of_week": "*"}
    proposal = {
        "name": "Báo thời tiết Hà Nội 7h sáng",
        "description": "Xem dự báo thời tiết mỗi sáng",
        "prompt": "Hãy tra cứu thời tiết Hà Nội hôm nay và khuyên mặc gì.",
        "trigger_type": "schedule",
        "trigger_config": trig_cfg,
        "tools": ["weather_forecast"],
    }
    r = client.post("/api/activities/from-prompt", json={
        "text": "Mỗi 7h sáng báo thời tiết Hà Nội",
        "enabled": True,
        "proposal": proposal,
    })
    assert r.status_code == 200
    created = r.json()
    assert created["name"] == "Báo thời tiết Hà Nội 7h sáng"
    assert created["tools"] == ["weather_forecast"]
    assert created["trigger_config"] == trig_cfg


def test_bugfix_local_desktop_notify_label_and_new_everyday_tool_suggestions(client):
    """Regression for tempo-local's local_desktop_notify lacking friendly Vietnamese label & keyword rules."""
    assert tool_registry.friendly_tool_label("local_desktop_notify") != "local_desktop_notify"
    assert "thông báo" in tool_registry.friendly_tool_label("local_desktop_notify").lower()

    r_weather = client.post("/api/tools/suggest", json={"prompt": "Xem dự báo thời tiết Đà Nẵng ngày mai xem có mưa không", "use_llm": False})
    assert "weather_forecast" in r_weather.json()["tools"]

    r_search = client.post("/api/tools/suggest", json={"prompt": "Tìm kiếm trên mạng giá vàng hôm nay rồi nhớ lại để mai so sánh", "use_llm": False})
    tools = r_search.json()["tools"]
    assert "web_search" in tools
    assert "remember_info" in tools


def test_bugfix_app_password_spaces_and_notion_url_extraction(monkeypatch):
    """Google/Microsoft 16-char App Passwords have spaces; Notion users paste full URLs instead of 32-char UUIDs."""
    assert mail_conn._clean_mail_password("abcd efgh ijkl mnop") == "abcdefghijklmnop"
    assert mail_conn._clean_mail_password({"password": "  xyzw 1234  ", "host": "imap.gmail.com"}) == "xyzw1234"

    full_url = "https://www.notion.so/myworkspace/Ke-hoach-tuan-1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d?v=ffffffffffffffffffffffffffffffff&pvs=4"
    assert notion_conn.extract_notion_id(full_url) == "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"

    dashed_url = "https://www.notion.so/12345678-1234-1234-1234-1234567890ab"
    assert notion_conn.extract_notion_id(dashed_url) == "12345678-1234-1234-1234-1234567890ab"

    # notion_create_page falls back to creds["default_parent_page_id"] when parent_page_id is omitted
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=30):
        captured["url"] = url
        captured["json"] = json
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"id": "new-page-1", "url": "https://notion.so/new-page-1"}
        return resp

    monkeypatch.setattr("tools.connectors.notion.httpx.post", fake_post)
    res = notion_conn.notion_create_page(
        creds={"integration_token": "secret_xxx", "default_parent_page_id": full_url},
        parent_page_id="",
        title="Nhật ký sáng",
        body="Nội dung thử nghiệm",
    )
    assert res["ok"] is True
    assert captured["json"]["parent"]["page_id"] == "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"


# ==================== 2. Inbox, Markdown XSS Safety & Storage File Manager ====================

def test_inbox_page_and_storage_file_manager_with_traversal_protection(client):
    storage_dir = Path(config.database_path).resolve().parent
    (storage_dir / "bao-cao-sang.md").write_text("# Điểm tin\n\n- Tin số 1\n- Tin số 2", encoding="utf-8")
    (storage_dir / "notes").mkdir(exist_ok=True)
    (storage_dir / "notes" / "viec-can-lam.txt").write_text("Mua sữa lúc 5h chiều", encoding="utf-8")
    (storage_dir / ".env.secret").write_text("SECRET=123", encoding="utf-8")

    # Seed an execution containing Markdown AND an attempted XSS payload
    pid = db.create_profile("Cá nhân")
    aid = db.create_activity(profile_id=pid, name="Điểm tin sáng", prompt="Tóm tắt tin")
    eid = db.create_execution(aid)
    db.finish_execution(
        eid,
        "success",
        output="**Tin nổi bật**: Đọc tại [VnExpress](https://vnexpress.net)\n<script>alert('xss')</script>",
    )

    # 1. GET /inbox renders clean Markdown without raw <script> injection
    inbox_res = client.get("/inbox")
    assert inbox_res.status_code == 200
    assert "<strong>Tin nổi bật</strong>" in inbox_res.text
    assert 'href="https://vnexpress.net"' in inbox_res.text
    assert "<script>alert('xss')</script>" not in inbox_res.text
    assert "&lt;script&gt;alert(" in inbox_res.text
    assert "bao-cao-sang.md" in inbox_res.text

    # 2. GET /api/files lists user files but NEVER tempo.db or hidden dotfiles
    files_res = client.get("/api/files")
    assert files_res.status_code == 200
    paths = {f["path"] for f in files_res.json()["files"]}
    assert "bao-cao-sang.md" in paths
    assert "notes/viec-can-lam.txt" in paths
    assert "tempo.db" not in paths
    assert ".env.secret" not in paths

    # 3. Read & Download valid file
    content_res = client.get("/api/files/content", params={"path": "bao-cao-sang.md"})
    assert content_res.status_code == 200
    assert "Điểm tin" in content_res.json()["content"]

    dl_res = client.get("/api/files/download", params={"path": "notes/viec-can-lam.txt"})
    assert dl_res.status_code == 200
    assert "Mua sữa" in dl_res.text

    # 4. Path traversal & protected DB access MUST be rejected
    for bad_path in ("../.env", "../../etc/passwd", "tempo.db"):
        bad_r = client.get("/api/files/content", params={"path": bad_path})
        assert bad_r.status_code in (400, 403, 404), f"Expected block for {bad_path}, got {bad_r.status_code}"
        bad_del = client.delete("/api/files", params={"path": bad_path})
        assert bad_del.status_code in (400, 403, 404)

    # Also ensure hidden dotfiles cannot be deleted via API
    assert client.delete("/api/files", params={"path": ".env.secret"}).status_code in (400, 403, 404)

    # 5. Delete legitimate user file
    del_ok = client.delete("/api/files", params={"path": "notes/viec-can-lam.txt"})
    assert del_ok.status_code == 200
    assert not (storage_dir / "notes" / "viec-can-lam.txt").exists()


# ==================== 3. Fill-in-the-blanks Templates (22 templates) ====================

def test_22_templates_and_fill_in_the_blanks_customization(client):
    assert len(TEMPLATES) >= 22

    # Customize a template with default example.com so placeholder example.com is completely replaced
    tpl = by_id("ping-url")
    assert tpl is not None
    rendered = render_template_prompt(tpl, {"site_url": "https://vnexpress.net"})
    assert "https://vnexpress.net" in rendered
    assert "example.com" not in rendered

    r = client.post("/api/activities/from-template", json={
        "template_id": "weather-morning",
        "inputs": {"city": "Đà Nẵng"},
        "require_approval": True,
        "enabled": True,
    })
    assert r.status_code == 200
    act = db.get_activity(r.json()["id"])
    assert "Đà Nẵng" in act["prompt"]
    assert act["conditions"].get("require_approval") is True


# ==================== 4. Short-Term Activity Memory ====================

def test_activity_short_term_memory_persists_across_runs_and_api(client, monkeypatch):
    pid = db.create_profile("Theo dõi")
    aid = db.create_activity(
        profile_id=pid,
        name="Theo dõi giá vé",
        prompt="Kiểm tra giá và ghi nhớ lại",
        tools=["remember_info", "recall_info"],
    )

    system_prompts_seen: list[str] = []

    # Run 1: LLM calls remember_info
    run1_resps = [
        LLMResponse(
            content="",
            tool_calls=[{"id": "c1", "name": "remember_info", "arguments": {"note": "Giá cũ: 1.500.000đ"}}],
            stop_reason="tool_use",
            input_tokens=10,
            output_tokens=10,
        ),
        LLMResponse(content="Đã nhớ giá 1.500.000đ", tool_calls=[], stop_reason="end_turn", input_tokens=10, output_tokens=5),
    ]
    # Run 2: LLM receives previous memory in system prompt AND calls recall_info
    run2_resps = [
        LLMResponse(
            content="",
            tool_calls=[{"id": "c2", "name": "recall_info", "arguments": {}}],
            stop_reason="tool_use",
            input_tokens=12,
            output_tokens=8,
        ),
        LLMResponse(content="Giá lần trước đúng là 1.500.000đ!", tool_calls=[], stop_reason="end_turn", input_tokens=12, output_tokens=8),
    ]
    queue = list(run1_resps + run2_resps)

    async def fake_chat(messages, tools=None, system=None, max_retries=None):
        system_prompts_seen.append(system or "")
        return queue.pop(0)

    fake_llm = AsyncMock()
    fake_llm.chat = fake_chat
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    r1 = client.post(f"/api/activities/{aid}/run")
    assert r1.json()["status"] == "success"

    mem_res = client.get(f"/api/activities/{aid}/memory")
    assert mem_res.status_code == 200
    assert "1.500.000đ" in mem_res.json()["memory"]["content"]

    r2 = client.post(f"/api/activities/{aid}/run")
    assert r2.json()["status"] == "success"
    # Run 2's system prompt automatically includes remembered note
    assert "1.500.000đ" in system_prompts_seen[-1]

    # Clear memory via API
    del_res = client.delete(f"/api/activities/{aid}/memory")
    assert del_res.status_code == 200
    assert db.get_activity_memory(aid) is None


# ==================== 5. One-Time Reminders & Multi-Hour Cron ====================

def test_one_time_vietnamese_reminders_and_auto_disable_after_firing(client, monkeypatch):
    # 1. Multi-hour daily cron + bare 'mỗi ngày'
    c_multi = parse_natural_cron("8h sáng và 20h tối mỗi ngày")
    assert c_multi["ok"] is True
    assert c_multi["cron"] == "0 8,20 * * *"

    c_daily = parse_natural_cron("mỗi ngày")
    assert c_daily["ok"] is True
    assert c_daily["cron"] == "0 8 * * *"

    # 2. One-time relative reminder ('sau 30 phút nữa')
    s_rel = parse_natural_schedule("sau 30 phút nữa")
    assert s_rel["ok"] is True
    assert s_rel["kind"] == "date"
    assert s_rel["trigger_config"]["type"] == "date"
    assert "run_date" in s_rel["trigger_config"]

    # API /api/cron/parse returns one-time trigger_config cleanly
    api_r = client.post("/api/cron/parse", json={"text": "sáng mai 8h30"})
    assert api_r.status_code == 200
    assert api_r.json()["ok"] is True
    assert api_r.json()["kind"] == "date"
    assert "08:30" in api_r.json()["trigger_config"]["run_date"]

    # 3. Scheduler _dispatch auto-disables one-time activity after firing once
    fake_llm = AsyncMock()
    fake_llm.chat = AsyncMock(return_value=LLMResponse(
        content="Nhắc nhở: Đã tới giờ tắt bếp!", tool_calls=[], stop_reason="end_turn", input_tokens=5, output_tokens=5
    ))
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    pid = db.create_profile("Nhắc việc")
    run_date = (datetime.now() + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S")
    aid = db.create_activity(
        profile_id=pid,
        name="Nhắc tắt bếp",
        prompt="Nhắc tôi tắt bếp ngay",
        trigger_type="schedule",
        trigger_config={"type": "date", "run_date": run_date},
        enabled=True,
    )
    assert sched_engine._build_trigger({"type": "date", "run_date": run_date}) is not None

    asyncio.run(sched_engine._dispatch(aid))
    after = db.get_activity(aid)
    assert after["enabled"] is False or after["enabled"] == 0, "One-time reminder must auto-disable after firing!"


# ==================== 6. Everyday Zero-Config Tools ====================

def test_everyday_tools_web_read_search_and_vietnamese_weather(monkeypatch):
    # 1. extract_readable_text + web_read_page strip scripts/styles and extract clean article text
    sample_html = """
    <html><head><title>Bản tin Công nghệ</title><style>.x{color:red}</style></head>
    <body><script>var secret=1;</script><nav>Menu</nav>
    <main><h1>AI giúp người dùng phổ thông</h1><p>Nội dung bài viết rất dễ hiểu.</p></main></body></html>
    """
    extracted = everyday.extract_readable_text(sample_html)
    assert extracted["title"] == "Bản tin Công nghệ"
    assert "AI giúp người dùng phổ thông" in extracted["content"]
    assert "var secret" not in extracted["content"]

    class _FakeStreamResp:
        is_success = True
        status_code = 200
        encoding = "utf-8"
        url = "https://example.org/bai-viet"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield sample_html.encode("utf-8")

    monkeypatch.setattr(
        "tools.net_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    monkeypatch.setattr("tools.everyday.httpx.AsyncClient.stream", lambda self, method, url, **kw: _FakeStreamResp())
    page_res = asyncio.run(everyday.web_read_page("https://example.org/bai-viet"))
    assert page_res["ok"] is True
    assert page_res["title"] == "Bản tin Công nghệ"
    assert "AI giúp người dùng phổ thông" in page_res["content"]

    # 2. web_search parses DuckDuckGo HTML results
    ddg_html = """
    <div class="result__body">
      <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fvnexpress.net%2Ftin-moi">Tin mới VnExpress</a>
      <a class="result__snippet">Tổng hợp tin tức nhanh nhất trong ngày tại Việt Nam.</a>
    </div>
    """
    mock_ddg_resp = MagicMock(status_code=200, text=ddg_html)
    monkeypatch.setattr("tools.everyday.httpx.AsyncClient.post", AsyncMock(return_value=mock_ddg_resp))

    search_res = asyncio.run(everyday.web_search("tin tức hôm nay", limit=3))
    assert search_res["ok"] is True
    assert len(search_res["results"]) == 1
    assert search_res["results"][0]["url"] == "https://vnexpress.net/tin-moi"
    assert "VnExpress" in search_res["results"][0]["title"]

    # 3. weather_forecast uses built-in Vietnamese city coordinates & formats readable forecast
    meteo_json = {
        "current": {"temperature_2m": 27.5, "apparent_temperature": 30.1, "relative_humidity_2m": 74, "weather_code": 61, "wind_speed_10m": 11.2},
        "daily": {
            "temperature_2m_max": [29.0],
            "temperature_2m_min": [22.0],
            "precipitation_probability_max": [80],
        },
    }
    mock_weather_resp = MagicMock(status_code=200)
    mock_weather_resp.json.return_value = meteo_json
    monkeypatch.setattr("tools.everyday.httpx.AsyncClient.get", AsyncMock(return_value=mock_weather_resp))

    w_res = asyncio.run(everyday.weather_forecast("Hà Nội"))
    assert w_res["ok"] is True
    assert "Hà Nội" in w_res["location"]
    assert "27.5°C" in w_res["summary_vi"]
    assert "mưa nhỏ" in w_res["summary_vi"].lower()


# ==================== 7. Safe Dry-Run & Human-in-the-loop Approvals ====================

def test_safe_dry_run_simulates_side_effect_tools_without_writing_or_sending(client, monkeypatch):
    storage_dir = Path(config.database_path).resolve().parent
    calls = [
        LLMResponse(
            content="",
            tool_calls=[{
                "id": "call_w1",
                "name": "write_file",
                "arguments": {"path": "should-not-exist.md", "content": "Bản nháp thử nghiệm"},
            }],
            stop_reason="tool_use",
            input_tokens=10,
            output_tokens=10,
        ),
        LLMResponse(
            content="Đã chạy thử an toàn thành công!",
            tool_calls=[],
            stop_reason="end_turn",
            input_tokens=10,
            output_tokens=6,
        ),
    ]
    fake_llm = AsyncMock()
    fake_llm.chat = AsyncMock(side_effect=calls)
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    res = client.post("/api/activities/dry-run", json={
        "name": "Thử nghiệm ghi file",
        "prompt": "Ghi bản nháp ra file",
        "tools": ["write_file"],
        "safe_mode": True,
    })
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["safe_mode"] is True
    assert len(body["simulated_previews"]) == 1
    assert "Bản nháp thử nghiệm" in body["simulated_previews"][0]
    assert body["actions"][0]["simulated"] is True
    # File MUST NOT exist on disk!
    assert not (storage_dir / "should-not-exist.md").exists()


def test_human_in_the_loop_approval_queue_edit_approve_and_reject(client, monkeypatch):
    conn_db.create_connector("telegram", "Telegram Cá nhân", {"bot_token": "123:ABC", "default_chat_id": "556677"})
    conn_loader.register_all()

    sent_texts: list[str] = []

    def fake_tg_post(url, json=None, timeout=15):
        sent_texts.append((json or {}).get("text", ""))
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"ok": True, "result": {"message_id": 101}}
        return resp

    monkeypatch.setattr("tools.connectors.messaging.httpx.post", fake_tg_post)

    pid = db.create_profile("Cần duyệt")
    aid = db.create_activity(
        profile_id=pid,
        name="Gửi tin Telegram cần duyệt",
        prompt="Soạn lời chúc buổi sáng gửi qua Telegram",
        tools=["telegram_send_message"],
        conditions={"require_approval": True},
    )

    def make_llm_calls():
        return [
            LLMResponse(
                content="",
                tool_calls=[{
                    "id": "call_ap1",
                    "name": "telegram_send_message",
                    "arguments": {"text": "Nội dung gốc do AI viết"},
                }],
                stop_reason="tool_use",
                input_tokens=10,
                output_tokens=10,
            ),
            LLMResponse(
                content="Đã xếp bản nháp vào hàng chờ bạn duyệt.",
                tool_calls=[],
                stop_reason="end_turn",
                input_tokens=10,
                output_tokens=6,
            ),
        ]

    fake_llm = AsyncMock()
    fake_llm.chat = AsyncMock(side_effect=make_llm_calls())
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    # Run 1 -> queues pending approval without sending Telegram yet
    run_r = client.post(f"/api/activities/{aid}/run")
    assert run_r.status_code == 200
    assert len(run_r.json()["queued_approvals"]) == 1
    assert sent_texts == []

    pending = client.get("/api/approvals").json()["items"]
    assert len(pending) == 1
    ap_id = pending[0]["id"]

    # User edits draft text before approving!
    app_r = client.post(f"/api/approvals/{ap_id}/approve", json={
        "override_text": "Nội dung đã được người dùng chỉnh sửa rồi mới gửi!"
    })
    assert app_r.status_code == 200
    assert app_r.json()["ok"] is True
    assert sent_texts == ["Nội dung đã được người dùng chỉnh sửa rồi mới gửi!"]

    # Run 2 -> test Reject flow
    fake_llm.chat = AsyncMock(side_effect=make_llm_calls())
    client.post(f"/api/activities/{aid}/run")
    pending2 = client.get("/api/approvals").json()["items"]
    ap_id2 = pending2[0]["id"]

    rej_r = client.post(f"/api/approvals/{ap_id2}/reject")
    assert rej_r.status_code == 200
    assert rej_r.json()["ok"] is True
    assert client.get("/api/approvals").json()["items"] == []
    assert len(sent_texts) == 1


# ==================== 8. Quick Connectors, 2-Way Telegram, Doctor, Vacation & Backup ====================

def test_quick_email_wizard_and_telegram_chat_id_autodetect(client, monkeypatch):
    # 1. Quick Email creates both IMAP & SMTP connectors with cleaned App Password
    r_mail = client.post("/api/connectors/quick-email", json={
        "provider": "gmail",
        "username": "nguoimoi@gmail.com",
        "password": "abcd efgh ijkl mnop",
        "enable_imap": True,
        "enable_smtp": True,
    })
    assert r_mail.status_code == 200
    assert r_mail.json()["ok"] is True
    imap_list = conn_db.list_by_type("imap")
    smtp_list = conn_db.list_by_type("smtp")
    assert len(imap_list) == 1 and len(smtp_list) == 1
    assert imap_list[0]["credentials"]["password"] == "abcdefghijklmnop"
    assert smtp_list[0]["credentials"]["host"] == "smtp.gmail.com"

    # 2. Telegram detect-chat finds chat_id from getUpdates without @userinfobot
    def fake_tg_get(url, **kw):
        resp = MagicMock(status_code=200)
        if "getMe" in url:
            resp.json.return_value = {"ok": True, "result": {"username": "tempo_helper_bot"}}
        else:
            resp.json.return_value = {
                "ok": True,
                "result": [{"message": {"chat": {"id": 55667788, "first_name": "Minh", "username": "minh_vn"}, "text": "Xin chào"}}],
            }
        return resp

    monkeypatch.setattr("tools.connectors.messaging.httpx.get", fake_tg_get)
    monkeypatch.setattr("tools.connectors.messaging.httpx.post", lambda *a, **kw: MagicMock(status_code=200))

    r_tg = client.post("/api/connectors/telegram/detect-chat", json={"bot_token": "123456:ABCDEF", "send_greeting": False})
    assert r_tg.status_code == 200
    assert r_tg.json()["ok"] is True
    assert r_tg.json()["chat_id"] == "55667788"


def test_two_way_telegram_assistant_commands_and_security(client, monkeypatch):
    allowed = "55667788"

    # 0. S2: Enabling 2-way without Telegram default_chat_id MUST fail with HTTP 400
    cid = conn_db.create_connector("telegram", "Bot thiếu Chat ID", {"bot_token": "123:ABC", "default_chat_id": ""})
    r_bad = client.post("/api/connectors/telegram/two-way", json={"enabled": True})
    assert r_bad.status_code == 400
    assert "Chat ID" in r_bad.json()["detail"]

    # Once default_chat_id is set, enabling succeeds
    conn_db.update_connector(cid, credentials={"bot_token": "123:ABC", "default_chat_id": allowed})
    r_ok = client.post("/api/connectors/telegram/two-way", json={"enabled": True})
    assert r_ok.status_code == 200 and r_ok.json()["enabled"] is True
    client.post("/api/connectors/telegram/two-way", json={"enabled": False})

    # 1. Unauthorized chat_id MUST be ignored
    unauth = asyncio.run(telegram_bot.handle_telegram_message("/list", chat_id="99999999", allowed_chat_id=allowed))
    assert unauth is None

    # 2. /help includes /enable and /disable
    help_txt = asyncio.run(telegram_bot.handle_telegram_message("/help", chat_id=allowed, allowed_chat_id=allowed))
    assert "/list" in help_txt and "/approve" in help_txt and "/enable" in help_txt

    # 3. S1: Natural sentence creates a PAUSED draft activity (enabled=False) until user confirms
    monkeypatch.setattr("agent.telegram_bot.propose_activity", AsyncMock(return_value={
        "ok": True,
        "name": "Nhắc uống nước 15h",
        "description": "Nhắc sức khoẻ",
        "prompt": "Nhắc tôi uống 1 cốc nước lọc",
        "trigger_type": "schedule",
        "trigger_config": {"type": "cron", "minute": "0", "hour": "15", "day": "*", "month": "*", "day_of_week": "*"},
        "schedule_vi": "15:00 mỗi ngày",
        "tools": [],
        "tool_labels": [],
    }))
    created_reply = asyncio.run(telegram_bot.handle_telegram_message(
        "Mỗi 15h chiều nhắc tôi uống nước", chat_id=allowed, allowed_chat_id=allowed
    ))
    assert "bản nháp" in created_reply.lower() and "/enable" in created_reply
    acts = db.list_activities()
    assert len(acts) == 1
    aid = acts[0]["id"]
    assert acts[0]["enabled"] is False or acts[0]["enabled"] == 0, "S1: NL-created Telegram activity must start paused"

    # 3b. /enable and /disable toggle safely
    en_reply = asyncio.run(telegram_bot.handle_telegram_message(f"/enable {aid}", chat_id=allowed, allowed_chat_id=allowed))
    assert "Đã bật" in en_reply and bool(db.get_activity(aid)["enabled"]) is True
    dis_reply = asyncio.run(telegram_bot.handle_telegram_message(f"/disable {aid}", chat_id=allowed, allowed_chat_id=allowed))
    assert "Đã tạm tắt" in dis_reply and bool(db.get_activity(aid)["enabled"]) is False

    # 4. /list shows the activity
    list_reply = asyncio.run(telegram_bot.handle_telegram_message("/list", chat_id=allowed, allowed_chat_id=allowed))
    assert f"#{aid}" in list_reply and "Nhắc uống nước 15h" in list_reply

    # 5. /run <id> runs the activity and replies with output
    fake_llm = AsyncMock()
    fake_llm.chat = AsyncMock(return_value=LLMResponse(
        content="Uống 1 ly nước ấm ngay bạn nhé!", tool_calls=[], stop_reason="end_turn", input_tokens=5, output_tokens=5
    ))
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)
    run_reply = asyncio.run(telegram_bot.handle_telegram_message(f"/run {aid}", chat_id=allowed, allowed_chat_id=allowed))
    assert "Uống 1 ly nước ấm" in run_reply

    # 6. R1: Poller emits exactly 1 in-app error notification after 3 consecutive failures + backs off
    poller = telegram_bot.TelegramBotPoller()
    b1 = poller._record_poll_error("HTTP 401 Unauthorized")
    b2 = poller._record_poll_error("HTTP 401 Unauthorized")
    assert b2 > b1
    assert not any(n["source"] == "telegram" for n in db.list_notifications())
    b3 = poller._record_poll_error("HTTP 401 Unauthorized")
    assert b3 >= b2
    tg_notifs = [n for n in db.list_notifications() if n["source"] == "telegram"]
    assert len(tg_notifs) == 1
    # 4th consecutive failure does not spam duplicate notifications
    poller._record_poll_error("HTTP 401 Unauthorized")
    assert len([n for n in db.list_notifications() if n["source"] == "telegram"]) == 1
    poller._record_poll_success()
    assert poller._consecutive_errors == 0


def test_ai_error_doctor_diagnoses_missing_key_missing_tools_and_timeout(client):
    pid = db.create_profile("Chẩn đoán")

    # Case A: Missing API Key / 401
    a1 = db.create_activity(profile_id=pid, name="Việc thiếu Key", prompt="Chào buổi sáng")
    e1 = db.create_execution(a1)
    db.finish_execution(e1, "failed", error=json.dumps({"user": "Chưa cấu hình API key", "raw": "Missing LLM_API_KEY"}))
    d1 = client.post(f"/api/executions/{e1}/diagnose").json()
    assert d1["ok"] is True
    assert d1["action_url"] == "/setup"

    # Case B: Prompt asks for weather forecast, but tools=[] -> suggests 1-click tool patch!
    a2 = db.create_activity(profile_id=pid, name="Quên bật tool thời tiết", prompt="Xem dự báo thời tiết Hà Nội hôm nay", tools=[])
    e2 = db.create_execution(a2)
    db.finish_execution(e2, "failed", error="Không lấy được dữ liệu")
    d2 = client.post(f"/api/executions/{e2}/diagnose").json()
    assert d2["ok"] is True
    assert d2["suggested_patch"] is not None
    assert "weather_forecast" in d2["suggested_patch"]["tools"]

    # Case C: Timeout -> suggests increasing timeout_seconds
    a3 = db.create_activity(profile_id=pid, name="Việc chạy lâu", prompt="Tóm tắt văn bản", timeout_seconds=180)
    e3 = db.create_execution(a3)
    db.finish_execution(e3, "timeout", error="Tác vụ chạy quá thời gian")
    d3 = client.post(f"/api/executions/{e3}/diagnose").json()
    assert d3["ok"] is True
    assert d3["suggested_patch"]["timeout_seconds"] > 180


def test_vacation_mode_duplicate_notifications_models_prune_and_backup_restore(client, monkeypatch):
    # 1. Vacation Mode pauses scheduled _dispatch, then auto-resumes when expired
    r_vac = client.post("/api/vacation", json={"paused": True, "hours": 4})
    assert r_vac.status_code == 200
    assert r_vac.json()["paused"] is True

    pid = db.create_profile("Cá nhân")
    aid = db.create_activity(
        profile_id=pid,
        name="Việc định kỳ",
        prompt="Ping",
        conditions={"require_approval": True},
        enabled=True,
    )
    # While paused, _dispatch must skip without creating any execution row!
    asyncio.run(sched_engine._dispatch(aid))
    assert db.list_executions(activity_id=aid) == []

    # Set expiry in the past -> auto-resumes!
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db.set_settings({"PAUSE_ALL_ACTIVE": "1", "PAUSE_ALL_UNTIL": past_iso})
    assert sched_engine.get_vacation_state()["paused"] is False

    # 2. Duplicate activity creates a safe disabled copy
    dup_r = client.post(f"/api/activities/{aid}/duplicate")
    assert dup_r.status_code == 200
    dup_act = db.get_activity(dup_r.json()["id"])
    assert "(Bản sao)" in dup_act["name"]
    assert dup_act["enabled"] is False or dup_act["enabled"] == 0

    # 3. Notifications read API
    db.create_notification("Thử chuông", "Nội dung chuông", level="info")
    assert client.get("/api/notifications").json()["unread_count"] >= 1
    client.post("/api/notifications/read")
    assert client.get("/api/notifications").json()["unread_count"] == 0

    # 4. Live Model Fetcher (/api/settings/models)
    fake_models_resp = MagicMock(status_code=200)
    fake_models_resp.json.return_value = {"data": [{"id": "models/gemini-2.5-flash"}, {"id": "gemini-2.5-pro"}]}
    monkeypatch.setattr(
        "tools.net_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("142.250.190.42", 0))],
    )
    monkeypatch.setattr("httpx.AsyncClient.get", AsyncMock(return_value=fake_models_resp))
    m_res = client.post("/api/settings/models", json={
        "LLM_API_BASE": "https://generativelanguage.googleapis.com/v1beta/openai",
        "LLM_API_KEY": "AIza-fake",
    })
    assert m_res.status_code == 200
    assert "gemini-2.5-flash" in m_res.json()["models"]

    # 5. Backup Export & Restore (round-trip preserving require_approval)
    export_r = client.get("/api/backup/export")
    assert export_r.status_code == 200
    backup_payload = export_r.json()
    assert len(backup_payload["activities"]) == 2

    # Wipe activities and restore from backup
    for a in db.list_activities():
        db.delete_activity(a["id"])
    assert db.list_activities() == []

    imp_r = client.post("/api/backup/import", json=backup_payload)
    assert imp_r.status_code == 200
    assert imp_r.json()["ok"] is True
    restored_acts = db.list_activities()
    assert len(restored_acts) == 2
    assert any(a["conditions"].get("require_approval") is True for a in restored_acts)

    # 6. Prune old executions endpoint
    e_old = db.create_execution(restored_acts[0]["id"])
    db.finish_execution(e_old, "success", output="ok")
    prune_r = client.post("/api/executions/prune", json={"keep_last": 0})
    assert prune_r.status_code == 200
    assert prune_r.json()["ok"] is True
    assert db.list_executions() == []


# ==================== 9. Full Web UI Render & JavaScript Syntax Verification ====================

def test_every_web_page_renders_200_and_all_inline_and_static_js_pass_node_syntax_check(client, tmp_path):
    """Render every HTML route with rich data and run `node --check` on app.js + every <script> block."""
    repo_root = Path(__file__).resolve().parent.parent

    # 1. Static app.js syntax check + Phosphor bold icon weight + favicon regression check
    proc_app = subprocess.run(["node", "--check", str(repo_root / "web" / "static" / "app.js")], capture_output=True, text=True)
    assert proc_app.returncode == 0, f"app.js syntax error: {proc_app.stderr}"
    assert client.get("/static/vendor/ph-bold.css").status_code == 200
    assert client.get("/static/vendor/Phosphor-Bold.woff2").status_code == 200
    assert client.get("/favicon.ico").status_code == 200

    # 2. Populate rich state so conditional template branches (approvals, errors, latest_results, files, connectors) render
    storage_dir = Path(config.database_path).resolve().parent
    (storage_dir / "tom-tat.md").write_text("# Xin chào\nNội dung tệp mẫu", encoding="utf-8")

    pid = db.create_profile("Gia đình & Cá nhân")
    aid = db.create_activity(
        profile_id=pid,
        name="Điểm tin & Thời tiết sáng",
        prompt="Xem thời tiết Hà Nội và tin mới",
        trigger_type="schedule",
        trigger_config={"type": "cron", "minute": "0", "hour": "7", "day": "*", "month": "*", "day_of_week": "*"},
        tools=["weather_forecast", "rss_fetch"],
        conditions={"require_approval": True},
        enabled=True,
    )
    db.set_activity_memory(aid, "Nhiệt độ hôm qua: 26°C")
    eid_ok = db.create_execution(aid)
    db.log_action(eid_ok, "weather_forecast", {"location": "Hà Nội"}, {"ok": True}, 120)
    db.finish_execution(eid_ok, "success", output="**Hà Nội**: Trời nắng đẹp 27°C")

    eid_err = db.create_execution(aid)
    db.finish_execution(eid_err, "failed", error=json.dumps({"user": "Chưa cấu hình khóa AI", "raw": "401 Unauthorized"}))

    db.create_pending_approval(
        activity_id=aid,
        execution_id=eid_ok,
        tool_name="telegram_send_message",
        arguments={"text": "Chào buổi sáng! Hôm nay Hà Nội 27°C."},
        preview_text="Telegram → Mặc định: Chào buổi sáng! Hôm nay Hà Nội 27°C.",
    )
    db.create_notification("Có bản nháp mới chờ duyệt", "Điểm tin & Thời tiết sáng", level="info", activity_id=aid)
    conn_db.create_connector("telegram", "Telegram Cá nhân", {"bot_token": "123456:ABCDEF", "default_chat_id": "112233"})
    conn_db.create_connector("notion", "Notion Cá nhân", {"integration_token": "secret_123456", "default_parent_page_id": ""})

    pages = [
        "/",
        "/inbox",
        "/activities",
        f"/activities/{aid}",
        "/executions",
        "/executions?status=error",
        "/executions?status=success",
        "/templates",
        "/connectors",
        "/profiles",
        "/machines",
        "/setup",
    ]

    from html.parser import HTMLParser

    class _AlpineAttrCollector(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.exprs: list[tuple[str, str]] = []
            self.stmts: list[tuple[str, str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            for k, v in attrs:
                if not k or not v or not v.strip():
                    continue
                val = v.strip()
                if k in ("x-data", "x-show", "x-text", "x-html") or k.startswith(":"):
                    self.exprs.append((f"<{tag} {k}>", val))
                elif k in ("x-init",) or k.startswith("@") or k.startswith("x-on:"):
                    self.stmts.append((f"<{tag} {k}>", val))

    script_re = re.compile(r"<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)
    checked_scripts = 0
    alpine_lines: list[str] = []

    for idx, url in enumerate(pages):
        resp = client.get(url)
        assert resp.status_code == 200, f"GET {url} failed with {resp.status_code}"
        html = resp.text

        # Ensure no unrendered Jinja error tracebacks
        assert "Traceback (most recent call last)" not in html

        # Extract every inline <script> block and verify valid JSON or JS syntax
        for s_idx, (attrs, script_body) in enumerate(script_re.findall(html)):
            code = script_body.strip()
            if not code:
                continue
            if "application/json" in (attrs or "").lower():
                json.loads(code)
            else:
                js_file = tmp_path / f"inline_{idx}_{s_idx}.js"
                js_file.write_text(code, encoding="utf-8")
                proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
                assert proc.returncode == 0, f"Inline JS syntax error on {url} (script #{s_idx}):\n{proc.stderr}\nCode:\n{code}"
            checked_scripts += 1

        collector = _AlpineAttrCollector()
        collector.feed(html)
        for label, expr in collector.exprs:
            alpine_lines.append(f"/* {url} {label} */ (async function(){{ return (\n{expr}\n); }});")
        for label, stmt in collector.stmts:
            alpine_lines.append(f"/* {url} {label} */ (async function(){{\n{stmt}\n}});")

    assert checked_scripts >= 10
    assert len(alpine_lines) >= 100
    alpine_js = tmp_path / "all_alpine_directives.js"
    alpine_js.write_text("\n".join(alpine_lines), encoding="utf-8")
    proc_alp = subprocess.run(["node", "--check", str(alpine_js)], capture_output=True, text=True)
    assert proc_alp.returncode == 0, f"Malformed Alpine HTML directive found:\n{proc_alp.stderr}"


# ==================== 10. Post-Review Hardening & Regression Tests ====================

def test_w1_llm_health_auto_clears_on_live_success_and_config_change(client, monkeypatch):
    """W1: Stale red AI health banner must immediately clear on live LLM success or settings change."""
    from agent import health

    # 1. Start with missing key -> health check caches error
    monkeypatch.setattr(config, "llm_api_key", "")
    r1 = client.get("/api/health/llm")
    assert r1.status_code == 200 and r1.json()["ok"] is False

    # 2. Live LLM call succeeds -> mark_llm_ok() clears error immediately without needing ?refresh=1
    monkeypatch.setattr(config, "llm_api_key", "sk-live-working")
    health.mark_llm_ok(200)
    r2 = client.get("/api/health/llm")
    assert r2.status_code == 200 and r2.json()["ok"] is True

    # 3. Changing key invalidates old cached state automatically via config fingerprint
    monkeypatch.setattr(config, "llm_api_key", "")
    r3 = client.get("/api/health/llm")
    assert r3.status_code == 200 and r3.json()["ok"] is False


def test_w2_w3_one_prompt_warns_missing_connectors_and_prefers_local_notes_without_notion(client, monkeypatch):
    """W2 & W3: Generic 'lưu vào ghi chú' swaps unconfigured Notion -> write_file;
    explicit/unconnected connector tools surface amber warnings + ready=False."""
    from agent.activity_wizard import propose_activity

    monkeypatch.setattr(config, "llm_api_key", "sk-fake")

    # Case W3: User says "lưu vào ghi chú" (does NOT say Notion) & Notion is NOT connected,
    # even if LLM wrongly returns notion_create_page -> auto-swap to local write_file!
    class _FakeLLMGenericNote:
        async def chat(self, **kw):
            return LLMResponse(
                content=json.dumps({
                    "name": "Tóm tắt tin VnExpress",
                    "description": "Đọc tin và lưu vào ghi chú",
                    "prompt": "Dùng rss_fetch đọc VnExpress rồi gọi notion_create_page để tạo trang Notion.",
                    "schedule_hint": "7h mỗi ngày",
                    "tools": ["rss_fetch", "notion_create_page"],
                }),
                tool_calls=[],
                stop_reason="end_turn",
            )

    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLMGenericNote())
    res_generic = asyncio.run(propose_activity("Mỗi sáng 7h tóm tắt 5 tin mới nhất từ RSS VnExpress và lưu vào ghi chú"))
    assert res_generic["ok"] is True
    assert "write_file" in res_generic["tools"]
    assert "notion_create_page" not in res_generic["tools"]
    assert "write_file" in res_generic["prompt"]
    assert res_generic["missing_connectors"] == []
    assert all(item["ready"] is True for item in res_generic["tool_items"])

    # Case W2: User explicitly requests Notion (still NOT connected) -> keeps tool, flags ready=False + warning!
    class _FakeLLMExplicitNotion:
        async def chat(self, **kw):
            return LLMResponse(
                content=json.dumps({
                    "name": "Ghi tin lên Notion",
                    "description": "Tạo trang Notion mới",
                    "prompt": "Đọc tin RSS rồi gọi notion_create_page.",
                    "schedule_hint": "7h mỗi ngày",
                    "tools": ["rss_fetch", "notion_create_page"],
                }),
                tool_calls=[],
                stop_reason="end_turn",
            )

    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLMExplicitNotion())
    res_notion = asyncio.run(propose_activity("Mỗi sáng 7h tóm tắt tin VnExpress lưu lên Notion"))
    assert "notion_create_page" in res_notion["tools"]
    assert "Notion" in res_notion["missing_connectors"]
    assert any("Notion" in w for w in res_notion["warnings"])
    notion_item = next(it for it in res_notion["tool_items"] if it["name"] == "notion_create_page")
    assert notion_item["ready"] is False
    assert notion_item["missing_connector"] == "Notion"


def test_r2_r3_h1_memory_clamp_and_date_to_cron_scheduler_lifecycle(client, monkeypatch):
    """R2: Memory injected into LLM prompt is hard-clamped even if DB holds oversized text.
    R3: One-time DateTrigger fires -> auto-disables -> PATCH to cron + enable -> scheduler arms cron job.
    H1: _APPROVAL_GATED_TOOLS is exact subset of _SIDE_EFFECT_TOOLS."""
    from agent import runner

    # H1 check
    assert runner._APPROVAL_GATED_TOOLS == runner._SIDE_EFFECT_TOOLS - {"write_file"}

    # R2 check: insert oversized memory (8000 chars) directly into DB and verify runner clamps it
    pid = db.create_profile("Kiểm thử R2/R3")
    aid = db.create_activity(profile_id=pid, name="Việc bộ nhớ lớn", prompt="Xin chào")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO activity_memory (activity_id, content, updated_at) VALUES (?, ?, datetime('now'))",
            (aid, "X" * 8000),
        )

    captured_system: list[str] = []

    async def fake_chat(messages, tools=None, system=None, max_retries=None):
        captured_system.append(system or "")
        return LLMResponse(content="OK", tool_calls=[], stop_reason="end_turn", input_tokens=5, output_tokens=5)

    fake_llm = AsyncMock()
    fake_llm.chat = fake_chat
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    res = client.post(f"/api/activities/{aid}/run")
    assert res.status_code == 200 and res.json()["status"] == "success"
    assert len(captured_system[0]) < 4500
    assert "đã rút gọn" in captured_system[0]

    # R3 check: One-time DateTrigger -> fires -> auto-disabled -> PATCH to cron & re-enable -> scheduler picks it up
    run_date = (datetime.now() + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S")
    one_time_id = db.create_activity(
        profile_id=pid,
        name="Nhắc họp 1 lần rồi đổi sang định kỳ",
        prompt="Nhắc họp",
        trigger_type="schedule",
        trigger_config={"type": "date", "run_date": run_date},
        enabled=True,
    )

    async def _run_lifecycle():
        sched = sched_engine.AgentScheduler(reload_interval=3600)
        sched.start()
        try:
            assert one_time_id in sched.job_map
            await sched_engine._dispatch(one_time_id)
            assert bool(db.get_activity(one_time_id)["enabled"]) is False
            assert one_time_id not in sched.job_map

            # Now user edits activity via PATCH to recurring cron and re-enables it
            patch_r = client.patch(f"/api/activities/{one_time_id}", json={
                "enabled": True,
                "trigger_type": "schedule",
                "trigger_config": {"type": "cron", "minute": "0", "hour": "9", "day": "*", "month": "*", "day_of_week": "*"},
            })
            assert patch_r.status_code == 200
            assert one_time_id in sched.job_map
            job = sched.scheduler.get_job(f"activity_{one_time_id}")
            assert job is not None
            assert job.trigger.__class__.__name__ == "CronTrigger"
        finally:
            sched.shutdown()

    asyncio.run(_run_lifecycle())


def test_s3_s4_web_read_page_cache_rate_limit_and_brave_search_tier(monkeypatch):
    """S4: web_read_page caches URLs for 10 min and rate-limits rapid distinct URLs on same host.
    S3: web_search prefers Brave Search API when BRAVE_SEARCH_API_KEY is set."""
    fetch_count = 0

    class _CountingStreamResp:
        is_success = True
        status_code = 200
        encoding = "utf-8"
        url = "https://example.org/tin-1"

        async def __aenter__(self):
            nonlocal fetch_count
            fetch_count += 1
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield b"<html><head><title>Tin 1</title></head><body><p>Noi dung tin 1</p></body></html>"

    monkeypatch.setattr(
        "tools.net_guard.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    monkeypatch.setattr("tools.everyday.httpx.AsyncClient.stream", lambda self, method, url, **kw: _CountingStreamResp())

    # 1st read hits network; 2nd read of same URL hits cache (fetch_count stays 1)
    r1 = asyncio.run(everyday.web_read_page("https://example.org/tin-1"))
    assert r1["ok"] is True and r1["cached"] is False
    r2 = asyncio.run(everyday.web_read_page("https://example.org/tin-1"))
    assert r2["ok"] is True and r2["cached"] is True
    assert fetch_count == 1

    # Immediate read of a DIFFERENT URL on the SAME host triggers gentle cooldown
    r3 = asyncio.run(everyday.web_read_page("https://example.org/tin-2"))
    assert r3["ok"] is False and r3.get("rate_limited") is True

    # S3: Brave Search API tier when BRAVE_SEARCH_API_KEY is configured
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "BSA-test-token")
    brave_resp = MagicMock(status_code=200)
    brave_resp.json.return_value = {
        "web": {"results": [{"title": "Giá vàng SJC", "url": "https://sjc.com.vn", "description": "Cập nhật giá vàng hôm nay"}]}
    }
    monkeypatch.setattr("tools.everyday.httpx.AsyncClient.get", AsyncMock(return_value=brave_resp))
    sr = asyncio.run(everyday.web_search("giá vàng hôm nay", limit=3))
    assert sr["ok"] is True and sr["source"] == "brave"
    assert sr["results"][0]["title"] == "Giá vàng SJC"


