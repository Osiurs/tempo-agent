"""Tests for LLM client (Anthropic tool conversion, local endpoints) and ReAct runner."""
from __future__ import annotations

import asyncio
import json

import pytest

from agent import llm as llm_mod
from agent import runner, tools as tool_registry
from agent.errors import LLMError
from agent.llm import LLMClient, LLMResponse, _convert_messages_for_anthropic, is_local_endpoint
from core import db
from core.config import config


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "storage" / "tempo.db"
    monkeypatch.setattr(config, "database_path", str(db_file))
    monkeypatch.setattr(config, "file_allow_paths", "")
    db.init_db()
    tool_registry.load_builtin_tools()
    yield db_file
    llm_mod.reset_client()


def test_anthropic_message_conversion_with_multi_tool_calls():
    openai_history = [
        {"role": "user", "content": "Đọc 2 file và tóm tắt"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})},
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": "b.txt"})},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true, "content": "AAA"}'},
        {"role": "tool", "tool_call_id": "call_2", "content": '{"ok": true, "content": "BBB"}'},
    ]

    converted = _convert_messages_for_anthropic(openai_history)
    # Must strictly alternate user -> assistant -> user (both tool_results merged!)
    assert [m["role"] for m in converted] == ["user", "assistant", "user"]

    assistant_blocks = converted[1]["content"]
    assert isinstance(assistant_blocks, list)
    assert len(assistant_blocks) == 2
    assert assistant_blocks[0] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "read_file",
        "input": {"path": "a.txt"},
    }
    assert assistant_blocks[1]["id"] == "call_2"

    user_tool_results = converted[2]["content"]
    assert isinstance(user_tool_results, list)
    assert len(user_tool_results) == 2
    assert user_tool_results[0]["type"] == "tool_result"
    assert user_tool_results[0]["tool_use_id"] == "call_1"
    assert user_tool_results[1]["tool_use_id"] == "call_2"


def test_is_local_endpoint_detection():
    assert is_local_endpoint("http://localhost:11434/v1") is True
    assert is_local_endpoint("http://127.0.0.1:8080/v1") is True
    assert is_local_endpoint("http://192.168.1.50:11434/v1") is True
    assert is_local_endpoint("http://host.docker.internal:11434/v1") is True
    assert is_local_endpoint("https://api.openai.com/v1") is False
    assert is_local_endpoint("https://api.anthropic.com") is False


def test_missing_api_key_for_cloud_endpoint_gives_friendly_vietnamese_error(monkeypatch):
    monkeypatch.setattr(config, "llm_provider", "openai")
    monkeypatch.setattr(config, "llm_api_base", "https://api.openai.com/v1")
    monkeypatch.setattr(config, "llm_api_key", "")
    client = LLMClient()

    with pytest.raises(LLMError) as exc:
        asyncio.run(client.chat(messages=[{"role": "user", "content": "hi"}]))
    assert "Cài đặt" in exc.value.user_message
    assert exc.value.status == 401


def test_anthropic_trailing_v1_url_normalized(monkeypatch):
    monkeypatch.setattr(config, "llm_provider", "anthropic")
    monkeypatch.setattr(config, "llm_api_base", "https://api.anthropic.com/v1")
    monkeypatch.setattr(config, "llm_api_key", "sk-ant-test")

    captured = {}

    async def fake_post(client, url, headers, payload, timeout, max_retries=3):
        captured["url"] = url
        captured["payload"] = payload
        return {
            "content": [{"type": "text", "text": "Xin chào"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    monkeypatch.setattr(llm_mod, "_post_with_retry", fake_post)
    client = LLMClient()
    res = asyncio.run(client.chat(messages=[{"role": "user", "content": "hello"}]))
    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert res.content == "Xin chào"
    assert res.total_tokens == 15


def test_runner_executes_tools_in_thread_and_logs_action_history(isolated_db, monkeypatch):
    pid = db.create_profile("Work")
    aid = db.create_activity(
        profile_id=pid,
        name="Write & Read",
        prompt="Ghi file test.txt rồi đọc lại",
        tools=["write_file", "read_file"],
    )

    step_counter = {"n": 0}

    class FakeLLM:
        async def chat(self, messages, tools=None, system=None, **kwargs):
            # System prompt must contain current local time context
            assert "Current local time:" in (system or "")
            step_counter["n"] += 1
            if step_counter["n"] == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[{
                        "id": "tc_write",
                        "name": "write_file",
                        "arguments": {"path": "test.txt", "content": "Nội dung tự động"},
                    }],
                    stop_reason="tool_use",
                    input_tokens=20,
                    output_tokens=10,
                )
            if step_counter["n"] == 2:
                return LLMResponse(
                    content="",
                    tool_calls=[{
                        "id": "tc_read",
                        "name": "read_file",
                        "arguments": {"path": "test.txt"},
                    }],
                    stop_reason="tool_use",
                    input_tokens=30,
                    output_tokens=10,
                )
            return LLMResponse(
                content="Đã ghi và kiểm tra file test.txt thành công.",
                tool_calls=[],
                stop_reason="end_turn",
                input_tokens=40,
                output_tokens=15,
            )

    monkeypatch.setattr(runner, "get_llm", lambda: FakeLLM())
    out = asyncio.run(runner.run_activity(aid))
    assert out["status"] == "success"
    assert out["tokens"] == 125
    assert out["steps"] == 3

    exec_row = db.get_execution(out["execution_id"])
    assert exec_row["status"] == "success"
    actions = db.list_actions(out["execution_id"])
    assert [a["tool_name"] for a in actions] == ["write_file", "read_file"]
    assert actions[1]["result"]["content"] == "Nội dung tự động"


def test_cleanup_stale_executions_marks_orphaned_running_rows(isolated_db):
    pid = db.create_profile("General")
    aid = db.create_activity(profile_id=pid, name="Task", prompt="hi")
    eid = db.create_execution(aid)
    assert db.get_execution(eid)["status"] == "running"

    cleaned = db.cleanup_stale_executions()
    assert cleaned == 1
    after = db.get_execution(eid)
    assert after["status"] == "failed"
    assert "khởi động lại" in after["error"]
