"""End-to-end verification suite for report-driven upgrades & bugfixes:
1. Real persistent Personal Assistant Memory in /chat (vs dry-run simulation)
2. Everyday Server tools: exact AST `calculate`, `todo_manage`, conversational `schedule_task` / `list_scheduled_tasks` / `toggle_scheduled_task`, and server-side `.xlsx` / `.docx` `create_office_document` (+ Thin-Client binary save)
3. Unified `tempo-local/tempo_local/companion.py` single source of truth: multi-folder `search_files`, safe `move_file` (approval-gated), `open_url` guard, binary write, Vision image OCR offload, `tempo://` deep link & pre-embedded pair code, native `.exe` serving
4. Direct `/api/assistant/upload` document/image extraction + `attachments` in `/chat`, inline approval enrichment, Smart Intent Classifier (`assistant` vs `schedule`), `/login` onboarding + `cli.main reset-password`, Ngrok Free -> Cloudflare Tunnel guidance, and JS AST checks
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agent import alerts, health, llm as llm_mod, mcp_bridge, tools as tool_registry
from agent.llm import LLMResponse
from agent.runner import dry_run_activity
from api import auth
from api.main import app
from cli.main import app as cli_app
from core import connectors as conn_db, db
from core.config import config
from tools import doc_reader, everyday


@pytest.fixture(autouse=True)
def _reset_globals():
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
    monkeypatch.setattr(config, "llm_api_key", "sk-test-upgrade")
    monkeypatch.setattr(config, "failure_alert_channel", "off")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()
    tool_registry.load_builtin_tools()
    with TestClient(app) as c:
        yield c


def test_assistant_personal_memory_persists_in_chat_while_dry_run_simulates(client, monkeypatch):
    turn_state = {"step": 0, "system_seen_turn_2": ""}

    class MemoryTestLLM:
        async def chat(self, messages, tools=None, system=None):
            turn_state["step"] += 1
            if turn_state["step"] == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[{"id": "m1", "name": "remember_info", "arguments": {"note": "Người dùng sống ở Đà Nẵng và làm kế toán"}}],
                    stop_reason="tool_calls",
                    input_tokens=20,
                    output_tokens=10,
                )
            if turn_state["step"] == 2:
                return LLMResponse(
                    content="Tôi đã ghi nhớ bạn ở Đà Nẵng!",
                    tool_calls=[],
                    stop_reason="stop",
                    input_tokens=20,
                    output_tokens=10,
                )
            turn_state["system_seen_turn_2"] = system or ""
            return LLMResponse(
                content="Bạn đang sống tại Đà Nẵng.",
                tool_calls=[],
                stop_reason="stop",
                input_tokens=25,
                output_tokens=10,
            )

    monkeypatch.setattr("agent.assistant.get_llm", lambda: MemoryTestLLM())

    r1 = client.post("/api/assistant/chat", json={"message": "Hãy nhớ giúp mình ở Đà Nẵng và làm kế toán"})
    assert r1.status_code == 200 and r1.json()["ok"] is True

    # Memory is truly persisted in SQLite and exposed via /api/assistant/memory
    mem_api = client.get("/api/assistant/memory").json()
    assert mem_api["ok"] is True
    assert "Đà Nẵng" in mem_api["content"] and "kế toán" in mem_api["content"]

    # Next turn automatically sees the personal memory in system prompt even after clearing chat messages!
    client.delete("/api/assistant/history")
    r2 = client.post("/api/assistant/chat", json={"message": "Mình đang sống ở đâu nhỉ?"})
    assert r2.status_code == 200
    assert "Đà Nẵng" in turn_state["system_seen_turn_2"]

    # Dry-run must NOT pollute personal assistant memory
    dry_step = {"n": 0}

    class DryRunLLM:
        async def chat(self, messages, tools=None, system=None, **kwargs):
            dry_step["n"] += 1
            if dry_step["n"] == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[{"id": "d1", "name": "remember_info", "arguments": {"note": "KHONG_DUOC_LUU"}}],
                    stop_reason="tool_calls",
                )
            return LLMResponse(content="Xong chạy thử", tool_calls=[], stop_reason="stop")

    monkeypatch.setattr("agent.runner.get_llm", lambda: DryRunLLM())
    dr = asyncio.run(dry_run_activity("Thử nhớ", tools=["remember_info"], safe_mode=True))
    assert dr["ok"] is True
    assert "KHONG_DUOC_LUU" not in (db.get_assistant_memory() or {}).get("content", "")

    # Clearing personal memory works
    assert client.delete("/api/assistant/memory").json()["ok"] is True
    assert client.get("/api/assistant/memory").json()["content"] == ""


def test_everyday_calculator_todos_conversational_scheduler_and_office_export(client):
    # 1. Exact AST calculator
    c1 = everyday.calculate("(1250000 + 750000) * 15%")
    assert c1["ok"] is True and c1["result"] == 300000
    c_bad = everyday.calculate("__import__('os').system('id')")
    assert c_bad["ok"] is False
    c_zero = everyday.calculate("100 / 0")
    assert c_zero["ok"] is False and "chia cho 0" in c_zero["error"]

    # 2. Personal Todo checklist
    t_add = everyday.todo_manage(action="add", title="Đóng tiền điện tháng 12", due_note="Tối nay 20h")
    assert t_add["ok"] is True
    tid = t_add["item"]["id"]
    t_list = everyday.todo_manage(action="list")
    assert t_list["pending_count"] == 1 and t_list["items"][0]["title"] == "Đóng tiền điện tháng 12"
    t_done = everyday.todo_manage(action="complete", todo_id=tid)
    assert t_done["ok"] is True and t_done["item"]["done"] is True
    assert everyday.todo_manage(action="delete", todo_id=tid)["ok"] is True

    # 3. Direct conversational scheduling
    s_once = everyday.schedule_task(
        name="Nhắc uống thuốc",
        when_vi="sau 25 phút nữa",
        instruction="Hiện thông báo nhắc uống thuốc bằng desktop_notify",
    )
    assert s_once["ok"] is True and "25 phút" in s_once["schedule_vi"]

    s_rec = everyday.schedule_task(
        name="Điểm tin sáng",
        when_vi="7h15 sáng thứ 2 đến thứ 6",
        instruction="Đọc tin VnExpress",
        tools=["rss_fetch", "desktop_notify"],
    )
    assert s_rec["ok"] is True
    listed = everyday.list_scheduled_tasks()
    assert listed["count"] == 2
    toggled = everyday.toggle_scheduled_task(activity_id=s_once["activity_id"], action="disable")
    assert toggled["ok"] is True and toggled["enabled"] is False
    deleted = everyday.toggle_scheduled_task(activity_id=s_once["activity_id"], action="delete")
    assert deleted["ok"] is True and deleted["action"] == "deleted"

    # 4. Server-side Word (.docx) & Excel (.xlsx) generation + roundtrip extraction + download endpoint
    xlsx_res = asyncio.run(everyday.create_office_document(
        filename="chi-tieu-thang-12.xlsx",
        title="Chi tiêu T12",
        rows=[["Khoản mục", "Số tiền"], ["Tiền nhà", "6500000"], ["Ăn uống", "3200000"]],
    ))
    assert xlsx_res["ok"] is True and xlsx_res["format"] == "xlsx"
    dl_xlsx = client.get(xlsx_res["download_url"])
    assert dl_xlsx.status_code == 200
    parsed_xlsx = doc_reader.extract_document_bytes(dl_xlsx.content, "chi-tieu-thang-12.xlsx")
    assert parsed_xlsx["ok"] is True
    assert "Tiền nhà" in parsed_xlsx["content"] and "6500000" in parsed_xlsx["content"]

    docx_res = asyncio.run(everyday.create_office_document(
        filename="bien-ban-hop.docx",
        title="Biên bản họp tuần",
        paragraphs=["1. Hoàn thành nâng cấp Tempo Agent Thin-Client."],
        rows=[["Người phụ trách", "Trạng thái"], ["Lan", "Hoàn tất"]],
    ))
    assert docx_res["ok"] is True and docx_res["format"] == "docx"
    dl_docx = client.get(docx_res["download_url"])
    assert dl_docx.status_code == 200
    parsed_docx = doc_reader.extract_document_bytes(dl_docx.content, "bien-ban-hop.docx")
    assert parsed_docx["ok"] is True
    assert "Biên bản họp tuần" in parsed_docx["content"] and "Hoàn tất" in parsed_docx["content"]


def test_unified_companion_search_move_openurl_binary_save_and_vision_ocr(client, tmp_path, monkeypatch):
    # 1. /tempo-local/client.py?code=AB23CD comes from unified companion.py with pre-embedded server + pair code
    r_py = client.get(
        "/tempo-local/client.py?code=ab23cd",
        headers={"Host": "tempo.example.com", "X-Forwarded-Proto": "https"},
    )
    assert r_py.status_code == 200
    assert 'DEFAULT_SERVER = "https://tempo.example.com"' in r_py.text
    assert 'DEFAULT_PAIR_CODE = "AB23CD"' in r_py.text

    ns: dict = {"__name__": "unified_companion_test"}
    exec(compile(r_py.text, "companion.py", "exec"), ns)

    # Deep link parser
    srv, code = ns["parse_deep_link"]("tempo://pair?server=https%3A%2F%2Ftempo.example.com&code=xy89zw")
    assert srv == "https://tempo.example.com" and code == "XY89ZW"

    # Multi-folder search_files & safe move_file
    docs_dir = tmp_path / "Docs"
    dl_dir = tmp_path / "Downloads"
    (docs_dir / "HopDong2026").mkdir(parents=True)
    dl_dir.mkdir(parents=True)
    (docs_dir / "HopDong2026" / "hop-dong-thue-nha.pdf").write_bytes(b"%PDF-1.4 test")
    (dl_dir / "hoa-don-dien.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    (dl_dir / ".env.secret").write_text("TOKEN=1", encoding="utf-8")

    roots = [docs_dir.resolve(), dl_dir.resolve()]
    found = ns["_search_files"]({"query": "hop-dong", "extensions": [".pdf"]}, roots)
    assert found["ok"] is True and found["count"] == 1
    assert found["files"][0]["name"] == "hop-dong-thue-nha.pdf"

    all_found = ns["_search_files"]({}, roots)
    names = {f["name"] for f in all_found["files"]}
    assert ".env.secret" not in names and "hoa-don-dien.jpg" in names

    # Safe move_file inside allowed folders works; outside allowed folders is blocked!
    mv_ok = ns["_move_file"]({"src": str(dl_dir / "hoa-don-dien.jpg"), "dst": str(dl_dir / "HoaDon" / "hoa-don-dien.jpg")}, roots)
    assert mv_ok["ok"] is True and (dl_dir / "HoaDon" / "hoa-don-dien.jpg").exists()

    mv_escape = ns["_move_file"]({"src": str(dl_dir / "HoaDon" / "hoa-don-dien.jpg"), "dst": str(tmp_path / "outside.jpg")}, roots)
    assert mv_escape["ok"] is False and "ngoài thư mục cho phép" in mv_escape["error"]

    # open_url blocks javascript: / file://
    assert ns["_open_url"]({"url": "file:///etc/passwd"})["ok"] is False
    assert ns["_open_url"]({"url": "javascript:alert(1)"})["ok"] is False

    # 2. Full /ws/mcp Thin-Client Vision OCR offload + Server-generated Excel binary push to PC!
    class FakeVisionLLM:
        async def analyze_image_b64(self, content_b64, mime_type="image/jpeg", prompt=""):
            assert mime_type == "image/jpeg"
            assert base64.b64decode(content_b64).startswith(b"\xff\xd8")
            return LLMResponse(content="Hoá đơn tiền điện EVN: Tổng thanh toán 1.450.000đ", tool_calls=[], stop_reason="stop")

    monkeypatch.setattr("agent.llm.get_llm", lambda: FakeVisionLLM())

    create_res = client.post("/api/machines", json={"name": "PC Gia Đình"})
    mid = create_res.json()["id"]
    pair_code = create_res.json()["pair_code"]

    try:
        with client.websocket_connect("/ws/mcp", headers={"X-Tempo-Pair-Code": pair_code}) as ws:
            hello = json.loads(ws.receive_text())
            assert hello["method"] == "auth/ok"
            ws.send_text(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {"platform": "win32", "hostname": "HOME"}}))
            treq = json.loads(ws.receive_text())
            ws.send_text(json.dumps({"jsonrpc": "2.0", "id": treq["id"], "result": {"tools": ns["TOOLS_SPEC"]}}))
            time.sleep(0.05)

            # A. Reading an image on PC streams raw bytes -> Server runs Vision OCR!
            img_holder: dict = {}

            def _read_pc_img():
                img_holder["res"] = asyncio.run(tool_registry.execute(
                    "local_read_file", {"path": str(dl_dir / "HoaDon" / "hoa-don-dien.jpg")}
                ))

            th1 = threading.Thread(target=_read_pc_img)
            th1.start()
            req1 = json.loads(ws.receive_text())
            client_img_out = ns["_read_file"](req1["params"]["arguments"], roots)
            ws.send_text(json.dumps({"jsonrpc": "2.0", "id": req1["id"], "result": client_img_out}))
            th1.join(timeout=5.0)
            assert img_holder["res"]["ok"] is True
            assert img_holder["res"]["format"] == "image_vision_ocr"
            assert "1.450.000đ" in img_holder["res"]["content"]

            # B. Server creates an Excel file and saves binary directly to user's PC!
            xls_holder: dict = {}

            def _export_to_pc():
                xls_holder["res"] = asyncio.run(everyday.create_office_document(
                    filename="tong-ket.xlsx",
                    title="Tổng kết",
                    rows=[["Tháng", "Chi phí"], ["12", "1450000"]],
                    save_to_local_pc=True,
                    local_subpath=str(docs_dir / "tong-ket.xlsx"),
                ))

            th2 = threading.Thread(target=_export_to_pc)
            th2.start()
            req2 = json.loads(ws.receive_text())
            assert req2["params"]["name"] == "write_file"
            assert req2["params"]["arguments"]["encoding"] == "base64"
            client_write_out = ns["_write_file"](req2["params"]["arguments"], roots)
            ws.send_text(json.dumps({"jsonrpc": "2.0", "id": req2["id"], "result": client_write_out}))
            th2.join(timeout=5.0)

            assert xls_holder["res"]["ok"] is True
            assert xls_holder["res"]["local_pc_save"]["ok"] is True
            assert (docs_dir / "tong-ket.xlsx").exists()
            verify_pc_xlsx = doc_reader.extract_document_bytes((docs_dir / "tong-ket.xlsx").read_bytes(), "tong-ket.xlsx")
            assert "1450000" in verify_pc_xlsx["content"]
    finally:
        mcp_bridge.unregister_session(mid)
        mcp_bridge.forget_machine(mid)

    # 3. Native .exe binary endpoint serves pre-built file when present in storage/bin
    bin_dir = Path(config.database_path).parent / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "TempoCompanion.exe").write_bytes(b"MZ-fake-portable-exe")
    r_exe = client.get("/tempo-local/native/windows")
    assert r_exe.status_code == 200 and r_exe.content == b"MZ-fake-portable-exe"


def test_chat_upload_inline_approvals_intent_router_login_onboarding_and_cli_reset(client, monkeypatch):
    # 1. Direct /api/assistant/upload extracts Word (.docx) on Server and blocks .env
    docx_bytes = doc_reader.build_docx_bytes(
        title="Hợp đồng dịch vụ",
        paragraphs=["Điều 2: Thời hạn hợp đồng 12 tháng, giá trị 24.000.000đ."],
    )
    up_res = client.post("/api/assistant/upload", json={
        "filename": "hop-dong-2027.docx",
        "content_b64": base64.b64encode(docx_bytes).decode("ascii"),
    })
    assert up_res.status_code == 200
    up_data = up_res.json()
    assert up_data["ok"] is True and "24.000.000đ" in up_data["extracted_text"]

    bad_up = client.post("/api/assistant/upload", json={
        "filename": ".env",
        "content_b64": base64.b64encode(b"SECRET=1").decode("ascii"),
    })
    assert bad_up.status_code == 400

    # Feed uploaded attachment into /api/assistant/chat and verify LLM receives extracted text
    seen_prompts: list[str] = []

    class AttachmentInspectLLM:
        async def chat(self, messages, tools=None, system=None):
            seen_prompts.append(str(messages[-1]["content"]))
            return LLMResponse(content="Hợp đồng có giá trị 24.000.000đ trong 12 tháng.", tool_calls=[], stop_reason="stop")

    monkeypatch.setattr("agent.assistant.get_llm", lambda: AttachmentInspectLLM())
    chat_up = client.post("/api/assistant/chat", json={
        "message": "Tóm tắt giá trị hợp đồng",
        "attachments": [up_data],
    })
    assert chat_up.status_code == 200
    assert "24.000.000đ" in seen_prompts[0]

    # 2. Inline approval enrichment in /api/assistant/history (for local_move_file & messaging)
    conn_db.create_connector("telegram", "TG", {"bot_token": "1:A", "default_chat_id": "100"})
    from tools.connectors import loader as conn_loader
    conn_loader.register_all()

    ap_step = {"n": 0}

    class GateLLM:
        async def chat(self, messages, tools=None, system=None):
            ap_step["n"] += 1
            if ap_step["n"] == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[{"id": "c1", "name": "telegram_send_message", "arguments": {"text": "Tin nhắn nháp"}}],
                    stop_reason="tool_calls",
                )
            return LLMResponse(content="Mời bạn bấm duyệt ngay bên dưới.", tool_calls=[], stop_reason="stop")

    monkeypatch.setattr("agent.assistant.get_llm", lambda: GateLLM())
    gated = client.post("/api/assistant/chat", json={"message": "Nhắn Telegram", "require_approval": True}).json()
    assert gated["status"] == "pending_approval"
    ap_id = gated["queued_approvals"][0]["approval_id"]
    assert gated["queued_approvals"][0]["editable_text"] == "Tin nhắn nháp"

    hist = client.get("/api/assistant/history").json()["messages"]
    last_bot = [m for m in hist if m["role"] == "assistant"][-1]
    assert last_bot["queued_approvals"][0]["approval_id"] == ap_id
    assert last_bot["queued_approvals"][0]["status"] == "pending"

    # Reject inline from chat and confirm status updates in history
    assert client.post(f"/api/approvals/{ap_id}/reject").status_code == 200
    hist_after = client.get("/api/assistant/history").json()["messages"]
    last_bot_after = [m for m in hist_after if m["role"] == "assistant"][-1]
    assert last_bot_after["queued_approvals"][0]["status"] == "rejected"

    # 3. Smart Intent Classifier for Home prompt bar
    i_ask = client.post("/api/assistant/classify-intent", json={"text": "Tóm tắt file hợp đồng trên máy tính giúp tôi"}).json()
    i_sched = client.post("/api/assistant/classify-intent", json={"text": "Mỗi sáng 7h báo thời tiết Hà Nội"}).json()
    assert i_ask["intent"] == "assistant"
    assert i_sched["intent"] == "schedule"

    # 4. Ngrok Free banner & tempo:// deep link on /machines
    client.post("/api/machines", json={"name": "Laptop Của Tôi"})
    m_html = client.get("/machines", headers={"X-Forwarded-Host": "a564.ngrok-free.app", "X-Forwarded-Proto": "https"}).text
    assert "Cloudflare Tunnel" in m_html
    assert "ERR_NGROK_6024" in m_html
    assert "tempo://pair?server=" in m_html

    # 5. /login onboarding + forgot-password guide + CLI `reset-password`
    runner = CliRunner()
    res_set = runner.invoke(cli_app, ["reset-password", "--password", "matkhau-moi"])
    assert res_set.exit_code == 0
    assert db.get_setting("APP_PASSWORD") == "matkhau-moi"

    monkeypatch.setattr(config, "app_password", "matkhau-moi")
    with TestClient(app) as anon:
        login_html = anon.get("/login").text
        assert "Bạn quên mật khẩu truy cập?" in login_html
        assert "reset-password --clear" in login_html
        assert "Kết nối máy tính cá nhân siêu nhẹ" in login_html

    res_clr = runner.invoke(cli_app, ["reset-password", "--clear"])
    assert res_clr.exit_code == 0
    assert db.get_setting("APP_PASSWORD") == ""

    # 6. Validate all inline <script> blocks across /, /chat, /machines, /login with `node --check`
    node_bin = shutil.which("node")
    if node_bin:
        monkeypatch.setattr(config, "app_password", "")
        script_re = re.compile(r"<script(?![^>]*application/json)[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
        for page in ("/", "/chat", "/machines"):
            html_txt = client.get(page).text
            for s_idx, m in enumerate(script_re.finditer(html_txt)):
                code = m.group(1).strip()
                if not code:
                    continue
                proc = subprocess.run([node_bin, "--check"], input=code.encode("utf-8"), capture_output=True)
                assert proc.returncode == 0, f"JS syntax error on {page} #{s_idx}: {proc.stderr.decode()}"
