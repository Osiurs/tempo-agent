"""APScheduler-based engine. Hot-reloads activities from DB."""
from __future__ import annotations

import logging
from datetime import timezone
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger

from agent.runner import run_activity
from core import db
from core.config import config
from scheduler.resolver import is_activity_active_now

logger = logging.getLogger(__name__)


def _resolve_tz():
    try:
        return ZoneInfo(config.timezone)
    except Exception:
        return timezone.utc


def _translate_dow(dow: Any) -> Any:
    """Translate numeric day-of-week from Unix cron convention to APScheduler's.

    Unix cron: 0 or 7 = Sunday, 1 = Monday ... 6 = Saturday.
    APScheduler: 0 = Monday ... 6 = Sunday.

    Named values (mon, tue, …) and `*`/`?` pass through unchanged. Lists,
    ranges (including Sunday-starting ranges like `0-5`) and steps are translated safely.
    """
    if dow is None:
        return dow
    s = str(dow).strip()
    if not s or s in ("*", "?"):
        return s
    if any(c.isalpha() for c in s):
        return s

    def map_num(tok: str) -> str:
        n = int(tok)
        if n < 0 or n > 7:
            raise ValueError(f"day_of_week out of range (0..7): {n}")
        if n in (0, 7):
            return "6"
        return str(n - 1)

    def map_range(tok: str, step: str | None = None) -> str:
        if "-" not in tok:
            mapped = map_num(tok)
            return f"{mapped}/{step}" if step else mapped

        a_str, b_str = tok.split("-", 1)
        ai, bi = int(a_str), int(b_str)
        if not (0 <= ai <= 7 and 0 <= bi <= 7 and ai <= bi):
            raise ValueError(f"Invalid day_of_week range: {tok}")

        if ai == 0:
            if bi in (6, 7):
                return f"0-6/{step}" if step else "0-6"
            if bi == 0:
                return f"6/{step}" if step else "6"
            if step:
                st = int(step)
                days = [0, *range(1, bi + 1)][::st]
                return ",".join(map_num(str(d)) for d in days)
            # Unix 0-bi (Sun + Mon..bi) → APScheduler 0..(bi-1) + 6
            weekday_part = "0" if bi == 1 else f"0-{bi - 1}"
            return f"{weekday_part},6"

        ma = ai - 1
        mb = 6 if bi == 7 else bi - 1
        base_range = f"{ma}-{mb}" if ma <= mb else str(ma)
        return f"{base_range}/{step}" if step else base_range

    out_parts: list[str] = []
    for comma_part in s.split(","):
        part = comma_part.strip()
        if not part:
            continue
        if "/" in part:
            base, step = part.split("/", 1)
            if base in ("*", ""):
                out_parts.append(f"*/{step}")
            else:
                out_parts.append(map_range(base, step=step))
        else:
            out_parts.append(map_range(part))
    return ",".join(out_parts)


def _build_trigger(config_: dict[str, Any]):
    """Build an APScheduler trigger from JSON config.

    Examples:
      {"type": "cron", "hour": 9, "minute": 0, "day_of_week": "mon-fri"}
      {"type": "interval", "seconds": 300}
      {"type": "date", "run_date": "2026-12-20T09:00:00"}
    """
    t = (config_ or {}).get("type")
    rest = {k: v for k, v in (config_ or {}).items() if k != "type"}
    tz = _resolve_tz()

    if t == "cron":
        if "day_of_week" in rest:
            rest["day_of_week"] = _translate_dow(rest["day_of_week"])
        return CronTrigger(timezone=tz, **rest)
    if t == "interval":
        return IntervalTrigger(timezone=tz, **rest)
    if t == "date":
        return DateTrigger(timezone=tz, **rest)
    return None


def get_vacation_state() -> dict:
    """Return {'paused': bool, 'until': str|None} for global Vacation / Pause-All mode."""
    from datetime import datetime
    s = db.get_settings("PAUSE_ALL_")
    active = s.get("PAUSE_ALL_ACTIVE", "0") == "1"
    until = (s.get("PAUSE_ALL_UNTIL") or "").strip() or None
    if active and until:
        try:
            tz = _resolve_tz()
            dt_until = datetime.fromisoformat(until)
            if dt_until.tzinfo is None:
                dt_until = dt_until.replace(tzinfo=tz)
            if datetime.now(tz) >= dt_until:
                db.set_settings({"PAUSE_ALL_ACTIVE": "0", "PAUSE_ALL_UNTIL": ""})
                return {"paused": False, "until": None}
        except Exception:
            pass
    return {"paused": active, "until": until if active else None}


