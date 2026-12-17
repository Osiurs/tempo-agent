"""Agent runner — executes one activity using LLM + tools in a loop."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from agent.errors import LLMError, translate_llm_error
from agent.llm import get_llm
from agent import tools as tool_registry
from core import db
from core.config import config

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are an automation agent that executes tasks on behalf of the user.

Rules:
- Use the available tools to accomplish the task.
- Be concise. Don't explain what you're going to do unless asked.
- Respond in the same language as the user's prompt (default to friendly, easy-to-understand Vietnamese when the prompt is in Vietnamese).
- If a tool fails, retry once with adjusted args, otherwise report the error clearly.
- When you have finished the task, respond with a short summary and stop.
- Many tools accept an optional `connector_id` (for external accounts like
  Telegram, IMAP, Notion, ...) or `machine_id` (for a user's paired local
  computer). Leave them out if only one is configured — the system auto-picks.
  If the tool errors with "Có N kết nối ... Thêm connector_id" or similar,
  retry with the right id from the error message.
"""


def _current_system_prompt() -> str:
    try:
        tz = ZoneInfo(config.timezone)
    except Exception:
        tz = timezone.utc
    now = datetime.now(tz)
    iso_year, iso_week, _ = now.isocalendar()
    time_line = (
        f"\nCurrent local time: {now.strftime('%Y-%m-%d %H:%M:%S')} "
        f"({now.strftime('%A')}, ISO week {iso_year}-W{iso_week:02d}, timezone {config.timezone}).\n"
    )
    return SYSTEM_PROMPT + time_line


MAX_CHAIN_DEPTH = 3


def _extract_chain_target(activity: dict) -> int | None:
    conds = activity.get("conditions")
    if not isinstance(conds, dict):
        return None
    raw = conds.get("on_success_activity_id")
    if raw in (None, "", 0, "0"):
        return None
    try:
        target = int(raw)
        return target if target > 0 and target != activity.get("id") else None
    except (TypeError, ValueError):
        return None


async def run_activity(activity_id: int, extra_context: dict | None = None) -> dict:
    """Execute a single activity end-to-end. Returns result dict."""
    activity = db.get_activity(activity_id)
    if activity is None:
        raise ValueError(f"Activity {activity_id} not found")
    if not activity["enabled"]:
        return {"status": "skipped", "reason": "Activity đang tắt"}

    # Token budget: if user chose 'block_new' and we're already over for this
    # period, refuse here BEFORE creating an execution row. Keeps the DB clean
    # and the UI message is surfaced directly to whoever triggered the run.
    try:
        from core.token_budget import should_block_new_run
        blocked, reason = should_block_new_run()
        if blocked:
            logger.info("Activity #%s blocked by token budget", activity_id)
            return {"status": "blocked", "reason": reason}
    except Exception:  # noqa: BLE001
        logger.exception("token budget pre-check failed; letting the run proceed")

    # Clean internal chain tracking metadata before exposing prompt context
    ctx = dict(extra_context) if isinstance(extra_context, dict) else {}
    chain_depth = int(ctx.pop("_chain_depth", 0) or 0)
    raw_visited = ctx.pop("_chain_visited", None) or []
    visited = [int(x) for x in raw_visited if str(x).isdigit()]
    prompt_context = ctx if ctx else None

    execution_id = db.create_execution(activity_id, input_data=prompt_context)
    logger.info("Running activity #%s '%s' (exec #%s)", activity_id, activity["name"], execution_id)

    try:
        result = await asyncio.wait_for(
            _agent_loop(activity, execution_id, prompt_context),
            timeout=activity["timeout_seconds"] or config.default_timeout,
        )
        db.finish_execution(
            execution_id, "success",
            output=result["output"], tokens_used=result["tokens"],
        )
        # Token budget enforcement AFTER the run finishes (so this run's tokens
        # are already counted). Sends one alert per period; pauses activities
        # if configured. Never raises — budget bugs must not fail the run.
        try:
            from core.token_budget import check_and_enforce_after_execution
            await check_and_enforce_after_execution(execution_id)
        except Exception:  # noqa: BLE001
            logger.exception("token budget post-check failed")

        out_payload: dict[str, Any] = {"status": "success", "execution_id": execution_id, **result}

        # Optional Activity Chaining: run follow-up activity on success (bounded depth & cycle-safe)
        next_id = _extract_chain_target(activity)
        if next_id and chain_depth < MAX_CHAIN_DEPTH and next_id not in visited and next_id != activity_id:
            next_act = db.get_activity(next_id)
            if next_act and next_act.get("enabled"):
                chain_ctx = {
                    "chained_from_id": activity_id,
                    "chained_from_name": activity["name"],
                    "previous_output": str(result.get("output") or "")[:2000],
                    "_chain_depth": chain_depth + 1,
                    "_chain_visited": [*visited, activity_id],
                }
                chained_res = await run_activity(next_id, extra_context=chain_ctx)
                out_payload["chained"] = {
                    "activity_id": next_id,
                    "name": next_act["name"],
                    "status": chained_res.get("status"),
                    "execution_id": chained_res.get("execution_id"),
                }
        return out_payload
    except asyncio.TimeoutError:
        timeout_val = activity["timeout_seconds"] or config.default_timeout
        user_msg = f"Tác vụ bị dừng vì chạy quá thời gian cho phép ({timeout_val} giây)."
        err = json.dumps(
            {
                "user": user_msg,
                "raw": f"asyncio.TimeoutError after {timeout_val}s",
            },
            ensure_ascii=False,
        )
        db.finish_execution(execution_id, "timeout", error=err)
        logger.warning("Activity #%s timed out", activity_id)
        from agent.alerts import send_failure_alert
        await send_failure_alert(activity_id, activity["name"], "timeout", user_msg)
        return {"status": "timeout", "execution_id": execution_id, "error": user_msg}
    except Exception as exc:  # noqa: BLE001
        translated = translate_llm_error(exc)
        err = json.dumps(translated.to_dict(), ensure_ascii=False)
        db.finish_execution(execution_id, "failed", error=err)
        logger.exception("Activity #%s failed: %s", activity_id, translated.raw)
        from agent.alerts import send_failure_alert
        await send_failure_alert(activity_id, activity["name"], "failed", translated.user_message)
        return {
            "status": "failed",
            "execution_id": execution_id,
            "error": translated.user_message,
        }


