"""Tests for the MCP bridge — no WebSocket, no companion. Pure in-process."""
import asyncio

import pytest

from agent import mcp_bridge, tools as treg
from agent.runner import _migrate_legacy_mcp_names
from core import db


@pytest.fixture
def machine_id(tmp_path, monkeypatch):
    from core import config as cfg
    monkeypatch.setattr(cfg.config, "database_path", str(tmp_path / "test.db"))
    db.init_db()
    mid = db.create_machine_pairing("Test Mac", "tok_xxx", "ABC123", "2099-01-01T00:00:00")
    yield mid
    mcp_bridge.forget_machine(mid)
    mcp_bridge.unregister_session(mid)


def test_mcp_session_request_response_roundtrip(machine_id):
    sent = []
    async def send_raw(frame): sent.append(frame)
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )

    async def go():
        task = asyncio.create_task(session.list_tools())
        await asyncio.sleep(0.01)
        rid = sent[0]["id"]
        session.on_message({
            "jsonrpc": "2.0", "id": rid,
            "result": {"tools": [{"name": "shell_run", "description": "run shell"}]}
        })
        tools = await task
        assert tools == [{"name": "shell_run", "description": "run shell"}]

    asyncio.run(go())


def test_remote_error_is_raised(machine_id):
    async def send_raw(frame): pass
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )

    async def go():
        task = asyncio.create_task(session.call_tool("missing", {}))
        await asyncio.sleep(0.01)
        rid = next(iter(session._pending))
        session.on_message({
            "jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": "unknown tool"}
        })
        with pytest.raises(mcp_bridge.MCPRemoteError) as exc:
            await task
        assert exc.value.code == -32601

    asyncio.run(go())


def test_refresh_registers_universal_tool_name(machine_id):
    """One tool per capability, prefixed `local_`, with no __mN suffix."""
    async def send_raw(frame): pass
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )
    mcp_bridge.register_session(session)
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "run shell", "inputSchema": {"type": "object"}},
        {"name": "read_file", "description": "read", "inputSchema": {"type": "object"}},
    ])

    assert "local_shell_run" in treg._registry
    assert "local_read_file" in treg._registry
    # No legacy per-machine entries this time.
    assert f"local_shell_run__m{machine_id}" not in treg._registry
    # machine_id is injected into the schema as an optional selector.
    assert "machine_id" in treg._registry["local_shell_run"].parameters["properties"]


def test_handler_auto_picks_only_online_machine(machine_id):
    sent = []
    async def send_raw(frame): sent.append(frame)
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )
    mcp_bridge.register_session(session)
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "run shell", "inputSchema": {"type": "object"}},
    ])

    async def go():
        # No machine_id in args — bridge picks the only online one.
        task = asyncio.create_task(treg.execute("local_shell_run", {"command": "echo hi"}))
        await asyncio.sleep(0.01)
        assert len(sent) == 1
        assert sent[0]["method"] == "tools/call"
        assert sent[0]["params"]["arguments"] == {"command": "echo hi"}
        rid = sent[0]["id"]
        session.on_message({
            "jsonrpc": "2.0", "id": rid,
            "result": {"ok": True, "stdout": "hi\n"}
        })
        result = await task
        assert result["ok"] is True

    asyncio.run(go())


def test_handler_errors_when_no_machine_online(machine_id):
    """Tool exists (cached in DB) but no live session."""
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}},
    ])
    # No register_session → nothing online
    result = asyncio.run(treg.execute("local_shell_run", {"command": "ls"}))
    assert result["ok"] is False
    assert "online" in result["error"].lower()


