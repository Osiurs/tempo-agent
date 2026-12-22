"""Shared pytest fixtures.

Autouse reset of process-global state that would otherwise leak between
test files. The /ws/mcp pairing brute-force throttle keys failures per
client IP, and every Starlette ``TestClient`` shares one synthetic IP, so
wrong-code attempts from unrelated test files can accumulate within the
60s window and trip the limiter for a later legitimate pairing test. We
clear it before and after every test to keep the suite order-independent.
"""
from __future__ import annotations

import pytest

from api import mcp as _mcp


@pytest.fixture(autouse=True)
def _reset_pair_throttle():
    _mcp.reset_pair_failures_all()
    yield
    _mcp.reset_pair_failures_all()
