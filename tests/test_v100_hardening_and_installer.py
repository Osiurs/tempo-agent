"""v1.0.0 hardening + installer-UX fixes.

Covers the issues found in review + QA report round 2:
- doc_reader: XML entity-expansion (billion-laughs / XXE) rejection and bounded
  zlib inflate (PDF decompression-bomb guard).
- /chat markdown: links with stray spaces inside `]( url )` now render.
- /ws/mcp pairing: per-IP brute-force throttle on failed 6-digit code attempts.
- Companion installer: download resolves to GitHub Releases by default and the
  no-binary fallback message stays non-technical (no pip / GitHub Actions jargon).
"""
from __future__ import annotations

import asyncio
import io
import zipfile
import zlib

import pytest

from tools import doc_reader


# ==================== doc_reader: XML bomb / XXE rejection ====================

def _docx_with_document_xml(document_xml: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


def test_docx_with_doctype_entity_is_rejected_not_expanded():
    """A .docx whose document.xml declares a DTD/ENTITY (billion-laughs vector)
    must be refused outright rather than fed to the expat entity expander."""
    malicious = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE lolz [<!ENTITY lol "lololol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:body><w:p><w:r><w:t>&lol2;</w:t></w:r></w:p></w:body></w:document>'
    )
    res = doc_reader.extract_document_bytes(_docx_with_document_xml(malicious), "bom.docx")
    assert res["ok"] is False
    assert "DTD" in res["error"] or "ENTITY" in res["error"] or "bom" in res["error"].lower()


def test_clean_docx_still_parses_after_hardening():
    clean = (
        b'<?xml version="1.0"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:body><w:p><w:r><w:t>Xin chao Tempo</w:t></w:r></w:p></w:body></w:document>'
    )
    res = doc_reader.extract_document_bytes(_docx_with_document_xml(clean), "ok.docx")
    assert res["ok"] is True
    assert "Xin chao Tempo" in res["content"]


def test_bounded_inflate_blocks_decompression_bomb():
    """A small compressed blob that expands past the ceiling must raise, not
    allocate gigabytes."""
    bomb = zlib.compress(b"A" * (doc_reader._MAX_UNZIPPED_XML_BYTES + 4096))
    assert len(bomb) < 100_000  # tiny on the wire
    with pytest.raises(ValueError):
        doc_reader._bounded_inflate(bomb)


def test_bounded_inflate_returns_small_payload_intact():
    data = zlib.compress(b"hello world")
    assert doc_reader._bounded_inflate(data) == b"hello world"


# ==================== /chat markdown: spaced link renders ====================

def test_markdown_link_with_spaces_inside_parens_renders():
    from api.web import _output_md
    md = "Xong! [Tải bảng Excel]( /api/files/download?path=exports/lich-trinh.xlsx )"
    html = str(_output_md(md))
    assert "<a " in html
    assert 'href="/api/files/download?path=exports/lich-trinh.xlsx"' in html
    # The raw markdown text must not leak through unrendered.
    assert "](" not in html


def test_markdown_link_without_spaces_still_renders():
    from api.web import _output_md
    html = str(_output_md("[Mở máy tính](/machines)"))
    assert '<a ' in html and 'href="/machines"' in html


# ==================== /ws/mcp pairing brute-force throttle ====================

def test_pair_code_bruteforce_is_rate_limited_per_ip():
    from api import mcp as mcp_mod
    ip = "203.0.113.77"
    mcp_mod._reset_pair_failures(ip)
    assert mcp_mod._pair_rate_limited(ip) is False
    for _ in range(mcp_mod._PAIR_FAIL_LIMIT):
        mcp_mod._record_pair_failure(ip)
    assert mcp_mod._pair_rate_limited(ip) is True
    # A successful auth from that IP clears the counter.
    mcp_mod._reset_pair_failures(ip)
    assert mcp_mod._pair_rate_limited(ip) is False


def test_pair_failure_tracking_is_bounded_in_memory():
    from api import mcp as mcp_mod
    for i in range(mcp_mod._MAX_TRACKED_PAIR_IPS + 200):
        mcp_mod._record_pair_failure(f"10.9.{i // 256}.{i % 256}")
    assert len(mcp_mod._pair_fail) <= mcp_mod._MAX_TRACKED_PAIR_IPS


# ==================== Companion installer resolution & fallback ====================

def test_installer_urls_default_to_github_releases(monkeypatch):
    from api import mcp as mcp_mod
    for var in ("TEMPO_COMPANION_WINDOWS_URL", "TEMPO_COMPANION_MACOS_URL",
                "TEMPO_COMPANION_LINUX_URL", "TEMPO_COMPANION_RELEASES_URL",
                "TEMPO_COMPANION_REPO"):
        monkeypatch.delenv(var, raising=False)
    urls = mcp_mod.configured_installer_urls()
    assert urls["windows"].startswith("https://github.com/")
    assert urls["windows"].endswith("/releases/latest/download/TempoCompanion.exe")
    assert "releases/latest/download" in urls["macos"]
    assert "releases/latest/download" in urls["linux"]


def test_installer_repo_override_and_disable(monkeypatch):
    from api import mcp as mcp_mod
    monkeypatch.setenv("TEMPO_COMPANION_REPO", "acme/forked-tempo")
    urls = mcp_mod.configured_installer_urls()
    assert urls["windows"] == "https://github.com/acme/forked-tempo/releases/latest/download/TempoCompanion.exe"
    # Empty repo disables the GitHub default entirely.
    monkeypatch.setenv("TEMPO_COMPANION_REPO", "")
    urls2 = mcp_mod.configured_installer_urls()
    assert urls2["windows"] == ""


def test_per_os_env_url_takes_priority(monkeypatch):
    from api import mcp as mcp_mod
    monkeypatch.setenv("TEMPO_COMPANION_WINDOWS_URL", "https://cdn.example.com/Tempo.exe")
    monkeypatch.delenv("TEMPO_COMPANION_REPO", raising=False)
    urls = mcp_mod.configured_installer_urls()
    assert urls["windows"] == "https://cdn.example.com/Tempo.exe"


def test_installer_fallback_message_is_non_technical(monkeypatch):
    from fastapi import HTTPException
    from api import mcp as mcp_mod
    # Disable both local binaries and the GitHub default so the fallback fires.
    monkeypatch.setenv("TEMPO_COMPANION_REPO", "")
    monkeypatch.setattr(mcp_mod, "find_native_binary", lambda _k: None)
    with pytest.raises(HTTPException) as ei:
        mcp_mod.download_native_companion_binary("windows")
    detail = ei.value.detail
    assert "pip" not in detail.lower()
    assert "github actions" not in detail.lower()
    assert ".bat" in detail or "1 chạm" in detail or "bấm đúp" in detail


def test_proxy_remote_binary_streams_or_reports_missing(monkeypatch):
    """The installer is piped through our server (direct download, same origin);
    a missing upstream asset returns None so the caller shows a friendly message
    rather than bouncing the user to GitHub's 404 page."""
    import httpx
    from api import mcp as mcp_mod

    class _FakeResp:
        def __init__(self, status, body=b""):
            self.status_code = status
            self._body = body
            self.headers = {"content-length": str(len(body))} if body else {}
            self.closed = False

        def iter_bytes(self, n=65536):
            for i in range(0, len(self._body), n):
                yield self._body[i:i + n]

        def close(self):
            self.closed = True

    class _FakeClient:
        def __init__(self, resp):
            self._resp = resp
            self.closed = False

        def build_request(self, method, url):
            return (method, url)

        def send(self, req, stream=False):
            return self._resp

        def close(self):
            self.closed = True

    # 200 -> streamed back with an attachment disposition, never a redirect.
    ok_resp = _FakeResp(200, b"MZ-BINARY-PAYLOAD")
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: _FakeClient(ok_resp))
    streamed = mcp_mod._proxy_remote_binary(
        "https://github.com/x/releases/latest/download/TempoCompanion.exe",
        "TempoCompanion.exe", "application/octet-stream")
    assert streamed is not None

    async def _drain(ait):
        out = b""
        async for chunk in ait:
            out += chunk
        return out

    body = asyncio.run(_drain(streamed.body_iterator))
    assert body == b"MZ-BINARY-PAYLOAD"
    assert 'filename="TempoCompanion.exe"' in streamed.headers["content-disposition"]

    # 404 upstream -> None (caller renders the friendly in-app fallback).
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: _FakeClient(_FakeResp(404)))
    assert mcp_mod._proxy_remote_binary("https://x/missing.exe", "f.exe", "application/octet-stream") is None

    # Connection error -> None, not an exception leaking to the user.
    class _BoomClient:
        def __init__(self, *a, **k): ...
        def build_request(self, *a, **k): return ("GET", "x")
        def send(self, *a, **k): raise httpx.ConnectError("boom")
        def close(self): ...

    monkeypatch.setattr(httpx, "Client", lambda *a, **k: _BoomClient())
    assert mcp_mod._proxy_remote_binary("https://x/down.exe", "f.exe", "application/octet-stream") is None