def test_handler_requires_machine_id_when_multiple_online(tmp_path, monkeypatch):
    from core import config as cfg
    monkeypatch.setattr(cfg.config, "database_path", str(tmp_path / "test.db"))
    db.init_db()

    mid1 = db.create_machine_pairing("M1", "tok1", "C1", "2099-01-01T00:00:00")
    mid2 = db.create_machine_pairing("M2", "tok2", "C2", "2099-01-01T00:00:00")

    async def noop(frame): pass
    s1 = mcp_bridge.MCPSession(machine_id=mid1, machine_name="M1", send_raw=noop)
    s2 = mcp_bridge.MCPSession(machine_id=mid2, machine_name="M2", send_raw=noop)
    mcp_bridge.register_session(s1)
    mcp_bridge.register_session(s2)

    mcp_bridge.refresh_machine_tools(mid1, [{"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}}])
    mcp_bridge.refresh_machine_tools(mid2, [{"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}}])

    try:
        result = asyncio.run(treg.execute("local_shell_run", {"command": "ls"}))
        assert result["ok"] is False
        assert "machine_id" in result["error"]
    finally:
        mcp_bridge.unregister_session(mid1)
        mcp_bridge.unregister_session(mid2)
        mcp_bridge.forget_machine(mid1)
        mcp_bridge.forget_machine(mid2)


def test_handler_routes_by_explicit_machine_id(tmp_path, monkeypatch):
    from core import config as cfg
    monkeypatch.setattr(cfg.config, "database_path", str(tmp_path / "test.db"))
    db.init_db()

    mid1 = db.create_machine_pairing("M1", "tok1", "C1", "2099-01-01T00:00:00")
    mid2 = db.create_machine_pairing("M2", "tok2", "C2", "2099-01-01T00:00:00")

    sent_to = {mid1: [], mid2: []}

    def make_send(mid):
        async def send_raw(frame): sent_to[mid].append(frame)
        return send_raw

    s1 = mcp_bridge.MCPSession(machine_id=mid1, machine_name="M1", send_raw=make_send(mid1))
    s2 = mcp_bridge.MCPSession(machine_id=mid2, machine_name="M2", send_raw=make_send(mid2))
    mcp_bridge.register_session(s1)
    mcp_bridge.register_session(s2)

    mcp_bridge.refresh_machine_tools(mid1, [{"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}}])
    mcp_bridge.refresh_machine_tools(mid2, [{"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}}])

    async def go():
        task = asyncio.create_task(treg.execute("local_shell_run", {"command": "ls", "machine_id": mid2}))
        await asyncio.sleep(0.01)
        assert len(sent_to[mid1]) == 0
        assert len(sent_to[mid2]) == 1
        # machine_id should be stripped before being sent to the companion.
        assert "machine_id" not in sent_to[mid2][0]["params"]["arguments"]
        rid = sent_to[mid2][0]["id"]
        s2.on_message({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
        res = await task
        assert res["ok"] is True

    try:
        asyncio.run(go())
    finally:
        mcp_bridge.unregister_session(mid1)
        mcp_bridge.unregister_session(mid2)
        mcp_bridge.forget_machine(mid1)
        mcp_bridge.forget_machine(mid2)


def test_forget_machine_rebuilds_registry(machine_id):
    async def send_raw(frame): pass
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )
    mcp_bridge.register_session(session)
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}},
    ])
    assert "local_shell_run" in treg._registry

    # If we forget the only machine, tool goes away (no other machine offered it).
    db.delete_machine(machine_id)
    mcp_bridge.forget_machine(machine_id)
    assert "local_shell_run" not in treg._registry


def test_legacy_mcp_name_migration():
    """Old activities reference `local_shell_run__m2` — strip to `local_shell_run`."""
    out = _migrate_legacy_mcp_names([
        "local_shell_run__m2",
        "local_write_file__m2",
        "telegram_send__3",   # connector tools keep their suffix
        "list_files",         # pure tools untouched
    ])
    assert out == ["local_shell_run", "local_write_file", "telegram_send__3", "list_files"]


def test_legacy_migration_dedups():
    out = _migrate_legacy_mcp_names([
        "local_shell_run__m1",
        "local_shell_run__m2",   # both collapse to the same name
        "local_shell_run",
    ])
    assert out == ["local_shell_run"]