async def _dispatch(activity_id: int) -> None:
    """Called by scheduler. Skip if vacation-paused or outside the parent profile's window."""
    vac = get_vacation_state()
    if vac["paused"]:
        logger.info("Skip activity #%s: global vacation/pause-all mode active", activity_id)
        return
    if not is_activity_active_now(activity_id):
        logger.info("Skip activity #%s: outside profile window", activity_id)
        return
    act = db.get_activity(activity_id)
    is_one_time = bool(act and (act.get("trigger_config") or {}).get("type") == "date")
    await run_activity(activity_id)
    if is_one_time:
        # One-time reminder finished — mark disabled cleanly so it doesn't stay 'active' with 0 future runs
        db.update_activity(activity_id, enabled=False)
        notify_scheduler_reload()


class AgentScheduler:
    def __init__(self, reload_interval: int = 60):
        self._last_tz_name = config.timezone
        self.scheduler = AsyncIOScheduler(timezone=_resolve_tz())
        self.reload_interval = reload_interval
        self.job_map: dict[int, str] = {}
        self._reload_ticks = 0

    @property
    def running(self) -> bool:
        return bool(self.scheduler.running)

    def start(self) -> None:
        set_active_scheduler(self)
        self.reload()
        self.scheduler.add_job(
            self.reload, IntervalTrigger(seconds=self.reload_interval),
            id="_reload", replace_existing=True,
        )
        self.scheduler.start()
        logger.info("Scheduler started (timezone=%s)", config.timezone)

    def shutdown(self) -> None:
        if _active_scheduler is self:
            set_active_scheduler(None)
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    def reload(self) -> None:
        """Pull latest activities from DB and sync jobs."""
        if config.timezone != self._last_tz_name:
            self._last_tz_name = config.timezone
            self.scheduler.timezone = _resolve_tz()

        activities = db.list_activities()
        scheduled = {a["id"]: a for a in activities
                     if a["enabled"] and a["trigger_type"] == "schedule"}
        current = set(self.job_map.keys())
        wanted = set(scheduled.keys())

        # Add new / update existing
        for aid in wanted:
            self._schedule(scheduled[aid])
        # Remove obsolete
        for aid in current - wanted:
            self._remove(aid)

        # Light hourly housekeeping to keep SQLite small on low-end storage
        self._reload_ticks += 1
        if self._reload_ticks % 60 == 1:
            try:
                db.prune_executions(keep_last=1000)
            except Exception:
                pass

    def _schedule(self, activity: dict) -> None:
        try:
            trigger = _build_trigger(activity["trigger_config"] or {})
        except Exception as exc:
            logger.warning("Activity #%s has invalid trigger_config (%s): %s",
                           activity["id"], activity.get("trigger_config"), exc)
            self._remove(activity["id"])
            return
        if trigger is None:
            logger.warning("Activity #%s has unsupported trigger_config", activity["id"])
            self._remove(activity["id"])
            return
        job_id = f"activity_{activity['id']}"
        self.scheduler.add_job(
            _dispatch, trigger=trigger, args=[activity["id"]],
            id=job_id, replace_existing=True, misfire_grace_time=30,
        )
        self.job_map[activity["id"]] = job_id

    def _remove(self, activity_id: int) -> None:
        job_id = self.job_map.pop(activity_id, None)
        if job_id and self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

    def next_runs(self, limit: int = 20) -> list[dict]:
        out = []
        for job in self.scheduler.get_jobs():
            if job.id.startswith("activity_") and job.next_run_time:
                out.append({
                    "activity_id": int(job.id.split("_")[1]),
                    "next_run": job.next_run_time.isoformat(),
                })
        return sorted(out, key=lambda x: x["next_run"])[:limit]


_active_scheduler: AgentScheduler | None = None


def set_active_scheduler(sched: AgentScheduler | None) -> None:
    global _active_scheduler
    _active_scheduler = sched


def get_active_scheduler() -> AgentScheduler | None:
    return _active_scheduler


def is_scheduler_running() -> bool:
    return bool(_active_scheduler and _active_scheduler.running)


def notify_scheduler_reload() -> None:
    """Trigger an immediate scheduler sync if a scheduler is active in this process."""
    if _active_scheduler is not None:
        try:
            _active_scheduler.reload()
        except Exception:
            logger.exception("Immediate scheduler reload failed")
