"""Tests for one-prompt mode (agent/activity_wizard.py + /api/activities/propose
+ /api/activities/from-prompt). Stubs the LLM so these run offline."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from api.main import app
from core import db
from core.config import config


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_path))
    monkeypatch.setattr(config, "app_password", "")
    monkeypatch.setattr(config, "fernet_key", "")
    monkeypatch.setattr(config, "llm_api_key", "")  # => LLM not ready, heuristic path
    db.init_db()
    with TestClient(app) as c:
        yield c


def _run(coro):
    return asyncio.run(coro)


def test_propose_rejects_empty_text():
    from agent.activity_wizard import propose_activity
    res = _run(propose_activity(""))
    assert res["ok"] is False
    assert "nhập" in res["error"].lower()


def test_propose_heuristic_fallback_when_no_llm_key(client):
    """With no LLM key configured, propose must still return a usable proposal
    (name from the sentence, tools from heuristic, trigger_type derived from
    natural_cron). Confidence is 'low'."""
    from agent.activity_wizard import propose_activity
    res = _run(propose_activity("Mỗi 15 phút ghi vào nhật ký trạng thái https://example.com"))
    assert res["ok"] is True
    assert res["source"] == "heuristic"
    assert res["confidence"] == "low"
    assert res["name"]  # some name was synthesised
    # natural_cron should parse "mỗi 15 phút" into a schedule
    assert res["trigger_type"] == "schedule"
    assert res["trigger_config"]["type"] == "cron"
    assert res["trigger_config"]["minute"] == "*/15"
    # Heuristic should pick http_get + log_message from the "ghi" / URL cues
    assert "http_get" in res["tools"] or "log_message" in res["tools"]


def test_propose_uses_llm_when_available(client, monkeypatch):
    """When the LLM returns a well-formed JSON blob, every field flows through
    unchanged except tools (which are filtered against the registry)."""
    from agent import tools as tool_registry

    class _FakeResp:
        content = """{
          "name": "Tin tức sáng",
          "description": "Tóm tắt tin VnExpress mỗi 7h sáng",
          "prompt": "Dùng rss_fetch đọc https://vnexpress.net/rss, tóm tắt 3 tin đầu, gửi qua Telegram.",
          "schedule_hint": "7h mỗi ngày",
          "tools": ["rss_fetch", "log_message", "bogus_tool_name"]
        }"""

    class _FakeLLM:
        async def chat(self, **kw):
            return _FakeResp()

    monkeypatch.setattr(config, "llm_api_key", "fake-key-for-test")
    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLM())
    tool_registry.load_builtin_tools()

    from agent.activity_wizard import propose_activity
    res = _run(propose_activity("Mỗi sáng 7h tóm tắt tin VnExpress"))
    assert res["ok"] is True
    assert res["source"] == "llm"
    assert res["name"] == "Tin tức sáng"
    assert "rss_fetch" in res["tools"]
    assert "bogus_tool_name" not in res["tools"]  # unknown tool stripped
    assert res["trigger_type"] == "schedule"
    assert res["trigger_config"]["hour"] == "7"


def test_propose_manual_when_no_schedule_hint(client, monkeypatch):
    """Empty schedule_hint from the LLM must produce trigger_type=manual."""
    class _FakeResp:
        content = ('{"name":"X","description":"Y","prompt":"Z",'
                   '"schedule_hint":"","tools":[]}')

    class _FakeLLM:
        async def chat(self, **kw):
            return _FakeResp()

    monkeypatch.setattr(config, "llm_api_key", "fake-key")
    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLM())

    from agent.activity_wizard import propose_activity
    res = _run(propose_activity("Khi tôi bấm nút, kiểm tra ngẫu nhiên"))
    assert res["trigger_type"] == "manual"
    assert res["trigger_config"] is None
    assert res["schedule_vi"] == ""


def test_propose_warns_on_unparseable_schedule(client, monkeypatch):
    class _FakeResp:
        content = ('{"name":"X","description":"Y","prompt":"Z",'
                   '"schedule_hint":"gobbledygook thời điểm tào lao","tools":[]}')

    class _FakeLLM:
        async def chat(self, **kw):
            return _FakeResp()

    monkeypatch.setattr(config, "llm_api_key", "fake-key")
    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLM())

    from agent.activity_wizard import propose_activity
    res = _run(propose_activity("..."))
    # Falls back to manual with a warning explaining why.
    assert res["trigger_type"] == "manual"
    assert any("không hiểu lịch" in w.lower() for w in res["warnings"])


def test_api_propose_endpoint(client):
    r = client.post("/api/activities/propose", json={"text": "Mỗi giờ ghi file log"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["trigger_type"] == "schedule"


def test_api_from_prompt_creates_activity_and_default_profile(client, monkeypatch):
    """One-shot create: no profile exists, the endpoint must auto-create
    'Mặc định' and attach the new activity to it."""
    # Keep LLM out of the loop so the test is deterministic and offline.
    r = client.post("/api/activities/from-prompt",
                    json={"text": "Mỗi 30 phút gọi https://example.com"})
    assert r.status_code == 200, r.text
    created = r.json()
    assert created["id"]
    assert created["profile_id"]
    # A profile named "Mặc định" (or whatever existed) must now exist
    profiles = {p["name"] for p in db.list_profiles()}
    assert len(profiles) >= 1


# ---- v0.7.0 prompt-coaching coverage ----------------------------------------

def test_propose_surfaces_clarification_questions_on_vague_input(client):
    """A low-confidence proposal with a vague sentence (no action/destination)
    must carry clarification questions for the UI to show."""
    from agent.activity_wizard import propose_activity
    # No LLM in this fixture → confidence is forced to 'low', and the sentence
    # is deliberately missing an action verb and a destination.
    res = _run(propose_activity("mỗi sáng 7h30 buổi họp quan trọng của tôi"))
    assert res["ok"] is True
    assert res["confidence"] == "low"
    assert res["needs_clarification"] is True
    assert len(res["clarification_questions"]) >= 1
    assert all("ask" in q and "chips" in q for q in res["clarification_questions"])


def test_propose_skips_clarification_when_high_confidence(client, monkeypatch):
    """When the LLM gives us a complete, clean proposal, don't nag the user
    with clarification cards."""
    class _FakeResp:
        content = ('{"name":"Tin sáng","description":"Tóm tắt","prompt":"Dùng rss_fetch để lấy, tóm tắt, ghi vào file.",'
                   '"schedule_hint":"7h mỗi ngày","tools":["rss_fetch"]}')

    class _FakeLLM:
        async def chat(self, **kw):
            return _FakeResp()

    monkeypatch.setattr(config, "llm_api_key", "fake-key")
    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLM())

    from agent.activity_wizard import propose_activity
    # Keep the input free of connector-sounding words (Telegram, email, …) so
    # the proposal has no warnings and reaches 'high' confidence cleanly.
    res = _run(propose_activity("Mỗi sáng 7h tóm tắt tin VnExpress ghi vào file"))
    assert res["confidence"] == "high"
    assert res["needs_clarification"] is False
    assert res["clarification_questions"] == []


def test_enhance_prompt_rejects_when_no_llm_key(client):
    """Layer 3 is a pure LLM feature — without a key, return a clear error
    rather than fall back to something made up."""
    from agent.activity_wizard import enhance_prompt
    res = _run(enhance_prompt("làm gì đó cho tôi"))
    assert res["ok"] is False
    assert "api key" in res["error"].lower() or "thiết lập" in res["error"].lower()


def test_enhance_prompt_returns_diff_when_llm_available(client, monkeypatch):
    class _FakeResp:
        content = ('{"enhanced":"Mỗi sáng 7h, gửi tóm tắt 3 tin VnExpress qua Telegram cho tôi.",'
                   '"explanation":"Đã thêm thời gian và nơi nhận kết quả."}')

    class _FakeLLM:
        async def chat(self, **kw):
            return _FakeResp()

    monkeypatch.setattr(config, "llm_api_key", "fake-key")
    monkeypatch.setattr("agent.activity_wizard.get_llm", lambda: _FakeLLM())

    from agent.activity_wizard import enhance_prompt
    res = _run(enhance_prompt("tin tức VnExpress"))
    assert res["ok"] is True
    assert res["original"] == "tin tức VnExpress"
    assert "VnExpress" in res["enhanced"]
    assert res["enhanced"] != res["original"]
    assert res["explanation"]


def test_api_prompt_hints_endpoint(client):
    """Layer 1 endpoint — pure regex, should work without an LLM key."""
    r = client.post("/api/activities/prompt-hints",
                    json={"text": "Mỗi sáng 7h gửi báo cáo qua Telegram"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["has_time"] is True
    assert body["has_action"] is True
    assert body["has_destination"] is True
    assert body["missing"] == []
    assert body["hint"] is None


def test_api_prompt_hints_endpoint_flags_missing(client):
    r = client.post("/api/activities/prompt-hints",
                    json={"text": "buổi họp quan trọng ngày mai của bạn tôi"})
    body = r.json()
    assert body["ok"] is True
    assert body["has_action"] is False
    assert "action" in body["missing"]
    assert body["hint"] is not None  # Something to show in the tip chip


def test_api_enhance_prompt_endpoint_no_key(client):
    """Without an LLM key configured, endpoint returns a graceful ok=False."""
    r = client.post("/api/activities/enhance-prompt", json={"text": "làm gì đó"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["error"]
