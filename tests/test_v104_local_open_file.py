"""v1.0.4 — Companion can OPEN a local file/folder with the default app.

The assistant previously replied "chưa có công cụ khởi chạy trực tiếp tệp cục
bộ" when the user asked to open a file already on their computer. This adds a
`local_open_file` companion tool (document/image/folder, default app only),
strictly inside allowed folders and refusing executables/scripts so a
"mở tài liệu" request can never turn into code execution.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import types
from pathlib import Path

import pytest

_TEMPO_LOCAL_ROOT = Path(__file__).resolve().parent.parent / "tempo-local"
if str(_TEMPO_LOCAL_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEMPO_LOCAL_ROOT))

from tempo_local import companion as comp  # noqa: E402
from tempo_local import tools as local_tools  # noqa: E402


@pytest.fixture()
def sandbox(monkeypatch):
    d = Path(tempfile.mkdtemp()).resolve()
    # Never actually launch anything during tests.
    monkeypatch.setattr(comp.subprocess, "Popen", lambda *a, **k: types.SimpleNamespace())
    monkeypatch.setattr(comp.os, "startfile", lambda p: None, raising=False)
    return d


def test_open_file_spec_and_label_registered():
    assert any(t["name"] == "open_file" for t in comp.TOOLS_SPEC)
    assert "open_file" in [t["name"] for t in local_tools.public_specs()]
    from agent.tools import FRIENDLY_TOOL_LABELS
    assert "local_open_file" in FRIENDLY_TOOL_LABELS


def test_open_file_opens_document_inside_allowed_root(sandbox):
    doc = sandbox / "tech-2026-12-22.doc"
    doc.write_text("x", encoding="utf-8")
    res = comp._open_file({"path": str(doc)}, [sandbox])
    assert res["ok"] is True
    assert res["kind"] == "file"


def test_open_file_opens_folder(sandbox):
    res = comp._open_file({"path": str(sandbox)}, [sandbox])
    assert res["ok"] is True
    assert res["kind"] == "dir"


def test_open_file_rejects_path_outside_allowed_roots(sandbox):
    assert comp._open_file({"path": "/etc/hosts"}, [sandbox])["ok"] is False


def test_open_file_rejects_missing_target(sandbox):
    assert comp._open_file({"path": str(sandbox / "nope.md")}, [sandbox])["ok"] is False


def test_open_file_refuses_executables_and_scripts(sandbox):
    for ext in (".exe", ".bat", ".ps1", ".sh", ".lnk", ".msi"):
        p = sandbox / f"danger{ext}"
        p.write_text("x", encoding="utf-8")
        res = comp._open_file({"path": str(p)}, [sandbox])
        assert res["ok"] is False, f"{ext} should be refused"


def test_open_file_refuses_secret_files(sandbox):
    env = sandbox / ".env"
    env.write_text("LLM_API_KEY=secret", encoding="utf-8")
    assert comp._open_file({"path": str(env)}, [sandbox])["ok"] is False


def test_dispatch_routes_open_file(sandbox):
    doc = sandbox / "a.md"
    doc.write_text("hi", encoding="utf-8")
    res = asyncio.run(comp.dispatch_tool_call("open_file", {"path": str(doc)}, [sandbox]))
    assert res["ok"] is True
