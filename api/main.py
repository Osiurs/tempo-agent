"""FastAPI app — JSON API under /api, web UI at /."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

START_TIME = datetime.now(timezone.utc)  # Process start — used by UI uptime

from agent import tools as tool_registry
from agent.llm import is_local_endpoint
from agent.runner import run_activity
from core import db
from core.config import config
from scheduler.engine import _build_trigger, notify_scheduler_reload
from api.schemas import (
    ActivityCreate, ActivityRead, ActivityUpdate,
    ExecutionRead,
    ProfileCreate, ProfileRead, ProfileUpdate,
)

app = FastAPI(title="Tempo Agent", version="1.0.1", docs_url="/api/docs", openapi_url="/api/openapi.json")


@app.exception_handler(404)
async def _friendly_404(request: Request, exc):
    """Serve a friendly HTML 404 for browser page requests; keep JSON for API/XHR."""
    accepts_html = "text/html" in (request.headers.get("accept") or "")
    is_api = request.url.path.startswith("/api/") or request.url.path.startswith("/ws/")
    if accepts_html and not is_api and request.headers.get("hx-request") != "true":
        try:
            from api.web import render_not_found
            return render_not_found(request)
        except Exception:  # noqa: BLE001 — never let the error page itself 500
            pass
    detail = getattr(exc, "detail", None) or "Not Found"
    return JSONResponse({"detail": detail}, status_code=404)


# Baseline security headers — safe defaults for a self-hosted single-tenant app.
# CSP is permissive (self + inline + eval) because:
#   - Alpine.js standard build compiles expressions with `new Function()` → needs 'unsafe-eval'
#   - Templates ship inline Alpine/HTMX handlers (@click, x-data) → needs 'unsafe-inline'
# connect-src is 'self' only — the MCP WebSocket is same-origin (/ws/mcp).
_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
}

# FastAPI's built-in Swagger UI at /api/docs loads its static bundle from jsdelivr CDN.
_DOCS_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "connect-src 'self'; "
    "frame-ancestors 'none'"
)


@app.middleware("http")
async def _add_security_headers(request, call_next):
    response = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    if request.url.path in ("/api/docs", "/api/docs/oauth2-redirect"):
        response.headers["Content-Security-Policy"] = _DOCS_CSP
    # HSTS only when the request actually arrived over HTTPS (behind ngrok / reverse proxy).
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    if proto == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=15552000; includeSubDomains")
    return response


from api.auth import COOKIE_NAME, OptionalAuthMiddleware, is_https_request, make_session_token, router as auth_router  # noqa: E402
app.add_middleware(OptionalAuthMiddleware)

if config.cors_origins:
    _origins = [o.strip() for o in config.cors_origins.split(",") if o.strip()]
    if _origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

ROOT = Path(__file__).resolve().parent.parent
app.mount("/static", StaticFiles(directory=str(ROOT / "web" / "static")), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def _favicon():
    from fastapi.responses import FileResponse
    return FileResponse(str(ROOT / "web" / "static" / "icons" / "icon-192.png"), media_type="image/png")


app.include_router(auth_router)

# Web UI (HTML + HTMX partials)
from api.web import router as web_router  # noqa: E402
app.include_router(web_router)

# MCP bridge — WebSocket for paired local machines + REST pairing endpoints.
from api.mcp import router as mcp_router  # noqa: E402
app.include_router(mcp_router)


def _validate_schedule_trigger(trigger_type: str, trigger_config: dict | None) -> None:
    if trigger_type != "schedule":
        return
    try:
        trig = _build_trigger(trigger_config or {})
    except Exception as exc:
        raise HTTPException(
            400,
            f"Lịch chạy (Cron) không hợp lệ — vui lòng kiểm tra lại giờ, phút hoặc các ngày trong tuần. ({exc})",
        )
    if trig is None:
        raise HTTPException(400, "Thiếu thông tin cấu hình lịch chạy (trigger_config).")


# ========== JSON API — /api/* ==========

@app.get("/api/profiles", response_model=list[ProfileRead])
def api_list_profiles(enabled_only: bool = False):
    return db.list_profiles(enabled_only=enabled_only)


@app.post("/api/profiles", response_model=ProfileRead)
def api_create_profile(data: ProfileCreate):
    name = (data.name or "").strip()
    if not name:
        raise HTTPException(400, "Tên nhóm (Profile) không được để trống.")
    pid = db.create_profile(
        name=name,
        time_window=data.time_window.model_dump() if data.time_window else None,
        description=data.description,
        enabled=data.enabled,
    )
    notify_scheduler_reload()
    return db.get_profile(pid)


@app.get("/api/profiles/{profile_id}", response_model=ProfileRead)
def api_get_profile(profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404, "Không tìm thấy Profile.")
    return p


@app.patch("/api/profiles/{profile_id}", response_model=ProfileRead)
def api_update_profile(profile_id: int, data: ProfileUpdate):
    payload = data.model_dump(exclude_unset=True)
    if "time_window" in payload and payload["time_window"] is not None and hasattr(payload["time_window"], "model_dump"):
        payload["time_window"] = payload["time_window"].model_dump()
    if not db.update_profile(profile_id, **payload):
        raise HTTPException(404, "Không tìm thấy Profile hoặc không có thay đổi.")
    notify_scheduler_reload()
    return db.get_profile(profile_id)


@app.delete("/api/profiles/{profile_id}")
def api_delete_profile(profile_id: int):
    if not db.delete_profile(profile_id):
        raise HTTPException(404, "Không tìm thấy Profile.")
    notify_scheduler_reload()
    return {"ok": True}


@app.get("/api/activities", response_model=list[ActivityRead])
def api_list_activities(profile_id: int | None = None, enabled_only: bool = False):
    return db.list_activities(profile_id=profile_id, enabled_only=enabled_only)


def _validate_chain_conditions(conditions: dict | None, self_id: int | None = None) -> None:
    if not isinstance(conditions, dict):
        return
    raw_target = conditions.get("on_success_activity_id")
    if raw_target in (None, "", 0, "0"):
        conditions.pop("on_success_activity_id", None)
        return
    try:
        tid = int(raw_target)
    except (TypeError, ValueError):
        raise HTTPException(400, "ID công việc chạy nối tiếp không hợp lệ.")
    if self_id is not None and tid == self_id:
        raise HTTPException(400, "Một công việc không thể tự nối tiếp chính nó.")
    if not db.get_activity(tid):
        raise HTTPException(404, "Công việc được chọn để chạy nối tiếp không tồn tại.")
    conditions["on_success_activity_id"] = tid


@app.post("/api/activities", response_model=ActivityRead)
def api_create_activity(data: ActivityCreate):
    payload = data.model_dump()
    pid = payload.get("profile_id")
    # If caller didn't send a valid profile_id, fall back to any existing one, or
    # auto-create "Mặc định" (24/7). Non-tech users shouldn't be blocked by this.
    if not pid or not db.get_profile(pid):
        existing = db.list_profiles()
        if existing:
            pid = existing[0]["id"]
        else:
            pid = db.create_profile(
                name="Mặc định",
                description="Nhóm công việc tự động 24/7",
                time_window=None,
                enabled=True,
            )
        payload["profile_id"] = pid
    _validate_schedule_trigger(payload.get("trigger_type"), payload.get("trigger_config"))
    _validate_chain_conditions(payload.get("conditions"), self_id=None)
    aid = db.create_activity(**payload)
    notify_scheduler_reload()
    return db.get_activity(aid)


from pydantic import BaseModel as _BM, Field as _Field


class _DryRunIn(_BM):
    prompt: str = _Field(..., min_length=1, max_length=8000)
    tools: list[str] = _Field(default_factory=list, max_length=30)
    name: str = _Field(default="Chạy thử xem trước", max_length=120)
    timeout_seconds: int = _Field(default=60, ge=5, le=300)
    safe_mode: bool = True


@app.post("/api/activities/dry-run")
async def api_dry_run_activity(data: _DryRunIn):
    from agent.runner import dry_run_activity
    from api.web import _output_md
    tool_registry.load_builtin_tools()
    res = await dry_run_activity(
        prompt=data.prompt,
        tools=data.tools,
        name=data.name,
        timeout_seconds=data.timeout_seconds,
        safe_mode=data.safe_mode,
    )
    if isinstance(res, dict):
        raw_out = res.get("output")
        res["output_html"] = str(_output_md(raw_out)) if raw_out else ""
    return res


@app.get("/api/activities/{activity_id}", response_model=ActivityRead)
def api_get_activity(activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404, "Không tìm thấy Activity.")
    return a


@app.post("/api/activities/{activity_id}/duplicate", response_model=ActivityRead)
def api_duplicate_activity(activity_id: int):
    new_id = db.duplicate_activity(activity_id)
    if not new_id:
        raise HTTPException(404, "Không tìm thấy công việc cần nhân bản.")
    notify_scheduler_reload()
    return db.get_activity(new_id)


@app.get("/api/activities/{activity_id}/memory")
def api_get_activity_memory(activity_id: int):
    if not db.get_activity(activity_id):
        raise HTTPException(404, "Không tìm thấy Activity.")
    mem = db.get_activity_memory(activity_id)
    return {"ok": True, "memory": mem}


@app.delete("/api/activities/{activity_id}/memory")
def api_clear_activity_memory(activity_id: int):
    if not db.get_activity(activity_id):
        raise HTTPException(404, "Không tìm thấy Activity.")
    cleared = db.clear_activity_memory(activity_id)
    return {"ok": True, "cleared": cleared}


@app.patch("/api/activities/{activity_id}", response_model=ActivityRead)
def api_update_activity(activity_id: int, data: ActivityUpdate):
    existing = db.get_activity(activity_id)
    if not existing:
        raise HTTPException(404, "Không tìm thấy Activity.")
    payload = data.model_dump(exclude_unset=True)
    if "profile_id" in payload and payload["profile_id"] is not None:
        if not db.get_profile(payload["profile_id"]):
            raise HTTPException(404, "Nhóm công việc (Profile) đã chọn không tồn tại.")
    if "conditions" in payload and payload["conditions"] is not None:
        _validate_chain_conditions(payload["conditions"], self_id=activity_id)
    eff_type = payload.get("trigger_type", existing["trigger_type"])
    eff_cfg = payload.get("trigger_config", existing["trigger_config"])
    _validate_schedule_trigger(eff_type, eff_cfg)
    if not db.update_activity(activity_id, **payload):
        raise HTTPException(404, "Không có thông tin nào thay đổi.")
    notify_scheduler_reload()
    return db.get_activity(activity_id)


@app.delete("/api/activities/{activity_id}")
def api_delete_activity(activity_id: int):
    if not db.delete_activity(activity_id):
        raise HTTPException(404, "Không tìm thấy Activity.")
    notify_scheduler_reload()
    return {"ok": True}


@app.post("/api/activities/{activity_id}/run")
async def api_run_now(activity_id: int):
    if not db.get_activity(activity_id):
        raise HTTPException(404, "Không tìm thấy Activity.")
    tool_registry.load_builtin_tools()
    res = await run_activity(activity_id, force=True)
    # Surface a budget-block as HTTP 429 so the frontend toast can read it
    # out of the normal {status: 'blocked', ...} shape just like the other
    # end-states (success / failed / timeout / skipped).
    if isinstance(res, dict) and res.get("status") == "blocked":
        return JSONResponse(status_code=429, content=res)
    return res


@app.get("/api/executions", response_model=list[ExecutionRead])
def api_list_executions(activity_id: int | None = None, limit: int = 50, status: str | None = None):
    return db.list_executions(activity_id=activity_id, limit=limit, status=status)


@app.get("/api/tools")
def api_list_tools():
    tool_registry.load_builtin_tools()
    return [
        {
            "name": t.name,
            "label": t.label,
            "category": t.category,
            "description": t.description,
            "parameters": t.parameters,
        }
        for t in tool_registry.list_tools()
    ]


class _SuggestToolsIn(_BM):
    prompt: str
    use_llm: bool = True


@app.post("/api/tools/suggest")
async def api_suggest_tools(data: _SuggestToolsIn):
    from agent.suggest import suggest_tools
    tool_registry.load_builtin_tools()
    return await suggest_tools(
        prompt=data.prompt,
        available_tools=tool_registry.list_tools(),
        use_llm=data.use_llm,
    )


class _ProposeActivityIn(_BM):
    text: str


@app.post("/api/activities/propose")
async def api_propose_activity(data: _ProposeActivityIn):
    """One-prompt mode — user gives a sentence, agent drafts {name, prompt,
    schedule, tools, warnings} for them to review. Does NOT create anything;
    the UI calls POST /api/activities afterwards if the user confirms."""
    from agent.activity_wizard import propose_activity
    return await propose_activity(data.text)


class _PromptHintsIn(_BM):
    text: str


@app.post("/api/activities/prompt-hints")
def api_prompt_hints(data: _PromptHintsIn):
    """Layer 1 — passive vagueness detection. Pure regex, no LLM. Returns one
    tip + which fields are missing. Safe to call on every keystroke."""
    from agent.prompt_hints import detect_missing_fields, suggest_hint
    fields = detect_missing_fields(data.text)
    return {
        "ok": True,
        "has_time": fields["has_time"],
        "has_action": fields["has_action"],
        "has_destination": fields["has_destination"],
        "missing": fields["missing"],
        "hint": suggest_hint(data.text),
    }


class _EnhancePromptIn(_BM):
    text: str


@app.post("/api/activities/enhance-prompt")
async def api_enhance_prompt(data: _EnhancePromptIn):
    """Layer 3 — rewrite a vague sentence through the LLM, returning both
    original and enhanced so the UI can show the diff. Does NOT auto-apply."""
    from agent.activity_wizard import enhance_prompt
    return await enhance_prompt(data.text)


class _CreateFromPromptIn(_BM):
    text: str = ""
    profile_id: int | None = None
    enabled: bool = True
    proposal: dict | None = None


@app.post("/api/activities/from-prompt", response_model=ActivityRead)
async def api_create_activity_from_prompt(data: _CreateFromPromptIn):
    """Create AND save an activity from prompt.
    If `data.proposal` is provided (from the One-Prompt preview card), saves the
    exact user-reviewed/edited proposal WITHOUT making a second LLM round-trip!
    """
    if isinstance(data.proposal, dict) and data.proposal.get("name") and data.proposal.get("prompt"):
        p = data.proposal
        proposal = {
            "ok": True,
            "name": str(p["name"]).strip(),
            "description": str(p.get("description") or "").strip(),
            "prompt": str(p["prompt"]).strip(),
            "trigger_type": str(p.get("trigger_type") or "manual"),
            "trigger_config": p.get("trigger_config") if isinstance(p.get("trigger_config"), dict) else {},
            "tools": [str(x) for x in (p.get("tools") or []) if isinstance(x, str)],
            "conditions": p.get("conditions") if isinstance(p.get("conditions"), dict) else {},
        }
    else:
        from agent.activity_wizard import propose_activity
        proposal = await propose_activity(data.text)
        if not proposal.get("ok"):
            raise HTTPException(400, proposal.get("error") or "Không hiểu yêu cầu.")

    pid = data.profile_id
    if not pid or not db.get_profile(pid):
        existing = db.list_profiles()
        if existing:
            pid = existing[0]["id"]
        else:
            pid = db.create_profile(
                name="Mặc định",
                description="Nhóm công việc tự động 24/7",
                time_window=None,
                enabled=True,
            )

    _validate_schedule_trigger(proposal["trigger_type"], proposal["trigger_config"])
    _validate_chain_conditions(proposal.get("conditions"), self_id=None)
    aid = db.create_activity(
        profile_id=pid,
        name=proposal["name"],
        description=proposal.get("description") or "",
        prompt=proposal["prompt"],
        trigger_type=proposal["trigger_type"],
        trigger_config=proposal["trigger_config"],
        tools=proposal["tools"],
        conditions=proposal.get("conditions") or {},
        enabled=bool(data.enabled),
    )
    notify_scheduler_reload()
    return db.get_activity(aid)


class _NaturalCronIn(_BM):
    text: str


@app.post("/api/cron/parse")
def api_parse_natural_cron(data: _NaturalCronIn):
    from api.web import _cron_to_vi
    from core.natural_cron import parse_natural_schedule
    res = parse_natural_schedule(data.text)
    if not res.get("ok"):
        return res
    try:
        trig = _build_trigger(res["trigger_config"])
        if trig is None:
            return {"ok": False, "error": "Biểu thức lịch sinh ra không hợp lệ."}
    except Exception as exc:
        return {"ok": False, "error": f"Lịch không hợp lệ: {exc}"}
    if res.get("cron") and not res.get("human_vi"):
        res["human_vi"] = _cron_to_vi(res["cron"])
    return res


@app.get("/api/healthz")
def api_healthz():
    return {"ok": True}


@app.get("/api/health/llm")
async def api_health_llm(refresh: int = 0):
    """Ping LLM endpoint to catch dead key / dead server. Cached ~5 min.
    `?refresh=1` forces a fresh ping (e.g. user clicked 'Thử lại kết nối')."""
    from api.web import _check_llm_health
    return await _check_llm_health(force=bool(refresh))


@app.get("/api/budget/status")
def api_budget_status():
    """Current token-budget usage snapshot. Used by Dashboard banner + tile."""
    from core.token_budget import calculate_usage, get_config
    cfg = get_config()
    usage = calculate_usage(cfg)
    usage["paused_ids"] = cfg["paused_ids"]
    usage["paused_count"] = len(cfg["paused_ids"])
    return usage


@app.post("/api/budget/resume")
def api_budget_resume():
    """User-triggered: re-enable all activities auto-paused by the budget enforcer."""
    from core.token_budget import resume_paused_activities
    return resume_paused_activities()


# ========== Settings (setup wizard) ==========

class _SettingsUpdate(_BM):
    LLM_PROVIDER: str | None = None
    LLM_API_BASE: str | None = None
    LLM_API_KEY: str | None = None       # empty string → keep existing, None → keep
    LLM_MODEL: str | None = None
    LLM_MAX_TOKENS: str | None = None
    LLM_TEMPERATURE: str | None = None
    TIMEZONE: str | None = None
    APP_PASSWORD: str | None = None      # empty string → keep existing unless CLEAR_APP_PASSWORD=True
    CLEAR_APP_PASSWORD: bool | None = None
    FAILURE_ALERT_CHANNEL: str | None = None
    FAILURE_ALERT_TO: str | None = None
    TOKEN_BUDGET_LIMIT: str | None = None
    TOKEN_BUDGET_PERIOD: str | None = None    # day | week | month
    TOKEN_BUDGET_ACTION: str | None = None    # off | alert_only | auto_pause | block_new


@app.post("/api/settings")
def api_save_settings(request: Request, data: _SettingsUpdate):
    payload = data.model_dump(exclude_none=True)
    clear_pwd = bool(payload.pop("CLEAR_APP_PASSWORD", False))
    # Treat empty string for the API key as "keep what's already stored".
    if payload.get("LLM_API_KEY", None) == "":
        payload.pop("LLM_API_KEY")

    if "LLM_API_BASE" in payload:
        base_val = (payload["LLM_API_BASE"] or "").strip()
        if base_val:
            from tools.net_guard import validate_public_url
            base_err = validate_public_url(base_val, allow_local=True)
            if base_err and "Không phân giải được tên miền" not in base_err:
                raise HTTPException(400, f"Địa chỉ máy chủ AI không hợp lệ: {base_err}")

    new_pwd: str | None = None
    if clear_pwd:
        payload["APP_PASSWORD"] = ""
    elif "APP_PASSWORD" in payload:
        if payload["APP_PASSWORD"] == "":
            payload.pop("APP_PASSWORD")
        else:
            payload["APP_PASSWORD"] = payload["APP_PASSWORD"].strip()
            new_pwd = payload["APP_PASSWORD"]

    if "FAILURE_ALERT_CHANNEL" in payload:
        payload["FAILURE_ALERT_CHANNEL"] = (payload["FAILURE_ALERT_CHANNEL"] or "off").strip().lower()
    if "FAILURE_ALERT_TO" in payload:
        payload["FAILURE_ALERT_TO"] = (payload["FAILURE_ALERT_TO"] or "").strip()

    # Token budget normalisation. Validate enums early so a typo in the UI
    # doesn't silently disable enforcement.
    if "TOKEN_BUDGET_LIMIT" in payload:
        raw = str(payload["TOKEN_BUDGET_LIMIT"] or "").strip()
        try:
            n = int(raw) if raw else 0
        except ValueError:
            n = 0
        payload["TOKEN_BUDGET_LIMIT"] = str(max(0, n))
    if "TOKEN_BUDGET_PERIOD" in payload:
        from core.token_budget import PERIODS as _PERIODS
        v = (payload["TOKEN_BUDGET_PERIOD"] or "day").strip().lower()
        payload["TOKEN_BUDGET_PERIOD"] = v if v in _PERIODS else "day"
    if "TOKEN_BUDGET_ACTION" in payload:
        from core.token_budget import ACTIONS as _ACTIONS
        v = (payload["TOKEN_BUDGET_ACTION"] or "off").strip().lower()
        payload["TOKEN_BUDGET_ACTION"] = v if v in _ACTIONS else "off"

    if not payload:
        return {"saved": 0}
    db.set_settings(payload)
    from core.config import load_db_overrides
    load_db_overrides()
    from agent.health import invalidate_llm_health
    invalidate_llm_health()

    resp = JSONResponse({"saved": len(payload), "keys": list(payload.keys())})
    https = is_https_request(request)
    if clear_pwd:
        resp.delete_cookie(COOKIE_NAME, httponly=True, secure=https, samesite="lax")
    elif new_pwd:
        resp.set_cookie(
            COOKIE_NAME,
            make_session_token(new_pwd),
            httponly=True,
            secure=https,
            samesite="lax",
            max_age=30 * 86400,
        )
    return resp


class _TestAlertIn(_BM):
    FAILURE_ALERT_CHANNEL: str = "auto"
    FAILURE_ALERT_TO: str = ""


@app.post("/api/settings/test-alert")
async def api_settings_test_alert(data: _TestAlertIn):
    from agent.alerts import send_failure_alert
    ch = (data.FAILURE_ALERT_CHANNEL or "off").strip().lower()
    if ch in ("", "off"):
        return {"ok": False, "error": "Hãy chọn một kênh nhận thông báo lỗi trước khi bấm gửi thử."}
    return await send_failure_alert(
        activity_id=0,
        activity_name="Kiểm tra thông báo Tempo",
        status="failed",
        user_error="Đây là tin nhắn thử nghiệm từ mục Cài đặt — kênh báo lỗi của bạn đã hoạt động tốt!",
        force=True,
        channel_override=ch,
        alert_to_override=data.FAILURE_ALERT_TO,
    )


@app.post("/api/settings/test")
async def api_settings_test(data: _SettingsUpdate):
    """Ping the LLM endpoint with the proposed (or current) config."""
    from agent.errors import translate_http_status, translate_llm_error
    from core.config import config as _cfg
    from tools.net_guard import validate_public_url
    payload = data.model_dump(exclude_none=True)
    base = (payload.get("LLM_API_BASE") or _cfg.llm_api_base).strip().rstrip("/")
    key = (payload.get("LLM_API_KEY") or _cfg.llm_api_key).strip()
    model = (payload.get("LLM_MODEL") or _cfg.llm_model).strip()
    provider = (payload.get("LLM_PROVIDER") or _cfg.llm_provider).strip().lower()
    base_err = validate_public_url(base, allow_local=True)
    if base_err:
        return {"ok": False, "error": f"Địa chỉ máy chủ AI không hợp lệ: {base_err}", "raw": base_err}
    if not key and not is_local_endpoint(base):
        return {"ok": False, "error": "Chưa có API Key — vui lòng dán API Key rồi bấm kiểm tra lại.", "raw": "Missing LLM_API_KEY"}
    try:
        if provider == "anthropic":
            anth_base = base[:-3] if base.endswith("/v1") else base
            url = f"{anth_base}/v1/messages"
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
                       "Content-Type": "application/json"}
            body = {"model": model, "max_tokens": 16,
                    "messages": [{"role": "user", "content": "ping"}]}
        else:
            url = f"{base}/chat/completions"
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            body = {"model": model, "max_tokens": 16,
                    "messages": [{"role": "user", "content": "ping"}]}
        import httpx
        from urllib.parse import urlparse
        upgraded_from: str | None = None
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as c:
            r = await c.post(url, headers=headers, json=body)
            # Auto-upgrade http:// → https:// when the server answers with a
            # 3xx pointing to the same host over HTTPS. Only one hop, same
            # hostname, same path — anything else falls through to the
            # friendly 3xx message below.
            if r.status_code in (301, 302, 307, 308) and url.startswith("http://"):
                loc = (r.headers.get("Location", "") or "").strip()
                orig = urlparse(url)
                try:
                    tgt = urlparse(loc)
                except Exception:  # noqa: BLE001
                    tgt = None
                if (
                    tgt
                    and tgt.scheme == "https"
                    and tgt.netloc.lower() == orig.netloc.lower()
                    and (tgt.path or "/") == (orig.path or "/")
                ):
                    upgraded_base = base.replace("http://", "https://", 1)
                    if not validate_public_url(upgraded_base, allow_local=True):
                        upgraded_from = base
                        base = upgraded_base
                        url = loc
                        r = await c.post(url, headers=headers, json=body)
        if r.status_code == 200:
            if (
                base == (_cfg.llm_api_base or "").strip().rstrip("/")
                and key == (_cfg.llm_api_key or "").strip()
                and model == (_cfg.llm_model or "").strip()
            ):
                from agent.health import mark_llm_ok
                mark_llm_ok(200)
            resp = {"ok": True, "model": model, "status": 200}
            if upgraded_from:
                resp["upgraded_base"] = base
                resp["note"] = f"Đã tự nâng {upgraded_from} → {base} (máy chủ yêu cầu HTTPS)."
            return resp
        err = translate_http_status(r.status_code, body=r.text, url=url)
        return {"ok": False, "status": r.status_code, "error": err.user_message, "raw": err.raw}
    except Exception as e:  # noqa: BLE001
        err = translate_llm_error(e)
        return {"ok": False, "error": err.user_message, "raw": err.raw, "status": err.status}


@app.post("/api/settings/models")
async def api_settings_models(data: _SettingsUpdate):
    """Fetch available model IDs from the configured/proposed AI provider so users can pick from a dropdown."""
    from core.config import config as _cfg
    from tools.net_guard import validate_public_url
    payload = data.model_dump(exclude_none=True)
    base = (payload.get("LLM_API_BASE") or _cfg.llm_api_base).strip().rstrip("/")
    key = (payload.get("LLM_API_KEY") or _cfg.llm_api_key).strip()
    provider = (payload.get("LLM_PROVIDER") or _cfg.llm_provider).strip().lower()

    if provider == "anthropic":
        return {
            "ok": True,
            "models": [
                "claude-sonnet-4-5",
                "claude-haiku-4-5",
                "claude-opus-4-5",
                "claude-3-7-sonnet-latest",
                "claude-3-5-haiku-latest",
            ],
        }
    base_err = validate_public_url(base, allow_local=True)
    if base_err:
        return {"ok": False, "error": f"Địa chỉ máy chủ AI không hợp lệ: {base_err}"}
    if not key and not is_local_endpoint(base):
        return {"ok": False, "error": "Vui lòng dán API Key trước khi bấm tải danh sách model."}
    try:
        import httpx
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as c:
            r = await c.get(f"{base}/models", headers=headers)
        if r.status_code != 200:
            return {"ok": False, "error": f"Máy chủ AI không trả danh sách model (HTTP {r.status_code}). Bạn vẫn có thể nhập tay tên model."}
        raw_list = (r.json() or {}).get("data") or (r.json() or {}).get("models") or []
        ids: list[str] = []
        for item in raw_list:
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if mid.startswith("models/"):
                    mid = mid[7:]
                if mid and mid not in ids:
                    ids.append(mid)
            elif isinstance(item, str) and item.strip():
                ids.append(item.strip())
        ids.sort()
        return {"ok": True, "models": ids[:150]}
    except Exception as exc:
        return {"ok": False, "error": f"Không tải được danh sách model: {exc}"}


# ========== Activity templates ==========

class _FromTemplate(_BM):
    template_id: str
    profile_id: int | None = None
    name: str | None = None
    enabled: bool = True
    inputs: dict | None = None
    require_approval: bool = False


@app.post("/api/activities/from-template", response_model=ActivityRead)
def api_activity_from_template(data: _FromTemplate):
    from core.activity_templates import by_id, render_template_prompt
    tpl = by_id(data.template_id)
    if not tpl:
        raise HTTPException(404, f"Mẫu '{data.template_id}' không tồn tại.")

    pid = data.profile_id
    if pid is None:
        profiles = db.list_profiles()
        if profiles:
            pid = profiles[0]["id"]
        else:
            pid = db.create_profile(
                name="Mặc định",
                description="Nhóm công việc tự động 24/7",
                time_window=None,
                enabled=True,
            )
    elif not db.get_profile(pid):
        raise HTTPException(404, "Nhóm công việc (Profile) không tồn tại.")

    rendered_prompt = render_template_prompt(tpl, data.inputs)
    conditions = {"require_approval": True} if data.require_approval else {}

    aid = db.create_activity(
        profile_id=pid,
        name=(data.name or "").strip() or tpl["name"],
        prompt=rendered_prompt,
        description=tpl["description"],
        trigger_type=tpl["trigger_type"],
        trigger_config=tpl["trigger_config"],
        tools=tpl["tools"],
        conditions=conditions,
        enabled=data.enabled,
    )
    notify_scheduler_reload()
    return db.get_activity(aid)


# ========== Connectors ==========

from core import connectors as conn_db
from tools.connectors.base import all_types, get_type
from tools.connectors.testing import test as _test_connector
from tools.connectors import loader as conn_loader


class _ConnectorIn(_BM):
    type: str
    name: str
    credentials: dict
    enabled: bool = True


class _ConnectorPatch(_BM):
    name: str | None = None
    credentials: dict | None = None
    enabled: bool | None = None


@app.get("/api/connectors/types")
def api_list_connector_types():
    return [{
        "type": t.type, "label": t.label, "icon": t.icon,
        "description": t.description, "docs_url": t.docs_url,
        "tool_names": t.tool_names,
        "fields": [f.__dict__ for f in t.fields],
    } for t in all_types()]


@app.get("/api/connectors")
def api_list_connectors():
    return conn_db.list_connectors()


def _validate_connector_credentials(ctype: str, creds: dict | None) -> None:
    """Reject internal/SSRF hosts or spoofed webhook URLs before persisting connector credentials."""
    from tools.net_guard import validate_public_host, validate_webhook_url
    c = creds or {}
    if ctype in ("discord_webhook", "slack_webhook"):
        err = validate_webhook_url(ctype, str(c.get("webhook_url") or ""))
        if err:
            raise HTTPException(400, err)
    elif ctype in ("imap", "smtp"):
        host = str(c.get("host") or "").strip()
        if host:
            err = validate_public_host(host)
            if err:
                raise HTTPException(400, f"Địa chỉ máy chủ mail không hợp lệ: {err}")


@app.post("/api/connectors")
def api_create_connector(data: _ConnectorIn):
    t = get_type(data.type)
    if not t:
        raise HTTPException(400, f"Type '{data.type}' không hợp lệ")
    _validate_connector_credentials(data.type, data.credentials)
    cid = conn_db.create_connector(data.type, data.name, data.credentials, data.enabled)
    conn_loader.register_all()
    return conn_db.get_connector(cid)


@app.patch("/api/connectors/{cid}")
def api_update_connector(cid: int, data: _ConnectorPatch):
    existing_conn = conn_db.get_connector(cid)
    if not existing_conn:
        raise HTTPException(404, "Connector không tồn tại hoặc không có gì thay đổi")
    merged_creds = None
    if data.credentials is not None:
        existing = conn_db.get_credentials(cid)
        # Only overwrite fields the client actually sent values for
        merged_creds = {**existing, **{k: v for k, v in data.credentials.items() if v not in (None, "")}}
        _validate_connector_credentials(existing_conn["type"], merged_creds)
    changed = conn_db.update_connector(
        cid, name=data.name, credentials=merged_creds, enabled=data.enabled,
    )
    if not changed:
        raise HTTPException(404, "Connector không tồn tại hoặc không có gì thay đổi")
    conn_loader.register_all()
    return conn_db.get_connector(cid)


@app.delete("/api/connectors/{cid}")
def api_delete_connector(cid: int):
    ok = conn_db.delete_connector(cid)
    if not ok: raise HTTPException(404, "Không tìm thấy")
    conn_loader.register_all()
    return {"ok": True}


class _TestIn(_BM):
    type: str
    credentials: dict
    connector_id: int | None = None


@app.post("/api/connectors/test")
def api_test_connector(data: _TestIn):
    creds = dict(data.credentials or {})
    if data.connector_id is not None:
        existing = conn_db.get_credentials(data.connector_id)
        creds = {**existing, **{k: v for k, v in creds.items() if v not in (None, "")}}
    return _test_connector(data.type, creds)


class _QuickEmailIn(_BM):
    provider: str = "gmail"
    username: str
    password: str
    enable_imap: bool = True
    enable_smtp: bool = True


_EMAIL_PROVIDER_HOSTS = {
    "gmail":   ("Gmail",   "imap.gmail.com",        993, "smtp.gmail.com",        587),
    "outlook": ("Outlook", "outlook.office365.com", 993, "smtp.office365.com",    587),
    "yahoo":   ("Yahoo",   "imap.mail.yahoo.com",   993, "smtp.mail.yahoo.com",   587),
}


@app.post("/api/connectors/quick-email")
def api_quick_email_connect(data: _QuickEmailIn):
    from tools.connectors.mail import _clean_mail_password
    uname = (data.username or "").strip()
    pwd = _clean_mail_password(data.password or "")
    if not uname or not pwd:
        raise HTTPException(400, "Vui lòng nhập đầy đủ Email và Mật khẩu ứng dụng.")
    if not data.enable_imap and not data.enable_smtp:
        raise HTTPException(400, "Hãy bật ít nhất một chiều Đọc (IMAP) hoặc Gửi (SMTP).")

    label, imap_h, imap_p, smtp_h, smtp_p = _EMAIL_PROVIDER_HOSTS.get(
        (data.provider or "gmail").lower(), _EMAIL_PROVIDER_HOSTS["gmail"]
    )
    created_ids: list[int] = []
    if data.enable_imap:
        cid = conn_db.create_connector(
            "imap",
            f"{label} (Đọc thư) — {uname}",
            {"host": imap_h, "port": imap_p, "username": uname, "password": pwd},
            True,
        )
        created_ids.append(cid)
    if data.enable_smtp:
        cid = conn_db.create_connector(
            "smtp",
            f"{label} (Gửi thư) — {uname}",
            {"host": smtp_h, "port": smtp_p, "username": uname, "password": pwd, "from_name": "Tempo Agent"},
            True,
        )
        created_ids.append(cid)
    conn_loader.register_all()
    return {"ok": True, "connector_ids": created_ids}


class _TelegramDetectIn(_BM):
    bot_token: str = ""
    connector_id: int | None = None
    send_greeting: bool = True


@app.post("/api/connectors/telegram/detect-chat")
def api_telegram_detect_chat(data: _TelegramDetectIn):
    from tools.connectors import messaging
    token = (data.bot_token or "").strip()
    if not token and data.connector_id is not None:
        token = str(conn_db.get_credentials(data.connector_id).get("bot_token") or "").strip()
    return messaging.detect_telegram_chat(token, send_greeting=data.send_greeting)


class _TelegramTwoWayIn(_BM):
    enabled: bool


@app.post("/api/connectors/telegram/two-way")
def api_telegram_two_way(data: _TelegramTwoWayIn):
    from agent import telegram_bot
    if data.enabled:
        ok, err = telegram_bot.validate_two_way_ready()
        if not ok:
            raise HTTPException(400, err)
    state = telegram_bot.set_two_way_enabled(bool(data.enabled))
    return {"ok": True, "enabled": state}


class _NotionPagesIn(_BM):
    integration_token: str = ""
    connector_id: int | None = None


@app.post("/api/connectors/notion/pages")
def api_notion_list_pages(data: _NotionPagesIn):
    from tools.connectors import notion
    token = (data.integration_token or "").strip()
    if not token and data.connector_id is not None:
        token = str(conn_db.get_credentials(data.connector_id).get("integration_token") or "").strip()
    if not token:
        return {"ok": False, "error": "Vui lòng dán Integration Token trước khi bấm tải trang."}
    return notion.list_shared_pages({"integration_token": token})


# ========== Storage Files Viewer (/inbox#files) ==========

@app.get("/api/files")
def api_list_storage_files():
    from tools import file_ops
    return {"ok": True, "files": file_ops.list_storage_files()}


@app.get("/api/files/content")
def api_get_storage_file_content(path: str):
    from api.web import _output_md
    from tools import file_ops
    res = file_ops.read_file(path)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Không mở được tệp.")
    content = res.get("content") or ""
    return {
        "ok": True,
        "path": path,
        "content": content,
        "html": str(_output_md(content)),
        "truncated": bool(res.get("truncated")),
    }


@app.get("/api/files/download")
def api_download_storage_file(path: str):
    from fastapi.responses import FileResponse
    from tools import file_ops
    p, err = file_ops._resolve_safe_path(path)
    if err or p is None or not p.exists() or not p.is_file():
        raise HTTPException(404, err or "Không tìm thấy tệp.")
    return FileResponse(path=str(p), filename=p.name, media_type="application/octet-stream")


@app.delete("/api/files")
def api_delete_storage_file(path: str):
    from tools import file_ops
    res = file_ops.delete_storage_file(path)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Không xoá được tệp.")
    return res


# ========== Human-in-the-loop Approvals ==========

@app.get("/api/approvals")
def api_list_approvals(status: str | None = "pending"):
    return {"ok": True, "items": db.list_pending_approvals(status=status)}


class _ApproveIn(_BM):
    override_text: str | None = None


@app.post("/api/approvals/{approval_id}/approve")
async def api_approve_draft(approval_id: int, data: _ApproveIn | None = None):
    from agent.runner import execute_approved_action
    override = data.override_text if data else None
    res = await execute_approved_action(approval_id, override_text=override)
    if not res.get("ok"):
        return JSONResponse(status_code=400, content=res)
    return res


@app.post("/api/approvals/{approval_id}/reject")
def api_reject_draft(approval_id: int):
    row = db.get_pending_approval(approval_id)
    if not row:
        raise HTTPException(404, "Không tìm thấy bản nháp.")
    db.resolve_pending_approval(approval_id, "rejected")
    return {"ok": True, "approval_id": approval_id}


# ========== Web / PWA Notification Center ==========

@app.get("/api/notifications")
def api_list_notifications(unread_only: int = 0, since_id: int = 0, limit: int = 20):
    items = db.list_notifications(unread_only=bool(unread_only), since_id=max(0, since_id), limit=min(limit, 100))
    return {
        "ok": True,
        "unread_count": db.count_unread_notifications(),
        "items": items,
    }


class _MarkReadIn(_BM):
    notification_id: int | None = None


@app.post("/api/notifications/read")
def api_mark_notifications_read(data: _MarkReadIn | None = None):
    nid = data.notification_id if data else None
    updated = db.mark_notifications_read(nid)
    return {"ok": True, "updated": updated, "unread_count": db.count_unread_notifications()}


# ========== AI Error Doctor & Execution Housekeeping ==========

@app.post("/api/executions/{execution_id}/diagnose")
async def api_diagnose_execution(execution_id: int):
    from agent.doctor import diagnose_execution
    res = await diagnose_execution(execution_id)
    if not res.get("ok"):
        raise HTTPException(404, res.get("error") or "Không chẩn đoán được.")
    return res


class _PruneIn(_BM):
    keep_last: int = 50


@app.post("/api/executions/prune")
def api_prune_executions(data: _PruneIn | None = None):
    keep = max(0, int(data.keep_last if data else 50))
    deleted = db.prune_executions(keep_last=keep) if keep > 0 else 0
    if keep == 0:
        with db.connect() as conn:
            deleted = conn.execute("DELETE FROM executions WHERE status != 'running'").rowcount
    return {"ok": True, "deleted": deleted}


# ========== Vacation / Global Pause-All Mode ==========

class _VacationIn(_BM):
    paused: bool
    hours: int | None = None


@app.get("/api/vacation")
def api_get_vacation():
    from scheduler.engine import get_vacation_state
    return {"ok": True, **get_vacation_state()}


@app.post("/api/vacation")
def api_set_vacation(data: _VacationIn):
    from datetime import timedelta
    from api.web import _now_local
    from scheduler.engine import get_vacation_state
    if not data.paused:
        db.set_settings({"PAUSE_ALL_ACTIVE": "0", "PAUSE_ALL_UNTIL": ""})
    else:
        until_str = ""
        if data.hours and data.hours > 0:
            until_dt = _now_local() + timedelta(hours=min(int(data.hours), 24 * 90))
            until_str = until_dt.isoformat()
        db.set_settings({"PAUSE_ALL_ACTIVE": "1", "PAUSE_ALL_UNTIL": until_str})
    return {"ok": True, **get_vacation_state()}


# ========== 1-Click Backup & Restore ==========

@app.get("/api/backup/export")
def api_export_backup():
    payload = db.export_backup_data()
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": 'attachment; filename="tempo-backup.json"'},
    )


_MAX_BACKUP_IMPORT_BYTES = 1_048_576  # 1 MiB


@app.post("/api/backup/import")
async def api_import_backup(request: Request):
    import json
    raw = await request.body()
    if len(raw) > _MAX_BACKUP_IMPORT_BYTES:
        raise HTTPException(
            413,
            "Tệp sao lưu quá lớn (tối đa 1 MB). Vui lòng kiểm tra lại tệp JSON.",
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(400, "Tệp sao lưu không phải định dạng JSON hợp lệ.")
    if not isinstance(data, dict):
        raise HTTPException(400, "Nội dung tệp sao lưu phải là đối tượng JSON (object).")
    try:
        res = db.import_backup_data(data)
        from core.config import load_db_overrides
        load_db_overrides()
        notify_scheduler_reload()
        return res
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ========== Conversational Assistant Chat (REST + SSE Streaming + Direct File/Image Upload) ==========

class _AssistantChatIn(_BM):
    message: str = _Field("", max_length=8000)
    require_approval: bool = False
    attachments: list[dict] | None = None
    thread_id: int | None = None
    regenerate: bool = False


class _AssistantThreadCreateIn(_BM):
    title: str = _Field("Cuộc trò chuyện mới", max_length=80)


class _AssistantUploadIn(_BM):
    filename: str = _Field(..., min_length=1, max_length=255)
    content_b64: str = _Field(..., min_length=1)
    mime_type: str = ""


class _IntentCheckIn(_BM):
    text: str = _Field("", max_length=4000)


@app.post("/api/assistant/classify-intent")
def api_classify_assistant_intent(data: _IntentCheckIn):
    from agent.telegram_bot import _has_schedule_intent
    txt = (data.text or "").strip()
    is_sched = bool(txt and _has_schedule_intent(txt))
    return {"ok": True, "intent": "schedule" if is_sched else "assistant"}


@app.get("/api/assistant/memory")
def api_get_assistant_memory():
    mem = db.get_assistant_memory() or {"content": "", "updated_at": None}
    return {"ok": True, "content": mem.get("content") or "", "updated_at": mem.get("updated_at")}


@app.delete("/api/assistant/memory")
def api_clear_assistant_memory():
    db.clear_assistant_memory()
    return {"ok": True}


@app.get("/api/assistant/threads")
def api_list_assistant_threads():
    from api.web import _to_local
    rows = db.list_chat_threads(limit=30)
    items = [
        {
            **r,
            "updated_local": _to_local(r.get("updated_at"), "%H:%M · %d/%m") if r.get("updated_at") else "",
        }
        for r in rows
    ]
    return {"ok": True, "threads": items}


@app.post("/api/assistant/threads")
def api_create_assistant_thread(data: _AssistantThreadCreateIn | None = None):
    from api.web import _to_local
    t = db.create_chat_thread(title=(data.title if data else "Cuộc trò chuyện mới"))
    t["updated_local"] = _to_local(t.get("updated_at"), "%H:%M · %d/%m") if t.get("updated_at") else ""
    return {"ok": True, "thread": t}


@app.delete("/api/assistant/threads/{thread_id}")
def api_delete_assistant_thread(thread_id: int):
    db.delete_chat_thread(thread_id)
    return {"ok": True}


@app.post("/api/assistant/upload")
async def api_assistant_upload(data: _AssistantUploadIn):
    """Thin-Client / Zero-Install upload: user attaches a document or image in /chat,
    and the Server extracts text (Word/Excel/PPT/PDF) or runs Vision OCR (PNG/JPG/WebP)."""
    import base64
    import re
    from tools import doc_reader, file_ops

    clean_name = re.sub(r"[^a-zA-Z0-9._\-\u00C0-\u024F\u1E00-\u1EFF ]+", "_", Path(data.filename).name).strip()
    if not clean_name or clean_name.lower().startswith(".env") or clean_name.lower().endswith(".key"):
        raise HTTPException(400, "Tên tệp không được phép tải lên.")

    try:
        raw = base64.b64decode(data.content_b64, validate=False)
    except Exception:
        raise HTTPException(400, "Dữ liệu tệp đính kèm không hợp lệ.")

    if not raw:
        raise HTTPException(400, "Tệp đính kèm đang trống.")
    if len(raw) > doc_reader.MAX_BINARY_DOC_BYTES:
        raise HTTPException(413, "Tệp đính kèm quá lớn (tối đa 8 MB).")

    rel_path = f"uploads/{clean_name}"
    target, err = file_ops._resolve_safe_path(rel_path)
    if err or target is None:
        raise HTTPException(400, err or "Đường dẫn tệp không hợp lệ.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)

    ext = Path(clean_name).suffix.lower()
    extracted_text = ""
    fmt = ext.lstrip(".") or "text"

    if doc_reader.is_binary_document_path(clean_name):
        parsed = doc_reader.extract_document_bytes(raw, filename=clean_name)
        if not parsed.get("ok"):
            raise HTTPException(400, parsed.get("error") or "Không đọc được tài liệu.")
        extracted_text = parsed.get("content") or ""
        if parsed.get("note") and not extracted_text.strip():
            extracted_text = f"({parsed['note']})"
        fmt = parsed.get("format") or fmt
    elif doc_reader.is_image_path(clean_name):
        fmt = "image"
        mime = (data.mime_type or "").strip() or doc_reader.image_mime_for_path(clean_name)
        try:
            from agent.llm import get_llm
            llm = get_llm()
            if hasattr(llm, "analyze_image_b64"):
                v_resp = await llm.analyze_image_b64(data.content_b64, mime_type=mime)
                extracted_text = (v_resp.content or "").strip()
        except Exception as exc:  # noqa: BLE001
            extracted_text = f"(Đã lưu hình ảnh {clean_name}; lưu ý dịch vụ AI chưa phản hồi Vision OCR: {exc})"
    else:
        extracted_text = raw[:200_000].decode("utf-8", errors="replace")

    return {
        "ok": True,
        "filename": clean_name,
        "storage_path": rel_path,
        "size": len(raw),
        "format": fmt,
        "extracted_text": extracted_text[:30_000],
    }


@app.get("/api/assistant/history")
def api_assistant_history(limit: int = 50, thread_id: int | None = None):
    from agent.assistant import enrich_chat_message_approvals
    from api.web import _output_md, _to_local
    rows = db.list_chat_messages(limit=max(1, min(int(limit or 50), 200)), thread_id=thread_id)
    items = []
    for r in rows:
        enriched = enrich_chat_message_approvals(r)
        items.append({
            **enriched,
            "content_html": str(_output_md(r.get("content") or "")) if r.get("role") == "assistant" else "",
            "created_local": _to_local(r.get("created_at"), "%H:%M") if r.get("created_at") else "",
        })
    return {"ok": True, "messages": items}


@app.delete("/api/assistant/history")
def api_clear_assistant_history(thread_id: int | None = None):
    deleted = db.clear_chat_messages(thread_id=thread_id)
    return {"ok": True, "deleted": deleted}


@app.post("/api/assistant/chat")
async def api_assistant_chat(data: _AssistantChatIn):
    from agent.assistant import run_assistant_turn
    if not (data.message or "").strip() and not data.attachments and not data.regenerate:
        raise HTTPException(422, "Vui lòng nhập nội dung hoặc đính kèm tệp.")
    res = await run_assistant_turn(
        data.message,
        require_approval=bool(data.require_approval),
        attachments=data.attachments,
        thread_id=data.thread_id,
        regenerate=bool(data.regenerate),
    )
    if isinstance(res, dict) and res.get("status") == "blocked":
        return JSONResponse(status_code=429, content=res)
    return res


@app.post("/api/assistant/chat/stream")
async def api_assistant_chat_stream(data: _AssistantChatIn):
    import json as _json
    from fastapi.responses import StreamingResponse
    from agent.assistant import stream_assistant_turn

    if not (data.message or "").strip() and not data.attachments and not data.regenerate:
        raise HTTPException(422, "Vui lòng nhập nội dung hoặc đính kèm tệp.")

    async def _sse_gen():
        async for ev in stream_assistant_turn(
            data.message,
            require_approval=bool(data.require_approval),
            attachments=data.attachments,
            thread_id=data.thread_id,
            regenerate=bool(data.regenerate),
        ):
            yield f"data: {_json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        _sse_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )



