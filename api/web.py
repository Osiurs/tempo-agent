"""Web UI routes — serves HTML pages (Jinja2) + HTMX partials.

Separate from /api/* JSON endpoints so both can coexist.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from agent import tools as tool_registry
from agent.runner import run_activity
from core import db
from core.config import config
from scheduler.resolver import get_active_profiles

ROOT = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(ROOT / "web" / "templates"))


def _to_local(value, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Render a UTC timestamp string in the configured local timezone."""
    if not value:
        return ""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(config.timezone)
    except Exception:
        tz = timezone.utc
    return dt.astimezone(tz).strftime(fmt)


templates.env.filters["localtime"] = _to_local

router = APIRouter(include_in_schema=False)


def _attach_profile_names(activities: list[dict], profiles: list[dict]) -> list[dict]:
    pmap = {p["id"]: p["name"] for p in profiles}
    for a in activities:
        a["profile_name"] = pmap.get(a["profile_id"], "?")
    return activities


def _attach_activity_counts(profiles: list[dict]) -> list[dict]:
    for p in profiles:
        p["activity_count"] = len(db.list_activities(profile_id=p["id"]))
    return profiles


# ========== Pages ==========

@router.get("/", response_class=HTMLResponse)
def page_dashboard(request: Request):
    all_profiles = db.list_profiles()
    activities = db.list_activities()
    active = get_active_profiles()
    cutoff = datetime.utcnow() - timedelta(hours=24)
    all_execs = db.list_executions(limit=200)
    execs_today = sum(1 for e in all_execs if e["started_at"] >= cutoff.strftime("%Y-%m-%d %H:%M:%S"))
    pmap = {p["id"]: p["name"] for p in all_profiles}
    amap = {a["id"]: a["name"] for a in activities}
    recent = db.list_executions(limit=5)
    for e in recent:
        e["activity_name"] = amap.get(e["activity_id"])

    # next scheduled runs (if scheduler is running in this process)
    next_runs = []
    try:
        from scheduler.engine import AgentScheduler  # noqa
        # Note: we don't have access to the running scheduler instance here directly;
        # fall back to showing activities with schedule triggers.
        for a in activities:
            if a["trigger_type"] == "schedule":
                next_runs.append({"activity_id": a["id"], "name": a["name"], "next_run": "lịch đã đặt"})
    except Exception:
        pass

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "profiles_total": len(all_profiles),
        "profiles_enabled": sum(1 for p in all_profiles if p["enabled"]),
        "activities_total": len(activities),
        "execs_today": execs_today,
        "active_profiles": active,
        "next_runs": next_runs[:5],
        "recent_execs": recent,
    })


@router.get("/profiles", response_class=HTMLResponse)
def page_profiles(request: Request):
    profiles = _attach_activity_counts(db.list_profiles())
    return templates.TemplateResponse("profiles.html", {
        "request": request,
        "profiles": profiles,
    })


@router.get("/activities", response_class=HTMLResponse)
def page_activities(request: Request, profile: int | None = None):
    profiles = db.list_profiles()
    activities = db.list_activities(profile_id=profile)
    _attach_profile_names(activities, profiles)
    return templates.TemplateResponse("activities.html", {
        "request": request,
        "profiles": profiles,
        "activities": activities,
        "current_profile": profile,
    })


@router.get("/executions", response_class=HTMLResponse)
def page_executions(request: Request, activity: int | None = None):
    activities = db.list_activities()
    amap = {a["id"]: a["name"] for a in activities}
    executions = db.list_executions(activity_id=activity, limit=100)
    for e in executions:
        e["activity_name"] = amap.get(e["activity_id"])
    return templates.TemplateResponse("executions.html", {
        "request": request,
        "executions": executions,
    })


# ========== HTMX partials ==========

@router.post("/profiles/{profile_id}/toggle", response_class=HTMLResponse)
def htmx_toggle_profile(request: Request, profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404)
    db.update_profile(profile_id, enabled=not p["enabled"])
    p = db.get_profile(profile_id)
    p["activity_count"] = len(db.list_activities(profile_id=profile_id))
    return templates.TemplateResponse("partials/profile_card.html", {"request": request, "profile": p})


@router.delete("/profiles/{profile_id}", response_class=HTMLResponse)
def htmx_delete_profile(profile_id: int):
    db.delete_profile(profile_id)
    return HTMLResponse("")   # HTMX swaps out the element


@router.post("/activities/{activity_id}/toggle", response_class=HTMLResponse)
def htmx_toggle_activity(request: Request, activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404)
    db.update_activity(activity_id, enabled=not a["enabled"])
    a = db.get_activity(activity_id)
    p = db.get_profile(a["profile_id"])
    a["profile_name"] = p["name"] if p else "?"
    return templates.TemplateResponse("partials/activity_card.html", {"request": request, "activity": a})


@router.delete("/activities/{activity_id}", response_class=HTMLResponse)
def htmx_delete_activity(activity_id: int):
    db.delete_activity(activity_id)
    return HTMLResponse("")


@router.post("/activities/{activity_id}/run")
async def htmx_run_activity(activity_id: int):
    """Manual run — returns JSON so app.js can show a toast."""
    tool_registry.load_builtin_tools()
    return await run_activity(activity_id)


# ========== Setup wizard ==========

@router.get("/setup", response_class=HTMLResponse)
def page_setup(request: Request):
    overrides = db.get_settings()
    current = {
        "LLM_PROVIDER":    overrides.get("LLM_PROVIDER",    config.llm_provider),
        "LLM_API_BASE":    overrides.get("LLM_API_BASE",    config.llm_api_base),
        "LLM_API_KEY":     overrides.get("LLM_API_KEY",     config.llm_api_key),
        "LLM_MODEL":       overrides.get("LLM_MODEL",       config.llm_model),
        "LLM_MAX_TOKENS":  overrides.get("LLM_MAX_TOKENS",  str(config.llm_max_tokens)),
        "LLM_TEMPERATURE": overrides.get("LLM_TEMPERATURE", str(config.llm_temperature)),
        "TIMEZONE":        overrides.get("TIMEZONE",        config.timezone),
    }
    # Hide key except last 4 chars
    key = current["LLM_API_KEY"] or ""
    current["LLM_API_KEY_MASKED"] = ("•" * max(0, len(key) - 4) + key[-4:]) if key else ""
    return templates.TemplateResponse("setup.html", {"request": request, "cfg": current})


# ========== Template gallery ==========

@router.get("/templates", response_class=HTMLResponse)
def page_templates(request: Request):
    from core.activity_templates import TEMPLATES
    profiles = db.list_profiles()
    return templates.TemplateResponse(
        "templates.html",
        {"request": request, "items": TEMPLATES, "profiles": profiles},
    )


# ========== Connectors ==========

@router.get("/connectors", response_class=HTMLResponse)
def page_connectors(request: Request):
    from tools.connectors.base import all_types
    from core import connectors as conn_db
    return templates.TemplateResponse(
        "connectors.html",
        {"request": request,
         "connectors": conn_db.list_connectors(),
         "types": [{
             "type": t.type, "label": t.label, "icon": t.icon,
             "description": t.description, "docs_url": t.docs_url,
             "fields": [f.__dict__ for f in t.fields],
             "tool_names": t.tool_names,
         } for t in all_types()]},
    )
