"""Execution-scoped context variables for running activities."""
from __future__ import annotations

from contextvars import ContextVar

# Tracks the currently executing activity_id and execution_id in async/thread tasks.
current_activity_id: ContextVar[int | None] = ContextVar("current_activity_id", default=None)
current_execution_id: ContextVar[int | None] = ContextVar("current_execution_id", default=None)
