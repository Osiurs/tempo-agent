"""Token budget: limit how many LLM tokens the agent can spend per period.

Design:
- Storage: all config lives in the generic `settings` table (TOKEN_BUDGET_*)
  so we do not have to migrate the DB schema. The list of "paused by budget"
  activity IDs is persisted as JSON there too.
- Period boundaries are computed in the user's configured timezone (so "hôm
  nay" matches what they see), but the executions table stores UTC strings
  so we convert the boundary to UTC-naive text for the SQL comparison.
- Enforcement is async-safe: `check_and_enforce_budget` is called from the
  runner right after a finished execution. If we just crossed the threshold,
  we send ONE alert per period (dedup key = period label) and, if the user
  picked "auto_pause", disable every currently-enabled activity.
- We never re-enable activities automatically; the user hits "Mở lại các
  việc đã tạm dừng" from the Dashboard banner. That way they confirm their
  key / top-up is sorted before 24/7 cron jobs resume.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from core import db
from core.config import config

logger = logging.getLogger(__name__)

# ---------- Config keys ----------
K_LIMIT = "TOKEN_BUDGET_LIMIT"
K_PERIOD = "TOKEN_BUDGET_PERIOD"       # day | week | month
K_ACTION = "TOKEN_BUDGET_ACTION"       # off | alert_only | auto_pause | block_new
K_PAUSED = "TOKEN_BUDGET_PAUSED_IDS"   # JSON array
K_ALERTED = "TOKEN_BUDGET_ALERTED_FOR"  # period label we last alerted on

# Actions / periods (constants so Setup/UI/API all agree)
ACTIONS = ("off", "alert_only", "auto_pause", "block_new")
PERIODS = ("day", "week", "month")

PeriodType = Literal["day", "week", "month"]
ActionType = Literal["off", "alert_only", "auto_pause", "block_new"]

PERIOD_LABELS_VI = {"day": "hôm nay", "week": "tuần này", "month": "tháng này"}


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(config.timezone)
    except Exception:  # noqa: BLE001
        return ZoneInfo("UTC")


def _now_local() -> datetime:
    return datetime.now(_tz())


def _period_start_local(period: PeriodType, now: datetime | None = None) -> datetime:
    """Start of the current period in the user's local timezone (tz-aware)."""
    now = now or _now_local()
    if period == "day":
        return datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    if period == "week":
        # Monday-start, matches ISO + Vietnamese convention
        d = now.date() - timedelta(days=now.weekday())
        return datetime.combine(d, time.min, tzinfo=now.tzinfo)
    if period == "month":
        return datetime(now.year, now.month, 1, tzinfo=now.tzinfo)
    raise ValueError(f"Unknown period: {period}")


def _period_label(period: PeriodType, now: datetime | None = None) -> str:
    """Stable identifier of the current period — used as dedup key for alerts."""
    now = now or _now_local()
    if period == "day":
        return now.strftime("%Y-%m-%d")
    if period == "week":
        iso_year, iso_week, _ = now.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    if period == "month":
        return now.strftime("%Y-%m")
    raise ValueError(f"Unknown period: {period}")


def _to_utc_sql(dt: datetime) -> str:
    """Convert tz-aware local datetime to the exact text format stored in
    executions.started_at (UTC, no timezone suffix — SQLite datetime('now'))."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---------- Config read/write ----------

def get_config() -> dict:
    """Return budget settings with sane defaults (feature off by default)."""
    s = db.get_settings("TOKEN_BUDGET_")
    try:
        limit = int(s.get(K_LIMIT, "0") or "0")
    except (TypeError, ValueError):
        limit = 0
    period = s.get(K_PERIOD, "day")
    if period not in PERIODS:
        period = "day"
    action = s.get(K_ACTION, "off")
    if action not in ACTIONS:
        action = "off"
    try:
        paused_ids = json.loads(s.get(K_PAUSED, "[]") or "[]")
        if not isinstance(paused_ids, list):
            paused_ids = []
        paused_ids = [int(x) for x in paused_ids if str(x).lstrip("-").isdigit()]
    except (json.JSONDecodeError, TypeError, ValueError):
        paused_ids = []
    return {
        "limit": limit,
        "period": period,
        "action": action,
        "paused_ids": paused_ids,
        "alerted_for": s.get(K_ALERTED, ""),
        "enabled": action != "off" and limit > 0,
    }


def save_config(*, limit: int | None = None, period: str | None = None, action: str | None = None) -> None:
    """Persist budget fields that are provided. Partial updates OK."""
    values: dict[str, str] = {}
    if limit is not None:
        values[K_LIMIT] = str(max(0, int(limit)))
    if period is not None:
        if period not in PERIODS:
            raise ValueError(f"period must be one of {PERIODS}")
        values[K_PERIOD] = period
    if action is not None:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}")
        values[K_ACTION] = action
    if values:
        db.set_settings(values)


# ---------- Usage calculation ----------

def calculate_usage(cfg: dict | None = None) -> dict:
    """Return current-period usage snapshot:
    {used, limit, pct, period, period_label_vi, period_start, enabled,
     exceeded, action}. Always safe to call."""
    cfg = cfg or get_config()
    period: PeriodType = cfg["period"]
    limit: int = cfg["limit"]
    start_local = _period_start_local(period)
    cutoff = _to_utc_sql(start_local)

    with db.connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(tokens_used), 0) AS total "
            "FROM executions WHERE started_at >= ?",
            (cutoff,),
        ).fetchone()
        chat_tokens = 0
        try:
            chat_row = conn.execute(
                "SELECT COALESCE(SUM(tokens_used), 0) AS total "
                "FROM chat_messages WHERE created_at >= ?",
                (cutoff,),
            ).fetchone()
            chat_tokens = int(chat_row["total"] or 0) if chat_row else 0
        except Exception:  # noqa: BLE001
            chat_tokens = 0
    used = int(row["total"] or 0) + chat_tokens

    pct = (used / limit * 100.0) if limit > 0 else 0.0
    return {
        "used": used,
        "limit": limit,
        "pct": round(pct, 1),
        "period": period,
        "period_label_vi": PERIOD_LABELS_VI[period],
        "period_start": start_local.isoformat(),
        "enabled": cfg["enabled"],
        "action": cfg["action"],
        "exceeded": limit > 0 and used >= limit,
    }


# ---------- Enforcement ----------

def should_block_new_run() -> tuple[bool, str]:
    """Called before starting an execution (both scheduled and 'Chạy ngay').
    Returns (block?, friendly_reason). Only blocks when action == 'block_new'
    AND we're already over budget."""
    cfg = get_config()
    if not cfg["enabled"] or cfg["action"] != "block_new":
        return False, ""
    usage = calculate_usage(cfg)
    if not usage["exceeded"]:
        return False, ""
    msg = (
        f"Đã dùng {usage['used']:,} / {usage['limit']:,} token "
        f"{usage['period_label_vi']} — vượt hạn mức đã đặt, "
        "các lần chạy mới bị tạm chặn. Nâng hạn mức hoặc đợi sang kỳ sau."
    ).replace(",", " ")
    return True, msg


