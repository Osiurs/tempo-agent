"""Execution-scoped context variables for running activities."""
from __future__ import annotations

from contextvars import ContextVar

# Tracks the currently executing activity_id and execution_id in async/thread tasks.
current_activity_id: ContextVar[int | None] = ContextVar("current_activity_id", default=None)
current_execution_id: ContextVar[int | None] = ContextVar("current_execution_id", default=None)
# True when running an interactive persisted Conversational Assistant turn (/chat or 2-way Telegram).
in_assistant_chat: ContextVar[bool] = ContextVar("in_assistant_chat", default=False)
