"""APScheduler-based engine. Hot-reloads activities from DB."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger

from agent.runner import run_activity
from core import db
from core.config import config
from scheduler.resolver import is_activity_active_now

logger = logging.getLogger(__name__)


def _translate_dow(dow: Any) -> Any:
    """Translate numeric day-of-week from Unix cron convention to APScheduler's.

    Unix cron: 0 or 7 = Sunday, 1 = Monday ... 6 = Saturday.
    APScheduler: 0 = Monday ... 6 = Sunday.

    The UI, activity_templates and user-facing cron strings all use the Unix
    convention, so without this translation `day_of_week="1-5"` (Mon-Fri Unix)
    would fire Tue-Sat, and `"0"` (Sunday) would fire Monday — an off-by-one.

    Named values (mon, tue, …) and `*`/`?` pass through unchanged. Lists,
    ranges and steps are translated component by component.
    """
    if dow is None:
        return dow
    s = str(dow).strip()
    if not s or s in ("*", "?"):
        return s
    # Any non-digit character besides the separators/step/range means a named
    # value is in play (e.g. "mon-fri") — leave it alone.
    if any(c.isalpha() for c in s):
        return s

    def map_num(tok: str) -> str:
        n = int(tok)
        # Unix 0 and 7 → Sunday (APScheduler 6); 1..6 → 0..5
        if n in (0, 7):
            return "6"
        return str(n - 1)

    def map_range(tok: str) -> str:
        if "-" in tok:
            a, b = tok.split("-", 1)
            return f"{map_num(a)}-{map_num(b)}"
        return map_num(tok)

    out_parts: list[str] = []
    for comma_part in s.split(","):
        if "/" in comma_part:
            base, step = comma_part.split("/", 1)
            if base in ("*", ""):
                out_parts.append(f"*/{step}")
            else:
                out_parts.append(f"{map_range(base)}/{step}")
        else:
            out_parts.append(map_range(comma_part))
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
    tz = config.timezone

    if t == "cron":
        if "day_of_week" in rest:
            rest["day_of_week"] = _translate_dow(rest["day_of_week"])
        return CronTrigger(timezone=tz, **rest)
    if t == "interval":
        return IntervalTrigger(timezone=tz, **rest)
    if t == "date":
        return DateTrigger(timezone=tz, **rest)
    return None


async def _dispatch(activity_id: int) -> None:
    """Called by scheduler. Skip if outside the parent profile's window."""
    if not is_activity_active_now(activity_id):
        logger.info("Skip activity #%s: outside profile window", activity_id)
        return
    await run_activity(activity_id)


class AgentScheduler:
    def __init__(self, reload_interval: int = 60):
        self.scheduler = AsyncIOScheduler(timezone=config.timezone)
        self.reload_interval = reload_interval
        self.job_map: dict[int, str] = {}

    def start(self) -> None:
        self.reload()
        self.scheduler.add_job(
            self.reload, IntervalTrigger(seconds=self.reload_interval),
            id="_reload", replace_existing=True,
        )
        self.scheduler.start()
        logger.info("Scheduler started (timezone=%s)", config.timezone)

    def shutdown(self) -> None:
        self.scheduler.shutdown(wait=False)

    def reload(self) -> None:
        """Pull latest activities from DB and sync jobs."""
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

    def _schedule(self, activity: dict) -> None:
        trigger = _build_trigger(activity["trigger_config"] or {})
        if trigger is None:
            logger.warning("Activity #%s has invalid trigger_config", activity["id"])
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
