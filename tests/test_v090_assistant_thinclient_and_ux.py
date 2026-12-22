"""Comprehensive end-to-end test suite for Tempo Agent v0.9.0:
- Core bugfixes (manual run force=True / 404 / 429, remote PC desktop_notify push, Windows toast, app.js approval toast)
- Thin-Client server-side Office/PDF document extraction (.docx, .xlsx, .pptx, .pdf) & 1-click OS launchers
- Real-time SSE streaming Conversational Assistant (/chat, /api/assistant/*, OpenAI & Anthropic SSE streams, tool loop, multi-turn history, approval gate, token budget)
- Smart 2-way Telegram routing (immediate assistant reply vs scheduled paused draft)
- Non-tech UI/UX polish (/login friendly copy + eye toggle, primary nav, Simple Mode, /chat JS & Alpine AST checks, PWA SW v0.9.0)
"""
from __future__ import annotations

import asyncio
import html
import io
import json
import re
import shutil
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import alerts, health, llm as llm_mod, mcp_bridge, telegram_bot, tools as tool_registry
from agent.llm import LLMClient, LLMResponse
from api import auth
from api.main import app
from core import connectors as conn_db, db, token_budget
from core.config import config
from tools import doc_reader, everyday, file_ops, notification

_TEMPO_LOCAL_ROOT = Path(__file__).resolve().parent.parent / "tempo-local"
if str(_TEMPO_LOCAL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEMPO_LOCAL_ROOT))

from tempo_local.tools import fs as tl_fs  # noqa: E402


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
    monkeypatch.delenv("FERNET_KEY_FILE", raising=False)
    monkeypatch.delenv("REQUIRE_ENV_FERNET_KEY", raising=False)
    monkeypatch.setattr(config, "llm_api_key", "sk-test-v090")
    monkeypatch.setattr(config, "failure_alert_channel", "off")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()
    tool_registry.load_builtin_tools()
    with TestClient(app) as c:
        yield c


# ==================== Helpers to synthesize real Office & PDF binaries ====================

