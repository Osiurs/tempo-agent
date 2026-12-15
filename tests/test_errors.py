"""Tests for the LLM error translator and the stored-error parser."""
from __future__ import annotations

import json

import httpx
import pytest

from agent.errors import LLMError, STATUS_MESSAGES, translate_llm_error
from api.web import _parse_error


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
