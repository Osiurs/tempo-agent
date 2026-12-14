"""FastAPI app — JSON API under /api, web UI at /."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from agent import tools as tool_registry
from agent.runner import run_activity
from core import db
from api.schemas import (
    ActivityCreate, ActivityRead, ActivityUpdate,
    ExecutionRead,
    ProfileCreate, ProfileRead, ProfileUpdate,
)

app = FastAPI(title="Tempo Agent", version="0.2.0", docs_url="/api/docs", openapi_url="/api/openapi.json")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ROOT = Path(__file__).resolve().parent.parent
app.mount("/static", StaticFiles(directory=str(ROOT / "web" / "static")), name="static")

# Web UI (HTML + HTMX partials)
from api.web import router as web_router  # noqa: E402
app.include_router(web_router)


# ========== JSON API — /api/* ==========

@app.get("/api/profiles", response_model=list[ProfileRead])
def api_list_profiles(enabled_only: bool = False):
    return db.list_profiles(enabled_only=enabled_only)


@app.post("/api/profiles", response_model=ProfileRead)
def api_create_profile(data: ProfileCreate):
    pid = db.create_profile(
        name=data.name,
        time_window=data.time_window.model_dump() if data.time_window else None,
        description=data.description,
        enabled=data.enabled,
    )
    return db.get_profile(pid)


@app.get("/api/profiles/{profile_id}", response_model=ProfileRead)
def api_get_profile(profile_id: int):
    p = db.get_profile(profile_id)
    if not p: raise HTTPException(404, "Profile not found")
    return p


@app.patch("/api/profiles/{profile_id}", response_model=ProfileRead)
def api_update_profile(profile_id: int, data: ProfileUpdate):
    payload = data.model_dump(exclude_unset=True)
    if "time_window" in payload and payload["time_window"] is not None and hasattr(payload["time_window"], "model_dump"):
        payload["time_window"] = payload["time_window"].model_dump()
    if not db.update_profile(profile_id, **payload):
        raise HTTPException(404, "Profile not found or no changes")
    return db.get_profile(profile_id)


@app.delete("/api/profiles/{profile_id}")
def api_delete_profile(profile_id: int):
    if not db.delete_profile(profile_id):
        raise HTTPException(404, "Profile not found")
    return {"ok": True}


@app.get("/api/activities", response_model=list[ActivityRead])
def api_list_activities(profile_id: int | None = None, enabled_only: bool = False):
    return db.list_activities(profile_id=profile_id, enabled_only=enabled_only)


@app.post("/api/activities", response_model=ActivityRead)
def api_create_activity(data: ActivityCreate):
    aid = db.create_activity(**data.model_dump())
    return db.get_activity(aid)


@app.get("/api/activities/{activity_id}", response_model=ActivityRead)
def api_get_activity(activity_id: int):
    a = db.get_activity(activity_id)
    if not a: raise HTTPException(404)
    return a


@app.patch("/api/activities/{activity_id}", response_model=ActivityRead)
def api_update_activity(activity_id: int, data: ActivityUpdate):
    payload = data.model_dump(exclude_unset=True)
    if not db.update_activity(activity_id, **payload):
        raise HTTPException(404)
    return db.get_activity(activity_id)


@app.delete("/api/activities/{activity_id}")
def api_delete_activity(activity_id: int):
    if not db.delete_activity(activity_id):
        raise HTTPException(404)
    return {"ok": True}


@app.post("/api/activities/{activity_id}/run")
async def api_run_now(activity_id: int):
    tool_registry.load_builtin_tools()
    return await run_activity(activity_id)


@app.get("/api/executions", response_model=list[ExecutionRead])
def api_list_executions(activity_id: int | None = None, limit: int = 50):
    return db.list_executions(activity_id=activity_id, limit=limit)


@app.get("/api/tools")
def api_list_tools():
    tool_registry.load_builtin_tools()
    return [
        {"name": t.name, "description": t.description, "parameters": t.parameters}
        for t in tool_registry.list_tools()
    ]


@app.get("/api/healthz")
def api_healthz():
    return {"ok": True}
