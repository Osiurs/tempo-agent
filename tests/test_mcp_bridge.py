"""Tests for the MCP bridge — no WebSocket, no companion. Pure in-process."""
import asyncio

import pytest

from agent import mcp_bridge, tools as treg
from core import db


@pytest.fixture
def machine_id(tmp_path, monkeypatch):
    # Use an isolated SQLite file so parallel tests don't collide.
    from core import config as cfg
    monkeypatch.setattr(cfg.config, "database_path", str(tmp_path / "test.db"))
    db.init_db()
    mid = db.create_machine_pairing("Test Mac", "tok_xxx", "ABC123", "2099-01-01T00:00:00")
    yield mid
    # Clean up any registered tools
    mcp_bridge.forget_machine(mid)
    mcp_bridge.unregister_session(mid)


def test_mcp_session_request_response_roundtrip(machine_id):
    sent = []

    async def send_raw(frame):
        sent.append(frame)

    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )

    async def go():
        # Fire a list_tools in a task so we can inject the response.
        task = asyncio.create_task(session.list_tools())
        await asyncio.sleep(0.01)
        assert len(sent) == 1
        assert sent[0]["method"] == "tools/list"
        rid = sent[0]["id"]
        # Inject response
        session.on_message({
            "jsonrpc": "2.0", "id": rid,
            "result": {"tools": [{"name": "shell_run", "description": "run shell"}]}
        })
        tools = await task
        assert tools == [{"name": "shell_run", "description": "run shell"}]
        assert session.tools == tools

    asyncio.run(go())


def test_remote_error_is_raised(machine_id):
    async def send_raw(frame): pass
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )

    async def go():
        task = asyncio.create_task(session.call_tool("missing", {}))
        await asyncio.sleep(0.01)
        # Find the request id — session's private _pending has one entry
        rid = next(iter(session._pending))
        session.on_message({
            "jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": "unknown tool"}
        })
        with pytest.raises(mcp_bridge.MCPRemoteError) as exc:
            await task
        assert exc.value.code == -32601
        assert "unknown tool" in exc.value.message

    asyncio.run(go())


def test_refresh_machine_tools_registers_with_suffix(machine_id):
    sent = []
    async def send_raw(frame): sent.append(frame)

    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )
    mcp_bridge.register_session(session)

    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "run shell", "inputSchema": {"type": "object"}},
        {"name": "read_file", "description": "read", "inputSchema": {"type": "object"}},
    ])

    assert f"local_shell_run__m{machine_id}" in treg._registry
    assert f"local_read_file__m{machine_id}" in treg._registry
    # Machine name appears in the UI description so the LLM can disambiguate.
    assert "Test Mac" in treg._registry[f"local_shell_run__m{machine_id}"].description


def test_offline_handler_returns_friendly_error(machine_id):
    # No session registered → handler should fail softly, not raise.
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "run shell", "inputSchema": {"type": "object"}},
    ])
    reg_name = f"local_shell_run__m{machine_id}"

    result = asyncio.run(treg.execute(reg_name, {"command": "ls"}))
    assert result["ok"] is False
    assert "chưa online" in result["error"].lower()


def test_tool_call_dispatched_through_session(machine_id):
    sent = []
    async def send_raw(frame): sent.append(frame)

    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )
    mcp_bridge.register_session(session)
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "run shell", "inputSchema": {"type": "object"}},
    ])

    reg_name = f"local_shell_run__m{machine_id}"

    async def go():
        task = asyncio.create_task(treg.execute(reg_name, {"command": "echo hi"}))
        await asyncio.sleep(0.01)
        assert len(sent) == 1
        assert sent[0]["method"] == "tools/call"
        assert sent[0]["params"]["name"] == "shell_run"
        assert sent[0]["params"]["arguments"] == {"command": "echo hi"}
        rid = sent[0]["id"]
        session.on_message({
            "jsonrpc": "2.0", "id": rid,
            "result": {"ok": True, "stdout": "hi\n", "exit_code": 0}
        })
        result = await task
        assert result["ok"] is True
        assert result["stdout"] == "hi\n"

    asyncio.run(go())


def test_forget_machine_removes_tools(machine_id):
    async def send_raw(frame): pass
    session = mcp_bridge.MCPSession(
        machine_id=machine_id, machine_name="Test Mac", send_raw=send_raw
    )
    mcp_bridge.register_session(session)
    mcp_bridge.refresh_machine_tools(machine_id, [
        {"name": "shell_run", "description": "x", "inputSchema": {"type": "object"}},
    ])
    reg = f"local_shell_run__m{machine_id}"
    assert reg in treg._registry

    mcp_bridge.forget_machine(machine_id)
    assert reg not in treg._registry
