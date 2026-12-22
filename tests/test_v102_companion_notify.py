"""v1.0.2 — Windows desktop-notification reliability.

The companion reported "sent" for desktop_notify yet no toast appeared: the
WinRT toast (AppUserModelID 'Windows PowerShell') is dropped silently while
PowerShell still exits 0. Fix: raise the notification through the already
registered System Tray icon's balloon (Shell_NotifyIcon) first, and only fall
back to the WinRT toast. These tests lock that ordering without needing a real
display or pystray backend.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

_TEMPO_LOCAL_ROOT = Path(__file__).resolve().parent.parent / "tempo-local"
if str(_TEMPO_LOCAL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEMPO_LOCAL_ROOT))

from tempo_local import companion as comp  # noqa: E402
from tempo_local.tools import notify as tools_notify  # noqa: E402


class _FakeTray:
    def __init__(self):
        self.calls = []

    def notify(self, message, title=None):
        self.calls.append((message, title))


@pytest.fixture(autouse=True)
def _reset_tray(monkeypatch):
    monkeypatch.setattr(comp, "_ACTIVE_TRAY", None, raising=False)
    yield


# ==================== companion._notify_via_tray ====================

def test_notify_via_tray_false_without_tray():
    assert comp._notify_via_tray("T", "B") is False


def test_notify_via_tray_uses_balloon(monkeypatch):
    tray = _FakeTray()
    monkeypatch.setattr(comp, "_ACTIVE_TRAY", tray)
    assert comp._notify_via_tray("Tiêu đề", "Nội dung") is True
    # pystray signature is notify(message, title)
    assert tray.calls == [("Nội dung", "Tiêu đề")]


def test_notify_via_tray_falls_back_on_body_only(monkeypatch):
    tray = _FakeTray()
    monkeypatch.setattr(comp, "_ACTIVE_TRAY", tray)
    assert comp._notify_via_tray("Chỉ tiêu đề", "") is True
    assert tray.calls == [("Chỉ tiêu đề", "Chỉ tiêu đề")]


def test_notify_via_tray_swallows_pystray_error(monkeypatch):
    class _Boom:
        def notify(self, *a, **k):
            raise RuntimeError("pystray refused")

    monkeypatch.setattr(comp, "_ACTIVE_TRAY", _Boom())
    assert comp._notify_via_tray("T", "B") is False


# ==================== companion._desktop_notify (Windows) ====================

def test_desktop_notify_windows_prefers_tray_no_powershell(monkeypatch):
    tray = _FakeTray()
    monkeypatch.setattr(comp, "_ACTIVE_TRAY", tray)
    monkeypatch.setattr(comp.sys, "platform", "win32")

    async def _boom(*a, **k):
        raise AssertionError("PowerShell must not be spawned when the tray works")

    monkeypatch.setattr(comp.asyncio, "create_subprocess_exec", _boom)
    res = asyncio.run(comp._desktop_notify({"title": "Xin chào", "body": "Thế giới"}))
    assert res == {"ok": True}
    assert tray.calls == [("Thế giới", "Xin chào")]


def test_desktop_notify_windows_falls_back_when_no_tray(monkeypatch):
    # No tray -> must attempt the PowerShell WinRT path (spawn is reached).
    monkeypatch.setattr(comp, "_ACTIVE_TRAY", None)
    monkeypatch.setattr(comp.sys, "platform", "win32")
    monkeypatch.setattr(comp.shutil, "which", lambda _n: r"C:\powershell.exe")

    spawned = {"hit": False}

    class _FakeProc:
        async def wait(self):
            return 0

    async def _fake_spawn(*a, **k):
        spawned["hit"] = True
        return _FakeProc()

    monkeypatch.setattr(comp.asyncio, "create_subprocess_exec", _fake_spawn)
    res = asyncio.run(comp._desktop_notify({"title": "T", "body": "B"}))
    assert res == {"ok": True}
    assert spawned["hit"] is True


def test_desktop_notify_missing_title_rejected():
    res = asyncio.run(comp._desktop_notify({"title": "", "body": "x"}))
    assert res["ok"] is False


# ==================== tools/notify._notify_via_tray ====================

def test_ws_handshake_status_parses_http_code():
    assert comp._ws_handshake_status(Exception("server rejected WebSocket connection: HTTP 404")) == 404
    assert comp._ws_handshake_status(Exception("... HTTP 403 ...")) == 403
    assert comp._ws_handshake_status(Exception("connection reset by peer")) is None

    class _Exc(Exception):
        status_code = 410

    assert comp._ws_handshake_status(_Exc("gone")) == 410


def test_tools_notify_via_tray_reads_companion_active_tray(monkeypatch):
    tray = _FakeTray()
    monkeypatch.setattr(comp, "_ACTIVE_TRAY", tray)
    assert tools_notify._notify_via_tray("Tên", "Thân") is True
    assert tray.calls == [("Thân", "Tên")]

    monkeypatch.setattr(comp, "_ACTIVE_TRAY", None)
    assert tools_notify._notify_via_tray("Tên", "Thân") is False
