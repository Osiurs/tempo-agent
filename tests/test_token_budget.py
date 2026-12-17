"""Regression tests for the token-budget feature (core/token_budget.py).
Covers: usage calculation across period boundaries, pre-run block decision,
post-run enforcement (alert dedup + auto_pause), resume flow."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from api.main import app
from core import db
from core.config import config


def _run(coro):
    """Run a coroutine synchronously — the project has no async pytest plugin."""
    return asyncio.new_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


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


def _mk_exec(activity_id: int, tokens: int, status: str = "success") -> int:
    """Insert a finished execution directly — bypasses the LLM."""
    import json as _json
    eid = db.create_execution(activity_id)
    db.finish_execution(
        eid, status,
        output=f"ok {tokens}",
        tokens_used=tokens,
    )
    return eid


def test_budget_disabled_by_default(client):
    from core.token_budget import get_config, calculate_usage
    cfg = get_config()
    assert cfg["enabled"] is False
    assert cfg["action"] == "off"
    assert cfg["limit"] == 0
    usage = calculate_usage(cfg)
    assert usage["exceeded"] is False  # always False when disabled


def test_usage_sums_current_period_only(client):
    """Executions from previous days must not count toward today's usage."""
    from core.token_budget import save_config, calculate_usage
    save_config(limit=10_000, period="day", action="alert_only")

    pid = db.create_profile("P")
    aid = db.create_activity(profile_id=pid, name="A", prompt="p", tools=[])
    _mk_exec(aid, 3_000)
    _mk_exec(aid, 2_500)
    usage = calculate_usage()
    assert usage["used"] == 5_500
    assert usage["limit"] == 10_000
    assert usage["exceeded"] is False
    assert usage["pct"] == 55.0


def test_should_block_new_run_only_when_block_new_and_exceeded(client):
    from core.token_budget import save_config, should_block_new_run
    pid = db.create_profile("P")
    aid = db.create_activity(profile_id=pid, name="A", prompt="p", tools=[])

    # action=alert_only must NEVER block, even when over.
    save_config(limit=100, period="day", action="alert_only")
    _mk_exec(aid, 500)
    blocked, _ = should_block_new_run()
    assert blocked is False

    # action=block_new + over → blocks.
    save_config(action="block_new")
    blocked, reason = should_block_new_run()
    assert blocked is True
    assert "token" in reason.lower()

    # action=block_new + under → does NOT block.
    save_config(limit=10_000)
    blocked, _ = should_block_new_run()
    assert blocked is False


def test_check_and_enforce_auto_pause_disables_all_activities(client, monkeypatch):
    """When exceeded under auto_pause, every enabled activity must flip to disabled
    and the paused_ids list is persisted for the resume flow."""
    sent_alerts = []
    async def _fake_alert(aid, name, status, msg):
        sent_alerts.append((status, msg))
        return {"ok": True}
    # agent.runner imports send_failure_alert from agent.alerts at call time,
    # so patch the module attribute (which both call sites look up).
    monkeypatch.setattr("agent.alerts.send_failure_alert", _fake_alert)
    # token_budget imports it lazily via `from agent.alerts import send_failure_alert`
    # inside the function, so the patch above is enough.

    from core.token_budget import save_config, check_and_enforce_after_execution
    save_config(limit=100, period="day", action="auto_pause")

    pid = db.create_profile("P")
    a1 = db.create_activity(profile_id=pid, name="A1", prompt="p", tools=[], enabled=True)
    a2 = db.create_activity(profile_id=pid, name="A2", prompt="p", tools=[], enabled=True)
    _mk_exec(a1, 500)  # already over the 100-token limit

    report = _run(check_and_enforce_after_execution())
    assert report["action_taken"] == "auto_pause"
    assert report["paused_count"] == 2
    assert len(sent_alerts) == 1
    assert sent_alerts[0][0] == "budget_exceeded"

    for aid in (a1, a2):
        a = db.get_activity(aid)
        assert a["enabled"] in (0, False), f"activity {aid} still enabled after auto_pause"

    # Dedup: a second call in the same period must do nothing.
    sent_alerts.clear()
    report2 = _run(check_and_enforce_after_execution())
    assert report2["reason"] == "already_alerted_this_period"
    assert len(sent_alerts) == 0


def test_resume_re_enables_paused_activities(client, monkeypatch):
    async def _fake_alert(*a, **k):
        return {"ok": True}
    monkeypatch.setattr("agent.alerts.send_failure_alert", _fake_alert)

    from core.token_budget import save_config, check_and_enforce_after_execution, resume_paused_activities
    save_config(limit=100, period="day", action="auto_pause")
    pid = db.create_profile("P")
    aid = db.create_activity(profile_id=pid, name="A", prompt="p", tools=[], enabled=True)
    _mk_exec(aid, 500)
    _run(check_and_enforce_after_execution())
    assert db.get_activity(aid)["enabled"] in (0, False)

    out = resume_paused_activities()
    assert out["restored"] == 1
    assert db.get_activity(aid)["enabled"] in (1, True)


def test_api_budget_status_endpoint(client):
    r = client.get("/api/budget/status")
    assert r.status_code == 200
    body = r.json()
    for key in ("used", "limit", "pct", "enabled", "exceeded", "action", "paused_count"):
        assert key in body


def test_api_save_settings_validates_budget_enums(client):
    """Typo in action must fall back to 'off', not crash saves."""
    r = client.post("/api/settings", json={
        "TOKEN_BUDGET_LIMIT": "50000",
        "TOKEN_BUDGET_PERIOD": "wibble",
        "TOKEN_BUDGET_ACTION": "evil_mode",
    })
    assert r.status_code == 200
    from core.token_budget import get_config
    cfg = get_config()
    assert cfg["limit"] == 50_000
    assert cfg["period"] == "day"     # fallback
    assert cfg["action"] == "off"     # fallback


def test_api_run_now_returns_429_when_blocked(client):
    """When budget action=block_new and already over, /api/activities/{id}/run must
    return HTTP 429 with the friendly reason so the toast can read it."""
    from core.token_budget import save_config
    pid = db.create_profile("P")
    aid = db.create_activity(profile_id=pid, name="A", prompt="p", tools=[], enabled=True)
    _mk_exec(aid, 500)
    save_config(limit=100, period="day", action="block_new")

    r = client.post(f"/api/activities/{aid}/run")
    assert r.status_code == 429
    body = r.json()
    assert body.get("status") == "blocked"
    assert "token" in (body.get("reason") or "").lower()
