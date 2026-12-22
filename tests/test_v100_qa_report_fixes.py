"""Regression & end-to-end test suite for the v0.9.0 Independent Black-Box QA Report upgrades:
1. [P0 - Chat UI] GFM Markdown tables (`<table>`), fenced code blocks, XSS safety & safe internal links (`[Máy tính cá nhân](/machines)`).
2. [P1 - Typography] Vendored `Be Vietnam Pro` Vietnamese webfont (`bvp-vi-*.woff2`) + Unicode NFC normalization across all 10 routes.
3. [P1 - Timezone & Chat UX] Multi-thread conversation CRUD, `regenerate=True` retry without duplicating user turn, server/client timezone sync (`Asia/Ho_Chi_Minh`), and Copy feedback (`Đã sao chép`).
4. [P1 - Logic/State] `/activities` & `/activities/{id}` clear paused warning + 1-click re-enable button when parent profile is disabled + Vietnamese profile names (`Cá nhân`, `Công việc`, `Chung`).
5. [P1/P3 - Setup UX] Unified searchable model combobox (`modelDropdownOpen` + `filteredModels()`), guided BYOK preserved, single non-duplicated `API Base URL`, unsaved-changes snapshot check, and plain Vietnamese security copy.
6. [Thin-Client /machines] OS-auto-detected standalone installer (`.exe` / `.dmg`) endpoint, 6-digit numeric pairing code (`482-915`), hyphenated code WebSocket auth, Windows Registry autostart (no `.bat` CMD popup), and Offline Machine Task Queue (`desktop_notify` + `create_office_document` auto-flushed upon `/ws/mcp` reconnect).
7. [Responsive & All 10 Routes] HTTP 200, mobile security banner vertical stacking (`flex-col`), and `node --check` syntax validation on every inline `<script>` block across all 10 routes.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent import alerts, health, llm as llm_mod, mcp_bridge, tools as tool_registry
from agent.llm import LLMResponse
from api import auth
from api.main import app
from api.mcp import format_pair_code_display, normalize_pair_code
from api.web import _output_md
from core import db
from core.config import config
from tools import everyday, notification

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TEMPO_LOCAL_ROOT = _REPO_ROOT / "tempo-local"
if str(_TEMPO_LOCAL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEMPO_LOCAL_ROOT))

from tempo_local import companion as tl_companion  # noqa: E402


ALL_10_ROUTES = (
    "/",
    "/chat",
    "/inbox",
    "/activities",
    "/machines",
    "/templates",
    "/connectors",
    "/setup",
    "/profiles",
    "/executions",
)


@pytest.fixture(autouse=True)
def _clean_state():
    auth._login_attempts.clear()
    alerts.reset_alert_cooldowns()
    health.invalidate_llm_health()
    everyday.clear_everyday_caches()
    llm_mod.reset_client()
    for mid in list(mcp_bridge.list_online_machines()):
        mcp_bridge.unregister_session(mid)
    yield
    for mid in list(mcp_bridge.list_online_machines()):
        mcp_bridge.unregister_session(mid)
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
    monkeypatch.setattr(config, "llm_api_key", "sk-test-qa-v100")
    monkeypatch.setattr(config, "timezone", "Asia/Ho_Chi_Minh")
    monkeypatch.setattr(config, "failure_alert_channel", "off")
    monkeypatch.setattr(config, "trust_proxy_headers", False)
    db.init_db()
    tool_registry.load_builtin_tools()
    with TestClient(app) as c:
        yield c


# ==================== 1. P0 Bug #1: GFM Tables, Code Fences, XSS & Safe Internal Links ====================

def test_gfm_markdown_tables_fences_xss_and_safe_internal_links():
    md_text = (
        "Dưới đây là lịch trình làm việc hôm nay của bạn:\n\n"
        "| Thời gian | Công việc | Ghi chú |\n"
        "| :--- | :---: | ---: |\n"
        "| 08:00 - 09:30 | **Kiểm tra email** | `Ưu tiên` |\n"
        "| 09:30 - 11:00 | Họp nhóm <b>XSS</b> | <script>alert(1)</script> |\n\n"
        "Để kết nối máy, hãy mở mục [Máy tính cá nhân](/machines) hoặc [Cài đặt](/setup#security).\n"
        "Thử link độc hại: [Click](javascript:alert(1)) và [Lạ](/admin/drop).\n\n"
        "```python\n"
        "def xin_chao():\n"
        "    return 'a | b | c'\n"
        "```"
    )
    rendered = str(_output_md(md_text))

    # 1. Table structure & alignment
    assert "<table" in rendered and "<thead>" in rendered and "<tbody>" in rendered
    assert "text-left" in rendered and "text-center" in rendered and "text-right" in rendered
    assert "<strong>Kiểm tra email</strong>" in rendered
    assert "<code" in rendered and "Ưu tiên</code>" in rendered
    assert "| :--- |" not in rendered

    # No internal newline inside the table wrapper (prevents `whitespace-pre-wrap` row gaps!)
    m_tbl = re.search(r'<div class="overflow-x-auto[^>]*><table.*?</table></div>', rendered, re.DOTALL)
    assert m_tbl is not None
    assert "\n" not in m_tbl.group(0)

    # 2. XSS tags strictly escaped even inside table cells
    assert "<script>" not in rendered
    assert "<b>XSS</b>" not in rendered
    assert "&lt;b&gt;XSS&lt;/b&gt;" in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered

    # 3. Safe internal app links turn into clickable anchors, while unsafe/unknown routes are rejected
    assert '<a href="/machines"' in rendered
    assert "Máy tính cá nhân →</a>" in rendered
    assert '<a href="/setup#security"' in rendered
    assert 'href="javascript:' not in rendered
    assert 'href="/admin/drop"' not in rendered

    # 4. Fenced code block preserves pipes without turning them into a table
    assert "<pre" in rendered and "def xin_chao():" in rendered
    assert "a | b | c" in rendered


# ==================== 2. P1 Bug #2: Vietnamese Webfont (`Be Vietnam Pro`) & NFC ====================

def test_vietnamese_be_vietnam_pro_fonts_vendored_and_all_routes_nfc(client):
    fonts_dir = _REPO_ROOT / "web" / "static" / "fonts"
    for weight in (400, 500, 600, 700):
        vi_woff = fonts_dir / f"bvp-vi-{weight}.woff2"
        assert vi_woff.exists() and vi_woff.stat().st_size > 4_000, f"Missing Vietnamese font {vi_woff}"

    css_text = (_REPO_ROOT / "web" / "static" / "app.tailwind.css").read_text(encoding="utf-8")
    assert "Be Vietnam Pro" in css_text
    assert "U+1EA0-1EF9" in css_text.upper()

    for route in ALL_10_ROUTES:
        res = client.get(route)
        assert res.status_code == 200, f"{route} returned {res.status_code}"
        assert unicodedata.is_normalized("NFC", res.text), f"Non-NFC Vietnamese characters detected on {route}"


# ==================== 3. P1 Bug #3, P3 Bug #9 & Multi-Thread + Regenerate Chat ====================

def test_chat_multi_threads_regenerate_timezone_sync_and_copy_feedback(client, monkeypatch):
    replies = iter([
        "Lịch trình bản 1:\n\n| Giờ | Việc |\n|---|---|\n| 09:30 | Họp nhóm |",
        "Lịch trình bản 2 (đã cập nhật):\n\n| Giờ | Việc |\n|---|---|\n| 10:00 | Họp nhóm & Gửi báo cáo |",
        "Câu trả lời ở cuộc trò chuyện thứ 2.",
    ])

    class FakeChatLLM:
        async def chat(self, messages, tools=None, system=None, **kwargs):
            return LLMResponse(content=next(replies), tool_calls=[], stop_reason="stop", input_tokens=12, output_tokens=18)

    monkeypatch.setattr("agent.assistant.get_llm", lambda: FakeChatLLM())

    # 1. Default thread 1 exists; send first message and verify table HTML + Asia/Ho_Chi_Minh local time
    r1 = client.post("/api/assistant/chat", json={
        "message": "Lập lịch trình họp nhóm sáng nay",
        "thread_id": 1,
        "require_approval": False,
    })
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert "<table" in d1["output_html"]

    # Check created_local matches UTC+7 (Asia/Ho_Chi_Minh), NOT raw UTC
    hist1 = client.get("/api/assistant/history?thread_id=1").json()["messages"]
    assert len(hist1) == 2
    last_msg = hist1[-1]
    raw_utc = datetime.fromisoformat(str(last_msg["created_at"]).replace("Z", "+00:00"))
    if raw_utc.tzinfo is None:
        raw_utc = raw_utc.replace(tzinfo=timezone.utc)
    expected_hcm_hour = (raw_utc.hour + 7) % 24
    assert last_msg["created_local"].startswith(f"{expected_hcm_hour:02d}:")

    # Auto-derived thread title from first prompt
    threads_list = client.get("/api/assistant/threads").json()["threads"]
    t1_meta = [t for t in threads_list if t["id"] == 1][0]
    assert "Lập lịch trình" in t1_meta["title"]

    # 2. Regenerate (`regenerate=True`) replaces last assistant reply WITHOUT duplicating the user message!
    r_regen = client.post("/api/assistant/chat", json={
        "message": "Lập lịch trình họp nhóm sáng nay",
        "thread_id": 1,
        "regenerate": True,
        "require_approval": False,
    })
    assert r_regen.status_code == 200
    hist1_after = client.get("/api/assistant/history?thread_id=1").json()["messages"]
    assert len(hist1_after) == 2
    assert "bản 2" in hist1_after[-1]["content"]

    # 3. Create Thread #2, confirm isolated messages, then delete Thread #2
    t2 = client.post("/api/assistant/threads", json={"title": "Việc riêng chiều nay"}).json()["thread"]
    t2_id = t2["id"]
    assert t2_id != 1
    assert client.get(f"/api/assistant/history?thread_id={t2_id}").json()["messages"] == []

    client.post("/api/assistant/chat", json={"message": "Xin chào luồng 2", "thread_id": t2_id, "require_approval": False})
    assert len(client.get(f"/api/assistant/history?thread_id={t2_id}").json()["messages"]) == 2
    assert len(client.get("/api/assistant/history?thread_id=1").json()["messages"]) == 2

    assert client.delete(f"/api/assistant/threads/{t2_id}").status_code == 200
    assert all(t["id"] != t2_id for t in client.get("/api/assistant/threads").json()["threads"])

    # 4. Verify /chat UI template contains timezone sync, copy feedback, regenerate, and click-to-edit starters
    chat_html = client.get("/chat").text
    assert "Intl.DateTimeFormat('vi-VN'" in chat_html
    assert "timeZone: this.appTimezone" in chat_html
    assert "Đã sao chép" in chat_html
    assert "regenerateReply" in chat_html
    assert "useStarter(" in chat_html


# ==================== 4. P1 Bug #4: Disabled Parent Profile State on /activities ====================

def test_disabled_parent_profile_shows_paused_warning_and_vietnamese_profile_name(client):
    pid = db.create_profile(name="Personal", description="Nhóm cá nhân", enabled=False)
    aid = db.create_activity(
        profile_id=pid,
        name="Nhắc nghỉ ngơi thư giãn mắt",
        prompt="Nhắc tôi nhìn xa 20 giây",
        trigger_type="schedule",
        trigger_config={"type": "cron", "cron": "0 10 * * *"},
        tools=["desktop_notify"],
        enabled=True,
    )

    acts_html = client.get("/activities").text
    assert "Cá nhân" in acts_html
    assert "Tạm dừng chạy tự động" in acts_html
    assert "Bật lại nhóm ngay" in acts_html

    detail_html = client.get(f"/activities/{aid}").text
    assert "đang tắt" in detail_html
    assert "Bật lại nhóm" in detail_html


# ==================== 5. P1 Bug #5 & P3 Bug #8: /setup Model Combobox, BYOK & Clean Security Copy ====================

def test_setup_searchable_model_combobox_byok_no_duplicate_baseurl_and_clean_security_copy(client):
    setup_html = client.get("/setup").text

    # Searchable custom combobox (replaces hidden <datalist> / hidden <select>)
    assert "modelDropdownOpen" in setup_html
    assert "filteredModels()" in setup_html
    assert "selectModel(" in setup_html

    # Unsaved snapshot check before showing "đừng quên bấm Lưu cài đặt"
    assert "hasUnsavedChanges()" in setup_html

    # Guided BYOK preserved + single non-duplicated API Base URL
    assert "showApiKey" in setup_html
    assert 'x-show="!customActive"' in setup_html
    assert "Custom endpoint (OpenAI-compatible)" in setup_html

    # Intimidating low-level security file jargon hidden from non-tech users
    assert ".fernet.key" not in setup_html
    assert "quyền 0600" not in setup_html
    assert "Fernet AES" not in setup_html


# ==================== 6. Thin-Client /machines: Installer, 6-Digit Pairing & Offline Queue ====================

def test_machines_installer_6digit_pairing_hyphenated_ws_and_offline_queue_flush(client, tmp_path, monkeypatch):
    # 1. Helper unit checks: 6-digit formatting & normalization + Windows Registry autostart source
    assert normalize_pair_code(" 482-915 ") == "482915"
    assert normalize_pair_code("482 915") == "482915"
    assert format_pair_code_display("482915") == "482-915"
    assert tl_companion.normalize_pair_code("482-915") == "482915"
    comp_src = Path(tl_companion.__file__).read_text(encoding="utf-8")
    assert "winreg" in comp_src and r"Software\Microsoft\Windows\CurrentVersion\Run" in comp_src

    # 2. /machines UI promotes standalone installer + 6-digit code (no `.bat` / `.command` buttons!)
    m_page = client.get("/machines").text
    assert "/tempo-local/installer/" in m_page
    assert "Lấy mã 6 chữ số" in m_page
    assert "/tempo-local/install.bat" not in m_page
    assert "/tempo-local/install.command" not in m_page

    # 3. /tempo-local/installer/windows streams the binary THROUGH our server
    #    (no 302 redirect to GitHub). A local binary is served directly…
    bin_dir = Path(config.database_path).parent / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_exe = bin_dir / "TempoCompanion.exe"
    fake_exe.write_bytes(b"MZ-TEMPO-COMPANION-EXE-STUB")
    r_exe = client.get("/tempo-local/installer/windows", follow_redirects=False)
    assert r_exe.status_code == 200
    assert r_exe.content == b"MZ-TEMPO-COMPANION-EXE-STUB"
    assert "attachment" in r_exe.headers.get("content-disposition", "")
    fake_exe.unlink()

    #    …and when only a remote URL is configured, the server proxies the bytes
    #    back itself (same origin, still 200 + attachment, never a redirect).
    import api.mcp as _mcp
    from fastapi.responses import Response as _Resp
    monkeypatch.setenv("TEMPO_COMPANION_WINDOWS_URL", "https://releases.example.com/TempoCompanion.exe")

    def _fake_proxy(url, fname, media):
        assert url == "https://releases.example.com/TempoCompanion.exe"
        return _Resp(content=b"PROXIED-EXE", media_type=media,
                     headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    monkeypatch.setattr(_mcp, "_proxy_remote_binary", _fake_proxy)
    r_stream = client.get("/tempo-local/installer/windows", follow_redirects=False)
    assert r_stream.status_code == 200
    assert r_stream.content == b"PROXIED-EXE"
    assert "attachment" in r_stream.headers.get("content-disposition", "")
    monkeypatch.delenv("TEMPO_COMPANION_WINDOWS_URL", raising=False)

    # 4. Create machine -> 6-digit numeric code (`^\d{6}$`) + display `DDD-DDD` + refresh-code rotation
    created = client.post("/api/machines", json={"name": "Laptop Văn Phòng"}).json()
    mid = created["id"]
    assert re.fullmatch(r"\d{6}", created["pair_code"])
    assert re.fullmatch(r"\d{3}-\d{3}", created["pair_code_display"])

    refreshed = client.post(f"/api/machines/{mid}/refresh-code").json()
    assert re.fullmatch(r"\d{6}", refreshed["pair_code"])
    hyphenated_code = refreshed["pair_code_display"]

    # 5. Pair over `/ws/mcp` using the HYPHENATED 6-digit code (`482-915`), register tools, then disconnect
    advertised_tools = [
        {"name": "desktop_notify", "description": "Notify", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "write_file", "description": "Write", "inputSchema": {"type": "object", "properties": {}}},
    ]
    with client.websocket_connect("/ws/mcp", headers={"X-Tempo-Pair-Code": hyphenated_code}) as ws:
        auth_ok = json.loads(ws.receive_text())
        assert auth_ok["method"] == "auth/ok"
        long_token = auth_ok["params"]["token"]
        assert long_token

        ws.send_text(json.dumps({
            "jsonrpc": "2.0",
            "method": "client/hello",
            "params": {"platform": "Windows-11", "hostname": "OFFICE-PC"},
        }))
        req_list = json.loads(ws.receive_text())
        assert req_list["method"] == "tools/list"
        ws.send_text(json.dumps({
            "jsonrpc": "2.0",
            "id": req_list["id"],
            "result": {"tools": advertised_tools},
        }))

    # Wait briefly for disconnect cleanup; machine is now paired (`pair_code` consumed) & OFFLINE
    assert db.get_machine(mid)["pair_code"] is None
    assert mcp_bridge.list_online_machines() == []

    # 6. Trigger `desktop_notify` and `create_office_document(..., save_to_local_pc=True)` while PC is OFFLINE
    notification.desktop_notify("Nhắc uống nước", "Đã đến giờ nghỉ giải lao 5 phút!")
    doc_res = asyncio.run(everyday.create_office_document(
        filename="bao-cao-tuan.docx",
        title="Báo cáo tuần",
        paragraphs=["Doanh thu tăng 18%."],
        save_to_local_pc=True,
    ))
    assert doc_res["ok"] is True
    assert doc_res["local_pc_save"]["queued_offline"] is True

    queued = db.list_queued_machine_tasks(mid)
    assert len(queued) == 2
    assert {q["tool_name"] for q in queued} == {"desktop_notify", "write_file"}
    assert client.get("/api/machines").json()[0]["queued_count"] == 2

    # 7. Reconnect PC over `/ws/mcp` -> `flush_offline_queue` automatically delivers both queued tasks!
    flushed_calls: list[str] = []
    with client.websocket_connect("/ws/mcp", headers={"Authorization": f"Bearer {long_token}"}) as ws2:
        ok2 = json.loads(ws2.receive_text())
        assert ok2["method"] == "auth/ok"
        ws2.send_text(json.dumps({
            "jsonrpc": "2.0",
            "method": "client/hello",
            "params": {"platform": "Windows-11", "hostname": "OFFICE-PC"},
        }))
        # First RPC: tools/list
        rpc1 = json.loads(ws2.receive_text())
        assert rpc1["method"] == "tools/list"
        ws2.send_text(json.dumps({
            "jsonrpc": "2.0",
            "id": rpc1["id"],
            "result": {"tools": advertised_tools},
        }))
        # Next 2 RPCs: automatic flush of queued `desktop_notify` and `write_file`!
        for _ in range(2):
            call_frame = json.loads(ws2.receive_text())
            assert call_frame["method"] == "tools/call"
            flushed_calls.append(call_frame["params"]["name"])
            ws2.send_text(json.dumps({
                "jsonrpc": "2.0",
                "id": call_frame["id"],
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]},
            }))

    assert set(flushed_calls) == {"desktop_notify", "write_file"}
    assert db.count_queued_machine_tasks(mid) == 0


# ==================== 7. Responsive Banner & JS Syntax Check Across All 10 Routes ====================

def test_mobile_security_banner_and_inline_js_syntax_across_all_10_routes(client):
    # Mobile 375x812 banner stacks vertically (`flex-col items-stretch sm:flex-row`) instead of squeezing text
    pub_chat = client.get("/chat", headers={"Host": "e0aa-35-198-217-98.ngrok-free.app"}).text
    assert "Cảnh báo bảo mật: Tempo đang mở qua tên miền công khai" in pub_chat
    assert "flex-col items-stretch sm:flex-row" in pub_chat

    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary required for JS syntax check"
    script_re = re.compile(r"<script(?![^>]*application/json)[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
    checked_blocks = 0
    for route in ALL_10_ROUTES:
        html_text = client.get(route).text
        for s_idx, match in enumerate(script_re.finditer(html_text)):
            js_code = match.group(1).strip()
            if not js_code:
                continue
            proc = subprocess.run(
                [node_bin, "--check"],
                input=js_code.encode("utf-8"),
                capture_output=True,
            )
            assert proc.returncode == 0, (
                f"JS syntax error on {route} script #{s_idx}: {proc.stderr.decode('utf-8', errors='replace')}"
            )
            checked_blocks += 1
    assert checked_blocks >= 10


def test_installer_direct_url_fallback_when_server_cannot_proxy(client, monkeypatch):
    """When the host can't relay the asset itself, the endpoint returns 502 with
    `direct_url` so the browser downloads straight from the release (no page)."""
    import api.mcp as _mcp
    monkeypatch.setenv("TEMPO_COMPANION_WINDOWS_URL", "https://releases.example.com/TempoCompanion.exe")
    monkeypatch.setattr(_mcp, "find_native_binary", lambda _k: None)
    monkeypatch.setattr(_mcp, "_proxy_remote_binary", lambda *a, **k: None)
    r = client.get("/tempo-local/installer/windows", follow_redirects=False)
    assert r.status_code == 502
    body = r.json()
    assert body["direct_url"] == "https://releases.example.com/TempoCompanion.exe"
    assert body.get("detail")