async def check_and_enforce_after_execution(execution_id: int | None = None) -> dict:
    """Called from the runner after each finished execution. If we JUST
    crossed the threshold, send ONE alert per period and apply the chosen
    enforcement action. Safe to call many times — dedup on period label.
    Returns a short report dict for logging/tests."""
    cfg = get_config()
    if not cfg["enabled"]:
        return {"action_taken": "none", "reason": "disabled"}
    usage = calculate_usage(cfg)
    if not usage["exceeded"]:
        return {"action_taken": "none", "reason": "under_limit", "usage": usage}

    period_lbl = _period_label(cfg["period"])
    already_alerted = (cfg.get("alerted_for") or "") == period_lbl
    if already_alerted:
        return {"action_taken": "none", "reason": "already_alerted_this_period", "usage": usage}

    # Mark as alerted FIRST so a race in another worker doesn't double-alert.
    db.set_settings({K_ALERTED: period_lbl})

    # Pause activities if requested.
    paused_now: list[int] = []
    if cfg["action"] == "auto_pause":
        with db.connect() as conn:
            rows = conn.execute("SELECT id FROM activities WHERE enabled = 1").fetchall()
        paused_now = [int(r["id"]) for r in rows]
        if paused_now:
            with db.connect() as conn:
                conn.execute(
                    f"UPDATE activities SET enabled = 0, updated_at = datetime('now') "
                    f"WHERE id IN ({','.join('?' * len(paused_now))})",
                    paused_now,
                )
            db.set_settings({K_PAUSED: json.dumps(paused_now)})
            try:
                from scheduler.engine import notify_scheduler_reload
                notify_scheduler_reload()
            except Exception:  # noqa: BLE001
                logger.exception("notify_scheduler_reload failed after budget pause")

    # Fire the friendly alert on whatever channel the user picked.
    try:
        from agent.alerts import send_failure_alert
        channel_hint = (
            "Đã tạm dừng tất cả việc tự động — "
            if cfg["action"] == "auto_pause"
            else (
                "Mọi lần chạy mới sẽ bị tạm chặn — "
                if cfg["action"] == "block_new"
                else "Chỉ cảnh báo, các việc vẫn chạy — "
            )
        )
        msg = (
            f"Hạn mức token đã vượt: {usage['used']:,} / {usage['limit']:,} token "
            f"{usage['period_label_vi']}. {channel_hint}"
            "mở trang Cài đặt → Hạn mức AI để điều chỉnh."
        ).replace(",", " ")
        # execution_id is optional; alerts expects (activity_id, name, status, user_msg)
        await send_failure_alert(0, "Hạn mức token", "budget_exceeded", msg)
    except Exception:  # noqa: BLE001
        logger.exception("send_failure_alert failed for budget exceed")

    return {
        "action_taken": cfg["action"],
        "reason": "just_crossed_threshold",
        "paused_count": len(paused_now),
        "usage": usage,
    }


def resume_paused_activities() -> dict:
    """User-triggered: re-enable all activities that were auto-paused by the
    budget enforcer, and clear the stored list + alert dedup. Safe no-op if
    nothing was paused."""
    cfg = get_config()
    paused_ids = cfg["paused_ids"]
    restored = 0
    if paused_ids:
        with db.connect() as conn:
            cur = conn.execute(
                f"UPDATE activities SET enabled = 1, updated_at = datetime('now') "
                f"WHERE id IN ({','.join('?' * len(paused_ids))})",
                paused_ids,
            )
            restored = cur.rowcount or 0
        try:
            from scheduler.engine import notify_scheduler_reload
            notify_scheduler_reload()
        except Exception:  # noqa: BLE001
            logger.exception("notify_scheduler_reload failed after resume")
    # Always clear the list + alert marker so the next overrun triggers afresh
    db.set_settings({K_PAUSED: "[]", K_ALERTED: ""})
    return {"restored": restored, "ids": paused_ids}
