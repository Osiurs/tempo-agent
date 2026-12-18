"""Tests for the LLM error translator and the stored-error parser."""
from __future__ import annotations

import json
import socket

import httpx
import pytest

from agent.errors import LLMError, STATUS_MESSAGES, translate_http_status, translate_llm_error
from api.web import _parse_error
from tools.connectors.testing import _normalize_failure


def _make_status_error(status: int, body: str = "", url: str = "https://example.com/v1") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


# ---- translate_llm_error ----


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_translate_status_codes(status):
    exc = _make_status_error(status, body="oops")
    err = translate_llm_error(exc)
    assert isinstance(err, LLMError)
    assert err.status == status
    assert err.user_message == STATUS_MESSAGES[status]
    assert f"HTTP {status}" in err.raw
    assert "oops" in err.raw


def test_translate_unknown_status_gets_generic_message():
    exc = _make_status_error(418, body="I'm a teapot")
    err = translate_llm_error(exc)
    assert err.status == 418
    assert "418" in err.user_message
    assert "teapot" in err.raw


def test_translate_timeout():
    err = translate_llm_error(httpx.ReadTimeout("slow"))
    assert "thời gian" in err.user_message.lower() or "chậm" in err.user_message.lower()
    assert err.status is None


def test_translate_network_error():
    err = translate_llm_error(httpx.ConnectError("refused"))
    assert "kết nối" in err.user_message.lower()


def test_translate_passthrough_llm_error():
    original = LLMError("pre-translated", "raw", status=503)
    assert translate_llm_error(original) is original


def test_llm_error_to_dict():
    err = LLMError("friendly", "raw body", status=503)
    d = err.to_dict()
    assert d == {"user": "friendly", "raw": "raw body", "status": 503}


# ---- stored-error parser ----


def test_parse_error_json_roundtrip():
    stored = json.dumps({"user": "Hết hạn mức", "raw": "HTTP 429", "status": 429})
    parsed = _parse_error(stored)
    assert parsed == {"user": "Hết hạn mức", "raw": "HTTP 429", "status": 429}


def test_parse_error_plain_string_backward_compat():
    """Pre-fix executions stored raw strings; those should still render as both fields."""
    stored = "Execution timed out"
    parsed = _parse_error(stored)
    assert parsed["user"] == "Execution timed out"
    assert parsed["raw"] == "Execution timed out"
    assert parsed["status"] is None


def test_parse_error_empty_and_none():
    assert _parse_error(None)["user"] == ""
    assert _parse_error("")["user"] == ""


def test_parse_error_malformed_json_falls_back_to_raw():
    stored = "{ not: json"
    parsed = _parse_error(stored)
    assert parsed["user"] == stored
    assert parsed["raw"] == stored


# ---- bare-socket and OS-level errors (the "Test kết nối" path) ----


def test_translate_dns_failure():
    """A mistyped host surfaces as socket.gaierror from IMAP/SMTP/notification tests."""
    # The real gaierror from `getaddrinfo` has errno=-2 on Linux. Construct the same.
    exc = socket.gaierror(-2, "Name or service not known")
    err = translate_llm_error(exc)
    assert "tên miền" in err.user_message.lower() or "host" in err.user_message.lower()
    assert "gaierror" in err.raw
    assert "-2" in err.raw or "Name or service not known" in err.raw


def test_translate_connection_refused():
    err = translate_llm_error(ConnectionRefusedError("refused"))
    assert "từ chối" in err.user_message.lower() or "refused" in err.user_message.lower()


def test_translate_os_error_fallback():
    """Generic OSError (unknown errno) still gets a sensible message."""
    err = translate_llm_error(OSError(99, "cannot assign requested address"))
    assert "mạng" in err.user_message.lower() or "lỗi" in err.user_message.lower()


# ---- translate_http_status ----


@pytest.mark.parametrize("status,body", [
    (401, '{"error":"Invalid key"}'),
    (429, "Rate limited"),
    (503, "Service unavailable"),
])
def test_translate_http_status(status, body):
    err = translate_http_status(status, body=body, url="https://example.com/v1")
    assert err.status == status
    assert err.user_message == STATUS_MESSAGES[status]
    assert f"HTTP {status}" in err.raw
    assert body in err.raw


# ---- connectors.testing._normalize_failure ----


def test_normalize_success_passes_through():
    original = {"ok": True, "info": "mailbox has 42 messages"}
    assert _normalize_failure(original) is original


def test_normalize_http_status_translates_to_friendly():
    """Connector returns raw body + status — the dispatcher must translate with connector wording (not LLM/model wording)."""
    from tools.connectors.testing import CONNECTOR_STATUS_MESSAGES
    raw = {"ok": False, "status": 401, "error": '{"message":"bad token"}'}
    out = _normalize_failure(raw)
    assert out["ok"] is False
    assert out["status"] == 401
    assert out["error"] == CONNECTOR_STATUS_MESSAGES[401]
    assert "HTTP 401" in out["raw"]
    assert "bad token" in out["raw"]

    out_404 = _normalize_failure({"ok": False, "status": 404, "error": "Not Found"}, ctype="telegram")
    assert "model không tồn tại" not in out_404["error"].lower()
    assert "telegram" in out_404["error"].lower()


def test_normalize_application_error_kept_but_raw_mirrored():
    """Connector-level errors like 'Thiếu chat_id' are already user-friendly — keep them."""
    raw = {"ok": False, "error": "Thiếu chat_id"}
    out = _normalize_failure(raw)
    assert out["error"] == "Thiếu chat_id"
    assert out["raw"] == "Thiếu chat_id"
