"""FastAPI app — CRUD for profiles/activities + manual run."""
from __future__ import annotations

import asyncio

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from agent import tools as tool_registry
from agent.runner import run_activity
from core import db
from api.schemas import (
    ActivityCreate, ActivityRead, ActivityUpdate,
    ExecutionRead,
    ProfileCreate, ProfileRead, ProfileUpdate,
)

app = FastAPI(title="Tempo Agent API", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---- Profiles ----

@app.get("/profiles", response_model=list[ProfileRead])
def list_profiles(enabled_only: bool = False):
    return db.list_profiles(enabled_only=enabled_only)


@app.post("/profiles", response_model=ProfileRead)
def create_profile(data: ProfileCreate):
    pid = db.create_profile(
        name=data.name,
        time_window=data.time_window.model_dump() if data.time_window else None,
        description=data.description,
        enabled=data.enabled,
    )
    return db.get_profile(pid)


@app.get("/profiles/{profile_id}", response_model=ProfileRead)
def get_profile(profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404, "Profile not found")
    return p


@app.patch("/profiles/{profile_id}", response_model=ProfileRead)
def update_profile(profile_id: int, data: ProfileUpdate):
    payload = data.model_dump(exclude_unset=True)
    if not db.update_profile(profile_id, **payload):
        raise HTTPException(404, "Profile not found or no changes")
    return db.get_profile(profile_id)


@app.delete("/profiles/{profile_id}")
def delete_profile(profile_id: int):
    if not db.delete_profile(profile_id):
        raise HTTPException(404, "Profile not found")
    return {"ok": True}


# ---- Activities ----

@app.get("/activities", response_model=list[ActivityRead])
def list_activities(profile_id: int | None = None, enabled_only: bool = False):
    return db.list_activities(profile_id=profile_id, enabled_only=enabled_only)


@app.post("/activities", response_model=ActivityRead)
def create_activity(data: ActivityCreate):
    aid = db.create_activity(**data.model_dump())
    return db.get_activity(aid)


@app.get("/activities/{activity_id}", response_model=ActivityRead)
def get_activity(activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404, "Activity not found")
    return a


@app.patch("/activities/{activity_id}", response_model=ActivityRead)
def update_activity(activity_id: int, data: ActivityUpdate):
    payload = data.model_dump(exclude_unset=True)
    if not db.update_activity(activity_id, **payload):
        raise HTTPException(404, "Activity not found or no changes")
    return db.get_activity(activity_id)


@app.delete("/activities/{activity_id}")
def delete_activity(activity_id: int):
    if not db.delete_activity(activity_id):
        raise HTTPException(404, "Activity not found")
    return {"ok": True}


@app.post("/activities/{activity_id}/run")
async def run_now(activity_id: int):
    return await run_activity(activity_id)


# ---- Executions ----

@app.get("/executions", response_model=list[ExecutionRead])
def list_executions(activity_id: int | None = None, limit: int = 50):
    return db.list_executions(activity_id=activity_id, limit=limit)


# ---- Tools ----

@app.get("/tools")
def list_tools():
    tool_registry.load_builtin_tools()
    return [
        {"name": t.name, "description": t.description, "parameters": t.parameters}
        for t in tool_registry.list_tools()
    ]


@app.get("/healthz")
def healthz():
    return {"ok": True}
