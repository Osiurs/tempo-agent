"""Tests for the universal connector loader (v2 — one tool per (type, op))."""
import pytest

from agent import tools as treg
from agent.runner import _migrate_legacy_mcp_names
from core import connectors as conn_db
from core import db
from tools.connectors import loader


@pytest.fixture
def clean_db(tmp_path, monkeypatch):
    from core import config as cfg
    monkeypatch.setattr(cfg.config, "database_path", str(tmp_path / "test.db"))
    db.init_db()
    # Snapshot and restore registry so we don't leak state between tests.
    saved = dict(treg._registry)
    yield
    treg._registry.clear()
    treg._registry.update(saved)


def test_register_all_uses_base_op_names(clean_db):
    """After register_all, tool names are `imap_list_inbox`, not `imap_list_inbox__1`."""
    loader.register_all()
    assert "imap_list_inbox" in treg._registry
    assert "telegram_send_message" in treg._registry
    assert "github_list_issues" in treg._registry
    # No per-instance suffix even when zero connectors exist yet.
    assert not any("__" in n for n in treg._registry if n.startswith(("imap_", "telegram_", "github_")))


def test_tool_schema_includes_connector_id(clean_db):
    loader.register_all()
    spec = treg._registry["telegram_send_message"]
    assert "connector_id" in spec.parameters["properties"]
    assert spec.parameters["properties"]["connector_id"]["type"] == "integer"


def test_handler_errors_with_no_configured_connector(clean_db):
    loader.register_all()
    result = treg._registry["telegram_send_message"].handler(text="hello")
    assert result["ok"] is False
    assert "Chưa có kết nối" in result["error"]


def _patch_telegram_send(monkeypatch, fake_fn):
    """_OPS binds function refs at import time, so we patch the tuple in place."""
    ops = loader._OPS["telegram"]
    patched = [(name, fake_fn if base_name == "telegram_send_message" else f, desc, params)
               for (name, f, desc, params) in ops
               for base_name in [name]]
    monkeypatch.setitem(loader._OPS, "telegram", patched)


def test_handler_autopicks_single_configured(clean_db, monkeypatch):
    """One connector of the type exists → no connector_id needed."""
    conn_db.create_connector("telegram", "Bot A", {"bot_token": "fake"}, enabled=True)

    called = {}
    def fake_send(creds, text, chat_id=None, parse_mode=None):
        called["creds"] = creds
        called["text"] = text
        return {"ok": True, "message_id": 1}
    _patch_telegram_send(monkeypatch, fake_send)
    loader.register_all()

    result = treg._registry["telegram_send_message"].handler(text="hi")
    assert result["ok"] is True
    assert called["text"] == "hi"


def test_handler_requires_id_when_multiple(clean_db):
    conn_db.create_connector("telegram", "Bot A", {"bot_token": "a"}, enabled=True)
    conn_db.create_connector("telegram", "Bot B", {"bot_token": "b"}, enabled=True)
    loader.register_all()

    result = treg._registry["telegram_send_message"].handler(text="hi")
    assert result["ok"] is False
    assert "connector_id" in result["error"]


def test_handler_routes_by_connector_id(clean_db, monkeypatch):
    cid_a = conn_db.create_connector("telegram", "Bot A", {"bot_token": "tokA"}, enabled=True)
    cid_b = conn_db.create_connector("telegram", "Bot B", {"bot_token": "tokB"}, enabled=True)

    captured = {}
    def fake_send(creds, text, chat_id=None, parse_mode=None):
        captured["token"] = creds.get("bot_token")
        return {"ok": True}
    _patch_telegram_send(monkeypatch, fake_send)
    loader.register_all()

    treg._registry["telegram_send_message"].handler(text="x", connector_id=cid_b)
    assert captured["token"] == "tokB"
    treg._registry["telegram_send_message"].handler(text="x", connector_id=cid_a)
    assert captured["token"] == "tokA"


def test_legacy_connector_name_migration():
    """Old activities reference `telegram_send_message__2`, `imap_list_inbox__1`."""
    out = _migrate_legacy_mcp_names([
        "telegram_send_message__2",
        "imap_list_inbox__1",
        "local_shell_run__m3",
        "github_create_issue",       # already v2 — unchanged
        "list_files",                # pure tool — unchanged
    ])
    assert out == [
        "telegram_send_message",
        "imap_list_inbox",
        "local_shell_run",
        "github_create_issue",
        "list_files",
    ]


def test_legacy_connector_migration_dedups():
    out = _migrate_legacy_mcp_names([
        "telegram_send_message__1",
        "telegram_send_message__2",
        "telegram_send_message",
    ])
    assert out == ["telegram_send_message"]


def test_register_all_clears_legacy_instance_names(clean_db):
    """Simulate a stale v1 entry and verify register_all drops it."""
    conn_db.create_connector("telegram", "Bot A", {"bot_token": "a"}, enabled=True)
    # Manually plant a legacy name as if v1 had registered it.
    from agent.tools import ToolSpec
    treg._registry["telegram_send_message__1"] = ToolSpec(
        name="telegram_send_message__1", description="stale",
        parameters={}, handler=lambda **k: None, is_async=False,
    )

    loader.register_all()
    assert "telegram_send_message__1" not in treg._registry
    assert "telegram_send_message" in treg._registry
