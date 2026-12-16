"""Pydantic schemas for API."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class TimeWindow(BaseModel):
    start: str = Field(..., pattern=r"^\d{2}:\d{2}(:\d{2})?$", description="HH:MM")
    end: str = Field(..., pattern=r"^\d{2}:\d{2}(:\d{2})?$")
    days: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7])


class ProfileCreate(BaseModel):
    name: str
    description: str = ""
    time_window: TimeWindow | None = None   # optional; None = 24/7
    enabled: bool = True


class ProfileUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    time_window: TimeWindow | None = None
    enabled: bool | None = None


class ProfileRead(BaseModel):
    id: int
    name: str
    description: str
    time_window: dict | None = None
    enabled: bool
    created_at: str
    updated_at: str


class ActivityCreate(BaseModel):
    profile_id: int | None = None   # None → backend auto-picks or creates "Mặc định"
    name: str
    description: str = ""
    trigger_type: Literal["schedule", "event", "manual"] = "manual"
    trigger_config: dict = Field(default_factory=dict)
    prompt: str
    tools: list[str] = Field(default_factory=list)
    conditions: dict = Field(default_factory=dict)
    enabled: bool = True
    max_retries: int = 3
    timeout_seconds: int = 300


class ActivityUpdate(BaseModel):
    profile_id: int | None = None
    name: str | None = None
    description: str | None = None
    trigger_type: Literal["schedule", "event", "manual"] | None = None
    trigger_config: dict | None = None
    prompt: str | None = None
    tools: list[str] | None = None
    conditions: dict | None = None
    enabled: bool | None = None
    max_retries: int | None = None
    timeout_seconds: int | None = None


class ActivityRead(BaseModel):
    id: int
    profile_id: int
    name: str
    description: str
    trigger_type: str
    trigger_config: dict
    prompt: str
    tools: list[str]
    conditions: dict
    enabled: bool
    max_retries: int
    timeout_seconds: int
    created_at: str
    updated_at: str


class ExecutionRead(BaseModel):
    id: int
    activity_id: int
    started_at: str
    finished_at: str | None
    status: str
    input: Any | None
    output: Any | None
    error: str | None
    tokens_used: int