async def dry_run_activity(
    prompt: str,
    tools: list[str] | None = None,
    name: str = "Chạy thử xem trước",
    timeout_seconds: int = 60,
) -> dict:
    """Preview an activity draft in-memory without writing rows to activities/executions (TB3)."""
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {"ok": False, "status": "failed", "error": "Vui lòng nhập yêu cầu cho AI trước khi chạy thử.", "actions": []}

    safe_timeout = max(5, min(int(timeout_seconds or 60), 120))
    recorded_actions: list[dict] = []
    draft_activity = {
        "id": 0,
        "name": name or "Chạy thử xem trước",
        "prompt": clean_prompt,
        "tools": list(tools or []),
        "max_retries": 1,
    }
    t0 = time.monotonic()
    try:
        result = await asyncio.wait_for(
            _agent_loop(draft_activity, execution_id=None, extra_context=None, action_sink=recorded_actions),
            timeout=safe_timeout,
        )
        return {
            "ok": True,
            "status": "success",
            "output": result["output"],
            "tokens": result["tokens"],
            "steps": result["steps"],
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "actions": recorded_actions,
        }
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "status": "timeout",
            "error": f"Chạy thử vượt quá thời gian chờ ({safe_timeout} giây).",
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "actions": recorded_actions,
        }
    except Exception as exc:  # noqa: BLE001
        translated = translate_llm_error(exc)
        return {
            "ok": False,
            "status": "failed",
            "error": translated.user_message,
            "raw_error": translated.raw,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "actions": recorded_actions,
        }


_LEGACY_SUFFIX = re.compile(r"__m?\d+$")


def _migrate_legacy_mcp_names(names: list[str]) -> list[str]:
    """Strip per-instance suffixes from legacy tool names.

    v1 registered one tool per (capability, instance): `local_shell_run__m2`,
    `telegram_send_message__3`, `imap_list_inbox__1`. v2 registers one tool
    per capability and routes by a `machine_id` or `connector_id` arg.

    Translate on the fly so activities created on the old scheme keep running
    without manual re-ticking.
    """
    out = []
    for n in names:
        out.append(_LEGACY_SUFFIX.sub("", n))
    seen, result = set(), []
    for n in out:
        if n not in seen:
            seen.add(n)
            result.append(n)
    return result


async def _agent_loop(
    activity: dict,
    execution_id: int | None,
    extra_context: dict | None,
    action_sink: list[dict] | None = None,
) -> dict:
    tool_names = _migrate_legacy_mcp_names(activity["tools"] or [])
    schemas = tool_registry.get_schemas(tool_names) if tool_names else None

    user_prompt = activity["prompt"]
    if extra_context:
        user_prompt += f"\n\nContext:\n{json.dumps(extra_context, ensure_ascii=False, indent=2)}"

    messages: list[dict] = [{"role": "user", "content": user_prompt}]
    total_tokens = 0
    llm = get_llm()
    sys_prompt = _current_system_prompt()
    max_retries = activity.get("max_retries")

    for step in range(config.max_iterations):
        logger.debug("Agent step %s for exec #%s", step, execution_id)
        response = await llm.chat(
            messages=messages,
            tools=schemas,
            system=sys_prompt,
            max_retries=max_retries,
        )
        total_tokens += response.total_tokens

        # No tool calls → done
        if not response.tool_calls:
            return {"output": response.content, "tokens": total_tokens, "steps": step + 1}

        # Append assistant message with tool calls
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": response.content or None}
        assistant_msg["tool_calls"] = [
            {
                "id": tc["id"],
                "type": "function",
                "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], ensure_ascii=False)},
            }
            for tc in response.tool_calls
        ]
        messages.append(assistant_msg)

        # Execute each tool call
        for tc in response.tool_calls:
            start = time.monotonic()
            try:
                result = await tool_registry.execute(tc["name"], tc["arguments"])
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": str(exc)}
                logger.warning("Tool %s failed: %s", tc["name"], exc)
            duration_ms = int((time.monotonic() - start) * 1000)

            if execution_id is not None:
                db.log_action(execution_id, tc["name"], tc["arguments"], result, duration_ms)
            if action_sink is not None:
                action_sink.append({
                    "tool_name": tc["name"],
                    "tool_label": tool_registry.friendly_tool_label(tc["name"]),
                    "arguments": tc["arguments"],
                    "duration_ms": duration_ms,
                    "ok": not (isinstance(result, dict) and result.get("ok") is False),
                })
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": json.dumps(result, ensure_ascii=False, default=str),
            })

    raise LLMError(
        f"AI đã thực hiện tối đa {config.max_iterations} bước mà chưa hoàn thành công việc. "
        f"Hãy viết yêu cầu (Prompt) ngắn gọn và cụ thể hơn.",
        f"Max iterations ({config.max_iterations}) exceeded",
    )