def _make_docx_bytes(paragraph_text: str, cell_a: str, cell_b: str) -> bytes:
    buf = io.BytesIO()
    xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body>
        <w:p><w:r><w:t>{html.escape(paragraph_text)}</w:t></w:r></w:p>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>{html.escape(cell_a)}</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>{html.escape(cell_b)}</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>"""
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def _make_xlsx_bytes(sheet_title: str, rows: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    shared: list[str] = []
    sheet_rows_xml = []
    for r_idx, row in enumerate(rows, start=1):
        cells_xml = []
        for c_idx, val in enumerate(row):
            idx = len(shared)
            shared.append(val)
            col = chr(ord("A") + c_idx)
            cells_xml.append(f'<c r="{col}{r_idx}" t="s"><v>{idx}</v></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sst_items = "".join(f"<si><t>{html.escape(s)}</t></si>" for s in shared)
    sst_xml = f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{sst_items}</sst>'
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{html.escape(sheet_title)}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml)
    return buf.getvalue()


def _make_pptx_bytes(slides: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, text in enumerate(slides, start=1):
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f'<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{html.escape(text)}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>'
                '</p:sld>'
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", xml)
    return buf.getvalue()


def _make_pdf_bytes(text_line: str) -> bytes:
    stream_body = f"BT /F1 12 Tf 72 720 Td ({text_line}) Tj ET".encode("latin-1")
    compressed = zlib.compress(stream_body)
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        + f"4 0 obj << /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )


# ==================== 1. Core Bugfixes ====================

def test_manual_run_forces_disabled_activity_and_handles_404_and_budget_429(client, monkeypatch):
    fake_llm = AsyncMock()
    fake_llm.chat = AsyncMock(return_value=LLMResponse(
        content="Kết quả chạy thủ công thành công!",
        tool_calls=[],
        stop_reason="end_turn",
        input_tokens=40,
        output_tokens=20,
    ))
    monkeypatch.setattr("agent.runner.get_llm", lambda: fake_llm)

    # Create a DISABLED activity (enabled=False)
    r_create = client.post("/api/activities", json={
        "name": "Việc đang tạm tắt",
        "prompt": "Chào buổi sáng",
        "trigger_type": "manual",
        "enabled": False,
    })
    assert r_create.status_code == 200
    aid = r_create.json()["id"]

    # Both REST and HTMX manual run routes must execute even when disabled (force=True)
    r_api = client.post(f"/api/activities/{aid}/run")
    assert r_api.status_code == 200
    assert r_api.json()["status"] == "success"

    r_web = client.post(f"/activities/{aid}/run")
    assert r_web.status_code == 200
    assert r_web.json()["status"] == "success"

    # Missing activity -> 404 on both routes
    assert client.post("/api/activities/999999/run").status_code == 404
    assert client.post("/activities/999999/run").status_code == 404

    # Budget block -> HTTP 429 on both routes
    token_budget.save_config(limit=10, period="day", action="block_new")
    r_429_api = client.post(f"/api/activities/{aid}/run")
    r_429_web = client.post(f"/activities/{aid}/run")
    assert r_429_api.status_code == 429 and r_429_api.json()["status"] == "blocked"
    assert r_429_web.status_code == 429 and r_429_web.json()["status"] == "blocked"


def test_desktop_notify_pushes_over_mcp_bridge_to_online_paired_pc(client):
    create_res = client.post("/api/machines", json={"name": "PC Nhận Thông Báo"})
    mid = create_res.json()["id"]
    pair_code = create_res.json()["pair_code"]

    received_calls: list[dict] = []
    notify_result: dict = {}

    try:
        with client.websocket_connect("/ws/mcp", headers={"X-Tempo-Pair-Code": pair_code}) as ws:
            hello = json.loads(ws.receive_text())
            assert hello["method"] == "auth/ok"
            assert "token" in hello["params"]

            ws.send_text(json.dumps({
                "jsonrpc": "2.0",
                "method": "client/hello",
                "params": {"platform": "win32", "hostname": "HOME-PC"},
            }))
            tools_req = json.loads(ws.receive_text())
            assert tools_req["method"] == "tools/list"
            ws.send_text(json.dumps({
                "jsonrpc": "2.0",
                "id": tools_req["id"],
                "result": {"tools": [{"name": "desktop_notify", "description": "Notify", "inputSchema": {"type": "object"}}]},
            }))

            # Wait briefly for server loop to register tools, then push desktop_notify
            import threading
            import time as _time
            _time.sleep(0.05)

            def _invoke_notify():
                res = notification.desktop_notify(title="Nhắc họp 14h", body="Mở Zoom phòng A")
                notify_result.update(res)

            t = threading.Thread(target=_invoke_notify)
            t.start()

            rpc_req = json.loads(ws.receive_text())
            assert rpc_req["method"] == "tools/call"
            assert rpc_req["params"]["name"] == "desktop_notify"
            received_calls.append(rpc_req["params"]["arguments"])
            ws.send_text(json.dumps({"jsonrpc": "2.0", "id": rpc_req["id"], "result": {"ok": True}}))
            t.join(timeout=5.0)
    finally:
        mcp_bridge.unregister_session(mid)
        mcp_bridge.forget_machine(mid)

    assert received_calls == [{"title": "Nhắc họp 14h", "body": "Mở Zoom phòng A"}]
    assert notify_result.get("ok") is True
    assert notify_result.get("remote_machines") == 1
    assert notify_result.get("in_app") is True

    # Also verify app.js checks queued_approvals BEFORE status === 'success'
    app_js = (Path(__file__).resolve().parent.parent / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert app_js.index("body.queued_approvals") < app_js.index("body.status === 'success'")
    assert "TEMPO_NOTIFY_TITLE" in notification._WINDOWS_TOAST_PS
    assert "System.Drawing" in notification._WINDOWS_TOAST_PS


# ==================== 2. Thin-Client Document Offloading & 1-Click Launchers ====================

def test_thin_client_server_side_office_and_pdf_extraction_and_secret_blocking(client, tmp_path):
    from tempo_local.config import Config as TLConfig

    # Compile downloaded standalone client to test its exact _read_file behavior
    dl = client.get("/tempo-local/client.py", headers={"Host": "demo.ngrok-free.app", "X-Forwarded-Proto": "https"})
    assert dl.status_code == 200
    assert 'DEFAULT_SERVER = "https://demo.ngrok-free.app"' in dl.text
    ns: dict = {"__name__": "standalone_test"}
    exec(compile(dl.text, "tempo_local_client.py", "exec"), ns)

    allow_root = tmp_path / "UserDocs"
    allow_root.mkdir()
    (allow_root / "hop-dong.docx").write_bytes(_make_docx_bytes("Điều 1: Thanh toán đúng hạn", "Hạng mục", "50.000.000đ"))
    (allow_root / "chi-tieu.xlsx").write_bytes(_make_xlsx_bytes("Tháng 12", [["Khoản chi", "Số tiền"], ["Tiền điện", "1.200.000đ"]]))
    (allow_root / "ke-hoach.pptx").write_bytes(_make_pptx_bytes(["Mục tiêu Q1 2027", "Ra mắt Trợ lý Tempo"]))
    (allow_root / "bien-lai.pdf").write_bytes(_make_pdf_bytes("Receipt #90210 Paid in Full"))
    (allow_root / ".env.production").write_text("SECRET=123", encoding="utf-8")
    (allow_root / "private.key").write_text("KEYDATA", encoding="utf-8")

    # 1. tempo-local package fs blocks .env* and *.key
    tl_cfg = TLConfig()
    tl_cfg.allow.read_paths = [str(allow_root)]
    tl_cfg.allow.write_paths = [str(allow_root)]
    blocked_env = asyncio.run(tl_fs.read_file(tl_cfg, {"path": str(allow_root / ".env.production")}))
    blocked_key = asyncio.run(tl_fs.read_file(tl_cfg, {"path": str(allow_root / "private.key")}))
    assert blocked_env["ok"] is False and "bảo mật" in blocked_env["error"]
    assert blocked_key["ok"] is False and "bảo mật" in blocked_key["error"]
    listed = asyncio.run(tl_fs.list_dir(tl_cfg, {"path": str(allow_root)}))
    listed_names = {e["name"] for e in listed["entries"]}
    assert ".env.production" not in listed_names and "private.key" not in listed_names

    # 2. Stream all 4 binary document formats over /ws/mcp and verify SERVER extracts clean text!
    create_res = client.post("/api/machines", json={"name": "Laptop Văn Phòng"})
    mid = create_res.json()["id"]
    pair_code = create_res.json()["pair_code"]

    try:
        with client.websocket_connect("/ws/mcp", headers={"X-Tempo-Pair-Code": pair_code}) as ws:
            hello = json.loads(ws.receive_text())
            assert hello["method"] == "auth/ok"
            ws.send_text(json.dumps({
                "jsonrpc": "2.0",
                "method": "client/hello",
                "params": {"platform": "darwin", "hostname": "MacBook"},
            }))
            treq = json.loads(ws.receive_text())
            assert treq["method"] == "tools/list"
            ws.send_text(json.dumps({
                "jsonrpc": "2.0", "id": treq["id"],
                "result": {"tools": ns["TOOLS_SPEC"]},
            }))

            import threading
            import time as _time
            _time.sleep(0.05)

            def _call_local_read(filename: str) -> dict:
                holder: dict = {}

                def _bg():
                    res = asyncio.run(tool_registry.execute("local_read_file", {"path": str(allow_root / filename)}))
                    holder["res"] = res

                th = threading.Thread(target=_bg)
                th.start()
                req = json.loads(ws.receive_text())
                raw_client_out = ns["_read_file"](req["params"]["arguments"], [allow_root.resolve()])
                assert raw_client_out["encoding"] == "base64" and "content_b64" in raw_client_out
                ws.send_text(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": raw_client_out}))
                th.join(timeout=5.0)
                return holder["res"]

            docx_out = _call_local_read("hop-dong.docx")
            assert docx_out["ok"] is True and docx_out["parsed_on_server"] is True
            assert "content_b64" not in docx_out
            assert "Thanh toán đúng hạn" in docx_out["content"] and "50.000.000đ" in docx_out["content"]

            xlsx_out = _call_local_read("chi-tieu.xlsx")
            assert xlsx_out["ok"] is True and "Tháng 12" in xlsx_out["content"] and "1.200.000đ" in xlsx_out["content"]

            pptx_out = _call_local_read("ke-hoach.pptx")
            assert pptx_out["ok"] is True and "Slide 2" in pptx_out["content"] and "Ra mắt Trợ lý Tempo" in pptx_out["content"]

            pdf_out = _call_local_read("bien-lai.pdf")
            assert pdf_out["ok"] is True and "Receipt #90210 Paid in Full" in pdf_out["content"]
    finally:
        mcp_bridge.unregister_session(mid)
        mcp_bridge.forget_machine(mid)

    # 3. Also verify server sandbox read_file extracts Office/PDF directly
    sandbox = file_ops._storage_root()
    sandbox.mkdir(parents=True, exist_ok=True)
    (sandbox / "ghi-chu.docx").write_bytes(_make_docx_bytes("Ghi chú họp sáng thứ Hai", "Việc 1", "Hoàn thành"))
    sb_read = asyncio.run(tool_registry.execute("read_file", {"path": "ghi-chu.docx"}))
    assert sb_read["ok"] is True and "Ghi chú họp sáng thứ Hai" in sb_read["content"]

    # 4. Zip-bomb protection in doc_reader
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "<w:t>" + ("A" * (9 * 1024 * 1024)) + "</w:t>")
    bomb_res = doc_reader.extract_document_bytes(bomb_buf.getvalue(), "bomb.docx")
    assert bomb_res["ok"] is False and "quá lớn" in bomb_res["error"]


def test_one_click_launchers_embed_server_and_sanitize_injection(client):
    r_bat = client.get(
        "/tempo-local/install.bat",
        params={"code": 'ab23cd" & calc.exe'},
        headers={"X-Forwarded-Host": "my-tempo.ngrok-free.app", "X-Forwarded-Proto": "https"},
    )
    assert r_bat.status_code == 200
    assert "calc.exe" not in r_bat.text
    assert '--code "AB23CD"' in r_bat.text
    assert 'https://my-tempo.ngrok-free.app/tempo-local/client.py' in r_bat.text
    assert "ngrok-skip-browser-warning: 1" in r_bat.text

    r_cmd = client.get(
        "/tempo-local/install.command",
        params={"code": "xy89;$(whoami)"},
        headers={"X-Forwarded-Host": "my-tempo.ngrok-free.app", "X-Forwarded-Proto": "https"},
    )
    assert r_cmd.status_code == 200
    assert "whoami" not in r_cmd.text
    assert '--code "XY89"' in r_cmd.text
    assert "$(whoami)" not in r_cmd.text


# ==================== 3. Conversational Assistant Chat & Real-Time SSE Streaming ====================

def test_assistant_sse_streaming_tool_loop_history_approval_and_budget(client, monkeypatch):
    # Simulate an OpenAI-compatible streaming LLM that first calls a tool, then streams deltas!
    step_counter = {"n": 0}

    class FakeStreamingLLM:
        async def chat_stream(self, messages, tools=None, system=None):
            step_counter["n"] += 1
            if step_counter["n"] == 1:
                yield {
                    "type": "response",
                    "response": LLMResponse(
                        content="",
                        tool_calls=[{"id": "call_1", "name": "write_file", "arguments": {"path": "tom-tat.txt", "content": "Nội dung đã lưu"}}],
                        stop_reason="tool_calls",
                        input_tokens=50,
                        output_tokens=20,
                    ),
                }
            else:
                # Verify multi-turn + tool result reached step 2
                assert any(m.get("role") == "tool" for m in messages)
                for piece in ["Tôi đã lưu ", "**tom-tat.txt** ", "cho bạn!"]:
                    yield {"type": "delta", "text": piece}
                yield {
                    "type": "response",
                    "response": LLMResponse(
                        content="Tôi đã lưu **tom-tat.txt** cho bạn!",
                        tool_calls=[],
                        stop_reason="stop",
                        input_tokens=70,
                        output_tokens=30,
                    ),
                }

    monkeypatch.setattr("agent.assistant.get_llm", lambda: FakeStreamingLLM())

    with client.stream("POST", "/api/assistant/chat/stream", json={"message": "Lưu giúp tôi ghi chú tóm tắt", "require_approval": False}) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        events = []
        for line in resp.iter_lines():
            if line.startswith("data:") and line[5:].strip() != "[DONE]":
                events.append(json.loads(line[5:].strip()))

    event_types = [e["type"] for e in events]
    assert "status" in event_types
    assert "tool_start" in event_types
    assert "tool_end" in event_types
    assert event_types.count("delta") >= 3
    done_ev = [e for e in events if e["type"] == "done"][0]
    assert done_ev["ok"] is True
    assert "<strong>tom-tat.txt</strong>" in done_ev["output_html"]
    assert done_ev["tokens"] == 170

    # History persisted and includes both user + assistant turn
    hist = client.get("/api/assistant/history").json()
    assert hist["ok"] is True and len(hist["messages"]) == 2
    assert hist["messages"][0]["role"] == "user"
    assert hist["messages"][1]["role"] == "assistant"

    # Approval gating in Assistant Chat queues outbound telegram_send_message without sending
    conn_db.create_connector("telegram", "Bot Cá Nhân", {"bot_token": "123:ABC", "default_chat_id": "998877"})
    from tools.connectors import loader as conn_loader
    conn_loader.register_all()

    approval_step = {"n": 0}

    class FakeOutboundLLM:
        async def chat(self, messages, tools=None, system=None):
            approval_step["n"] += 1
            if approval_step["n"] == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[{"id": "call_tg", "name": "telegram_send_message", "arguments": {"text": "Báo cáo tuần"}}],
                    stop_reason="tool_calls",
                    input_tokens=30,
                    output_tokens=15,
                )
            return LLMResponse(content="Đã tạo bản nháp chờ bạn duyệt!", tool_calls=[], stop_reason="stop", input_tokens=20, output_tokens=10)

    monkeypatch.setattr("agent.assistant.get_llm", lambda: FakeOutboundLLM())
    r_chat = client.post("/api/assistant/chat", json={"message": "Gửi báo cáo tuần qua Telegram", "require_approval": True})
    assert r_chat.status_code == 200
    body = r_chat.json()
    assert body["ok"] is True
    assert body["status"] == "pending_approval"
    assert len(body["queued_approvals"]) == 1

    pending = db.list_pending_approvals(status="pending")
    assert len(pending) == 1
    assert pending[0]["activity_name"] == "Trò chuyện Trợ lý"

    # Token budget counts chat_messages tokens and blocks new chat turns when over limit
    token_budget.save_config(limit=100, period="day", action="block_new")
    usage = token_budget.calculate_usage()
    assert usage["used"] >= 245 and usage["exceeded"] is True
    r_blocked = client.post("/api/assistant/chat", json={"message": "Câu hỏi tiếp theo"})
    assert r_blocked.status_code == 429
    assert r_blocked.json()["status"] == "blocked"

    # Clear history works
    r_del = client.delete("/api/assistant/history")
    assert r_del.status_code == 200 and r_del.json()["deleted"] >= 4
    assert client.get("/api/assistant/history").json()["messages"] == []


def test_llm_client_openai_and_anthropic_sse_parsers(monkeypatch):
    # 1. OpenAI SSE stream assembling streamed tool_calls + text deltas
    openai_sse = (
        'data: {"choices":[{"delta":{"content":"Xin "},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{"content":"chào!"},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_9","function":{"name":"weather_","arguments":""}}]},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"forecast","arguments":"{\\"city\\":\\"Hanoi\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":12,"completion_tokens":8}}\n\n'
        'data: [DONE]\n\n'
    )

    def _openai_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=openai_sse)

    c_oa = LLMClient()
    c_oa.provider = "openai_compatible"
    c_oa.base_url = "https://api.example.com/v1"
    c_oa.api_key = "sk-test"
    c_oa._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler))

    async def _collect_oa():
        c_oa._http_loop = asyncio.get_running_loop()
        items = [ev async for ev in c_oa.chat_stream([{"role": "user", "content": "Hi"}])]
        await c_oa.aclose()
        return items

    oa_items = asyncio.run(_collect_oa())
    oa_deltas = [x["text"] for x in oa_items if x["type"] == "delta"]
    oa_resp = [x["response"] for x in oa_items if x["type"] == "response"][0]
    assert "".join(oa_deltas) == "Xin chào!"
    assert oa_resp.tool_calls == [{"id": "call_9", "name": "weather_forecast", "arguments": {"city": "Hanoi"}}]
    assert oa_resp.total_tokens == 20

    # 2. Anthropic SSE stream assembling text_delta + input_json_delta
    anth_sse = (
        'data: {"type":"message_start","message":{"usage":{"input_tokens":15}}}\n\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Chào bạn"}}\n\n'
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_1","name":"rss_fetch"}}\n\n'
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"url\\":\\"https://vnexpress.net/rss\\"}"}}\n\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":9}}\n\n'
    )

    def _anth_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=anth_sse)

    c_an = LLMClient()
    c_an.provider = "anthropic"
    c_an.base_url = "https://api.anthropic.com"
    c_an.api_key = "sk-ant-test"
    c_an._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_anth_handler))

    async def _collect_an():
        c_an._http_loop = asyncio.get_running_loop()
        items = [ev async for ev in c_an.chat_stream([{"role": "user", "content": "Hi"}])]
        await c_an.aclose()
        return items

    an_items = asyncio.run(_collect_an())
    an_resp = [x["response"] for x in an_items if x["type"] == "response"][0]
    assert an_resp.content == "Chào bạn"
    assert an_resp.tool_calls == [{"id": "toolu_1", "name": "rss_fetch", "arguments": {"url": "https://vnexpress.net/rss"}}]
    assert an_resp.total_tokens == 24


# ==================== 4. Smart 2-Way Telegram Routing ====================

def test_telegram_two_way_routes_immediate_questions_to_assistant_and_schedules_to_drafts(client, monkeypatch):
    allowed = "77889900"

    monkeypatch.setattr(
        "agent.assistant.run_assistant_turn",
        AsyncMock(return_value={"ok": True, "output": "🌤️ Hà Nội hôm nay nắng nhẹ 26°C, trời dễ chịu."}),
    )
    monkeypatch.setattr(
        "agent.telegram_bot.propose_activity",
        AsyncMock(return_value={
            "ok": True,
            "name": "Nhắc tắt bếp",
            "description": "",
            "prompt": "Nhắc tắt bếp",
            "trigger_type": "schedule",
            "trigger_config": {"type": "date", "run_date": "2026-12-20T10:00:00"},
            "schedule_vi": "1 lần sau 20 phút",
            "tools": [],
            "tool_labels": [],
        }),
    )

    # Immediate everyday question -> direct assistant reply, ZERO draft activities created!
    direct_reply = asyncio.run(telegram_bot.handle_telegram_message(
        "Thời tiết Hà Nội hôm nay thế nào?", chat_id=allowed, allowed_chat_id=allowed
    ))
    assert "26°C" in direct_reply
    assert db.list_activities() == []

    # Scheduled reminder -> creates paused draft activity!
    sched_reply = asyncio.run(telegram_bot.handle_telegram_message(
        "Sau 20 phút nữa nhắc tôi tắt bếp", chat_id=allowed, allowed_chat_id=allowed
    ))
    assert "bản nháp" in sched_reply.lower() and "/enable" in sched_reply
    acts = db.list_activities()
    assert len(acts) == 1 and acts[0]["enabled"] is False


# ==================== 5. Non-Tech UI, /login, PWA SW & JS/Alpine Syntax ====================

def test_nontech_ui_pages_login_toggle_pwa_sw_and_alpine_ast(client, monkeypatch):
    # 1. /chat, /, /machines, /sw.js render cleanly
    for path in ("/", "/chat", "/machines", "/sw.js"):
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"

    sw_txt = client.get("/sw.js").text
    assert "tempo-v1.0.2" in sw_txt
    assert "url.pathname.startsWith('/api/')" in sw_txt

    chat_html = client.get("/chat").text
    assert "Trò chuyện cùng Trợ lý Tempo" in chat_html
    assert "/machines" in chat_html

    # 2. /login uses friendly assistant copy + password visibility toggle (no intimidating 'Trang quản trị')
    monkeypatch.setattr(config, "app_password", "mat-khau-123")
    with TestClient(app) as anon:
        login_res = anon.get("/login")
        assert login_res.status_code == 200
        assert "Trợ lý Tempo" in login_res.text
        assert "toggle-pwd" in login_res.text
        assert "Trang quản trị" not in login_res.text

    # 3. Validate all inline <script> blocks on /chat, /, /machines with `node --check`
    node_bin = shutil.which("node")
    if node_bin:
        monkeypatch.setattr(config, "app_password", "")
        script_re = re.compile(r"<script(?![^>]*application/json)[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
        for idx, page in enumerate(("/", "/chat", "/machines")):
            page_html = client.get(page).text
            for s_idx, match in enumerate(script_re.finditer(page_html)):
                js_code = match.group(1).strip()
                if not js_code:
                    continue
                proc = subprocess.run(
                    [node_bin, "--check"],
                    input=js_code.encode("utf-8"),
                    capture_output=True,
                )
                assert proc.returncode == 0, f"JS syntax error on {page} script #{s_idx}: {proc.stderr.decode()}"
