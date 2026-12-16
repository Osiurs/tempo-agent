"""Web UI routes — serves HTML pages (Jinja2) + HTMX partials."""
from __future__ import annotations

import re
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


# ==================== timezone / formatting ====================

def _tz():
    try:
        return ZoneInfo(config.timezone)
    except Exception:
        return timezone.utc


def _now_local() -> datetime:
    return datetime.now(_tz())


def _to_local(value, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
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
    return dt.astimezone(_tz()).strftime(fmt)


def _format_vn_date(dt: datetime) -> str:
    names = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ nhật"]
    return f"{names[dt.weekday()]}, {dt.day} tháng {dt.month}"


def _format_duration_vi(seconds) -> str:
    if seconds is None:
        return "—"
    s = float(seconds)
    if s < 60:
        return f"{s:.1f}s".replace(".", ",")
    m = s / 60
    if m < 60:
        return f"{m:.1f} phút".replace(".", ",")
    h = m / 60
    return f"{h:.1f} giờ".replace(".", ",")


def _format_uptime(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d:
        return f"{d}d {h:02d}h"
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m"


def _cron_from_cfg(cfg) -> str | None:
    if not cfg or cfg.get("type") != "cron":
        return None
    return " ".join(str(cfg.get(k, "*")) for k in ("minute", "hour", "day", "month", "day_of_week"))


def _cron_to_vi(cron) -> str:
    if not cron:
        return ""
    parts = cron.split()
    if len(parts) != 5:
        return cron
    mi, hr, dom, mon, dow = parts
    DOW = {"0": "CN", "1": "T2", "2": "T3", "3": "T4", "4": "T5", "5": "T6", "6": "T7", "7": "CN"}
    m = re.match(r"\*/(\d+)$", mi)
    if m and hr == "*":
        return f"mỗi {m.group(1)} phút"
    m = re.match(r"\*/(\d+)$", hr)
    if mi == "0" and m and dow == "*":
        return f"mỗi {m.group(1)} giờ"
    if mi.isdigit() and hr == "*" and dow == "*":
        return f"mỗi giờ, phút :{int(mi):02d}"
    if mi.isdigit() and hr.isdigit() and dow == "*" and dom == "*":
        return f"{int(hr):02d}:{int(mi):02d} hàng ngày"
    if mi.isdigit() and hr.isdigit() and dow != "*" and dom == "*":
        if "-" in dow:
            a, b = dow.split("-")
            label = f"{DOW.get(a, a)} đến {DOW.get(b, b)}"
        elif "," in dow:
            label = " ".join(DOW.get(x, x) for x in dow.split(","))
        else:
            label = DOW.get(dow, dow)
        return f"{label} {int(hr):02d}:{int(mi):02d}"
    return cron


def _parse_error(err) -> dict:
    """Return {'user': str, 'raw': str, 'status': int|None} from a stored error.

    Newer executions store a JSON object with user/raw/status; older ones store a
    plain string. The plain string is shown as both user and raw to stay readable.
    """
    if not err:
        return {"user": "", "raw": "", "status": None}
    s = str(err)
    if s and s[0] == "{":
        import json as _json
        try:
            data = _json.loads(s)
            if isinstance(data, dict) and "user" in data:
                return {
                    "user": str(data.get("user", "")),
                    "raw": str(data.get("raw", "")),
                    "status": data.get("status"),
                }
        except (_json.JSONDecodeError, TypeError):
            pass
    return {"user": s, "raw": s, "status": None}


def _error_user(err) -> str:
    return _parse_error(err)["user"]


def _error_raw(err) -> str:
    return _parse_error(err)["raw"]


templates.env.filters["localtime"] = _to_local
templates.env.filters["duration_vi"] = _format_duration_vi
templates.env.filters["cron_vi"] = _cron_to_vi
templates.env.filters["error_user"] = _error_user
templates.env.filters["error_raw"] = _error_raw

router = APIRouter(include_in_schema=False)


# ==================== render helper + global ctx ====================

def _nav_counts():
    try:
        from core import connectors as conn_db
        return {
            "activities": len(db.list_activities()),
            "profiles": len(db.list_profiles()),
            "connectors": len(conn_db.list_connectors()),
            "machines": len(db.list_machines()),
        }
    except Exception:
        return None


def _system_status() -> dict:
    try:
        from api.main import START_TIME
        uptime = _format_uptime(datetime.utcnow() - START_TIME)
    except Exception:
        uptime = "—"
    model = (config.llm_model or "").split(":")[-1][:20] or None
    return {"model": model, "timezone": config.timezone, "uptime": uptime}


def _tpl(request: Request, name: str, **ctx):
    ctx.setdefault("nav_counts", _nav_counts())
    ctx.setdefault("status", _system_status())
    return templates.TemplateResponse(request=request, name=name, context=ctx)


def _attach_profile_names(activities: list[dict], profiles: list[dict]) -> list[dict]:
    pmap = {p["id"]: p["name"] for p in profiles}
    for a in activities:
        a["profile_name"] = pmap.get(a["profile_id"], "?")
    return activities


def _attach_activity_counts(profiles: list[dict]) -> list[dict]:
    for p in profiles:
        p["activity_count"] = len(db.list_activities(profile_id=p["id"]))
    return profiles


# ==================== dashboard data ====================

def _parse_hhmm(s) -> float:
    parts = str(s).split(":")
    h = int(parts[0])
    m = int(parts[1]) if len(parts) > 1 else 0
    return h + m / 60


def _build_timeline(activities, profiles, executions_today):
    try:
        from croniter import croniter
    except Exception:
        croniter = None
    pmap = {p["id"]: p for p in profiles}
    now = _now_local()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = midnight + timedelta(days=1)

    fails_by_act = {}
    for e in executions_today:
        if e.get("status") in ("failed", "timeout"):
            try:
                dt = datetime.fromisoformat(str(e["started_at"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                lt = dt.astimezone(_tz())
                fails_by_act.setdefault(e["activity_id"], []).append(lt.hour + lt.minute / 60)
            except Exception:
                pass

    rows = []
    for a in activities:
        if not a.get("enabled") or a.get("trigger_type") != "schedule":
            continue
        cfg = a.get("trigger_config") or {}
        cron = _cron_from_cfg(cfg)
        p = pmap.get(a["profile_id"])
        profile_name = p["name"] if p else "?"
        band = None
        if p and p.get("time_window"):
            tw = p["time_window"]
            try:
                band = {
                    "start": _parse_hhmm(tw.get("start", "0:0")),
                    "end": _parse_hhmm(tw.get("end", "23:59")),
                }
            except Exception:
                band = None
        meta_cron = _cron_to_vi(cron)
        meta = f"{profile_name} - {meta_cron}" if meta_cron else profile_name
        marks = []
        if cron and croniter:
            try:
                itr = croniter(cron, midnight)
                while True:
                    nxt = itr.get_next(datetime)
                    if nxt >= tomorrow:
                        break
                    h = nxt.hour + nxt.minute / 60
                    kind = "ok" if nxt <= now else "next"
                    marks.append({"hour": h, "kind": kind})
            except Exception:
                pass
        elif cfg.get("type") == "interval":
            step = cfg.get("seconds") or (cfg.get("minutes") or 0) * 60 or (cfg.get("hours") or 0) * 3600
            if step:
                t = midnight
                while t < tomorrow:
                    h = t.hour + t.minute / 60
                    kind = "ok" if t <= now else "next"
                    marks.append({"hour": h, "kind": kind})
                    t += timedelta(seconds=step)

        for fh in fails_by_act.get(a["id"], []):
            replaced = False
            for m in marks:
                if abs(m["hour"] - fh) < 0.5 and m["kind"] == "ok":
                    m["kind"] = "fail"
                    replaced = True
                    break
            if not replaced:
                marks.append({"hour": fh, "kind": "fail"})

        rows.append({"id": a["id"], "name": a["name"], "meta": meta, "band": band, "marks": marks})
        if len(rows) >= 6:
            break
    return rows


def _build_queue(activities, profiles, limit=4):
    try:
        from croniter import croniter
    except Exception:
        return []
    pmap = {p["id"]: p["name"] for p in profiles}
    now = _now_local()
    horizon = now + timedelta(hours=48)
    upcoming = []
    for a in activities:
        if not a.get("enabled") or a.get("trigger_type") != "schedule":
            continue
        cfg = a.get("trigger_config") or {}
        cron = _cron_from_cfg(cfg)
        if not cron:
            continue
        try:
            nxt = croniter(cron, now).get_next(datetime)
            if nxt.tzinfo is None:
                nxt = nxt.replace(tzinfo=_tz())
            if nxt <= horizon:
                upcoming.append((nxt, {
                    "id": a["id"], "name": a["name"],
                    "profile": pmap.get(a["profile_id"], "?"),
                    "trigger": _cron_to_vi(cron),
                    "at": nxt,
                }))
        except Exception:
            pass
    upcoming.sort(key=lambda x: x[0])
    out = []
    for dt, item in upcoming[:limit]:
        delta = dt - now
        mins = int(delta.total_seconds() // 60)
        if mins < 60:
            eta = f"sau {mins} phút"
        elif mins < 60 * 24:
            h, m = divmod(mins, 60)
            eta = f"sau {h}g {m:02d}p"
        else:
            eta = "ngày mai" if dt.date() == (now + timedelta(days=1)).date() else dt.strftime("%d/%m")
        item["time"] = dt.strftime("%H:%M")
        item["eta"] = eta
        out.append(item)
    return out


# ==================== Pages ====================

@router.get("/", response_class=HTMLResponse)
def page_dashboard(request: Request):
    now = _now_local()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    utc_cutoff = midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    utc_prev = (midnight - timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    profiles = db.list_profiles()
    activities = db.list_activities()
    all_execs = db.list_executions(limit=500)

    today = [e for e in all_execs if e["started_at"] >= utc_cutoff]
    prev_day = [e for e in all_execs if utc_prev <= e["started_at"] < utc_cutoff]

    def _count_ok(items):
        return sum(1 for e in items if e.get("status") == "success")

    def _count_fail(items):
        return sum(1 for e in items if e.get("status") in ("failed", "timeout"))

    runs_today = len(today)
    ok_today = _count_ok(today)
    fail_today = _count_fail(today)
    success_pct_val = (ok_today / runs_today * 100) if runs_today else None
    tokens_today = sum((e.get("tokens_used") or 0) for e in today)

    durations = []
    for e in today:
        try:
            if e.get("finished_at"):
                s = datetime.fromisoformat(str(e["started_at"]).replace("Z", "+00:00"))
                f = datetime.fromisoformat(str(e["finished_at"]).replace("Z", "+00:00"))
                durations.append((f - s).total_seconds())
        except Exception:
            pass
    avg_dur = (sum(durations) / len(durations)) if durations else None
    max_dur = max(durations) if durations else None

    amap = {a["id"]: a["name"] for a in activities}
    pmap_name = {p["id"]: p["name"] for p in profiles}
    activity_profile = {a["id"]: a["profile_id"] for a in activities}
    recent = db.list_executions(limit=8)
    recent_runs = []
    for e in recent:
        dur = None
        try:
            if e.get("finished_at"):
                s = datetime.fromisoformat(str(e["started_at"]).replace("Z", "+00:00"))
                f = datetime.fromisoformat(str(e["finished_at"]).replace("Z", "+00:00"))
                dur = (f - s).total_seconds()
        except Exception:
            pass
        tools_str = ""
        try:
            with db.connect() as con:
                rows = con.execute(
                    "SELECT tool_name FROM action_logs WHERE execution_id=? ORDER BY id LIMIT 3",
                    (e["id"],),
                ).fetchall()
                tools_str = ", ".join(r["tool_name"] for r in rows)
        except Exception:
            pass
        recent_runs.append({
            "id": e["id"],
            "activity_id": e["activity_id"],
            "name": amap.get(e["activity_id"], f"Activity #{e['activity_id']}"),
            "profile": pmap_name.get(activity_profile.get(e["activity_id"]), "?"),
            "at": _to_local(e["started_at"], "%H:%M:%S"),
            "tools": tools_str or "—",
            "dur": _format_duration_vi(dur) if dur is not None else "—",
            "tok": f"{e.get('tokens_used') or 0:,}".replace(",", " "),
            "status": e.get("status"),
        })

    error_items = []
    seen = set()
    for e in today:
        if e.get("status") in ("failed", "timeout") and e["activity_id"] not in seen:
            seen.add(e["activity_id"])
            error_items.append({
                "activity_id": e["activity_id"],
                "execution_id": e["id"],
                "name": amap.get(e["activity_id"], f"Activity #{e['activity_id']}"),
                "at": _to_local(e["started_at"], "%H:%M"),
                "error": (e.get("error") or "").strip().split("\n")[0][:120] or "Không có chi tiết lỗi",
            })
            if len(error_items) >= 3:
                break

    timeline_rows = _build_timeline(activities, profiles, today)
    queue = _build_queue(activities, profiles)
    next_minute_label = None
    if queue:
        try:
            mins = int((queue[0].get("at") - now).total_seconds() // 60)
            if mins < 0:
                mins = 0
            next_minute_label = f"{mins} phút"
        except Exception:
            next_minute_label = queue[0].get("eta")

    runs_delta = runs_today - len(prev_day)

    return _tpl(request, "dashboard.html",
        date_label=_format_vn_date(now),
        now_hour=now.hour + now.minute / 60,
        runs_today=runs_today,
        ok_today=ok_today,
        fail_today=fail_today,
        runs_delta=runs_delta,
        success_pct=f"{success_pct_val:.1f}".replace(".", ",") if success_pct_val is not None else "—",
        tokens_today=f"{tokens_today:,}".replace(",", " "),
        avg_dur=_format_duration_vi(avg_dur) if avg_dur else "—",
        max_dur=_format_duration_vi(max_dur) if max_dur else None,
        timeline_rows=timeline_rows,
        queue=queue,
        error_items=error_items,
        recent_runs=recent_runs,
        next_minute_label=next_minute_label,
    )


@router.get("/profiles", response_class=HTMLResponse)
def page_profiles(request: Request):
    profiles = _attach_activity_counts(db.list_profiles())
    return _tpl(request, "profiles.html", profiles=profiles)


@router.get("/activities", response_class=HTMLResponse)
def page_activities(request: Request, profile: int | None = None):
    profiles = db.list_profiles()
    activities = db.list_activities(profile_id=profile)
    _attach_profile_names(activities, profiles)
    return _tpl(request, "activities.html",
        profiles=profiles, activities=activities, current_profile=profile,
    )


@router.get("/activities/{activity_id}", response_class=HTMLResponse)
def page_activity_detail(request: Request, activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404)
    profiles = db.list_profiles()
    pmap = {p["id"]: p for p in profiles}
    a["profile_name"] = pmap.get(a["profile_id"], {}).get("name", "?")

    cron = _cron_from_cfg(a.get("trigger_config"))
    schedule_vi = _cron_to_vi(cron) if cron else None

    executions = db.list_executions(activity_id=activity_id, limit=20)

    ok = sum(1 for e in executions if e.get("status") == "success")
    fail = sum(1 for e in executions if e.get("status") in ("failed", "timeout"))
    total = len(executions)
    success_pct = f"{(ok/total*100):.1f}".replace(".", ",") if total else "—"
    tokens_total = sum((e.get("tokens_used") or 0) for e in executions)

    durations = []
    for e in executions:
        try:
            if e.get("finished_at"):
                s = datetime.fromisoformat(str(e["started_at"]).replace("Z", "+00:00"))
                f = datetime.fromisoformat(str(e["finished_at"]).replace("Z", "+00:00"))
                durations.append((f - s).total_seconds())
        except Exception:
            pass
    avg_dur = (sum(durations) / len(durations)) if durations else None

    next_run = None
    if a.get("enabled") and cron:
        try:
            from croniter import croniter
            nxt = croniter(cron, _now_local()).get_next(datetime)
            if nxt.tzinfo is None:
                nxt = nxt.replace(tzinfo=_tz())
            next_run = nxt.strftime("%H:%M · %d/%m")
        except Exception:
            pass

    for e in executions:
        try:
            with db.connect() as con:
                rows = con.execute(
                    "SELECT tool_name FROM action_logs WHERE execution_id=? ORDER BY id LIMIT 3",
                    (e["id"],),
                ).fetchall()
                e["tools_str"] = ", ".join(r["tool_name"] for r in rows) or "—"
        except Exception:
            e["tools_str"] = "—"

    return _tpl(request, "activity_detail.html",
        activity=a,
        profiles=profiles,
        cron=cron, schedule_vi=schedule_vi,
        executions=executions,
        stats={
            "total": total, "ok": ok, "fail": fail,
            "success_pct": success_pct,
            "tokens_total": f"{tokens_total:,}".replace(",", " "),
            "avg_dur": _format_duration_vi(avg_dur) if avg_dur else "—",
        },
        next_run=next_run,
    )


@router.get("/executions", response_class=HTMLResponse)
def page_executions(request: Request, activity: int | None = None):
    activities = db.list_activities()
    amap = {a["id"]: a["name"] for a in activities}
    executions = db.list_executions(activity_id=activity, limit=100)
    for e in executions:
        e["activity_name"] = amap.get(e["activity_id"])
    return _tpl(request, "executions.html", executions=executions)


# ==================== HTMX partials ====================

@router.post("/profiles/{profile_id}/toggle", response_class=HTMLResponse)
def htmx_toggle_profile(request: Request, profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404)
    db.update_profile(profile_id, enabled=not p["enabled"])
    p = db.get_profile(profile_id)
    p["activity_count"] = len(db.list_activities(profile_id=profile_id))
    return _tpl(request, "partials/profile_card.html", profile=p)


@router.delete("/profiles/{profile_id}", response_class=HTMLResponse)
def htmx_delete_profile(profile_id: int):
    db.delete_profile(profile_id)
    return HTMLResponse("")


@router.post("/activities/{activity_id}/toggle", response_class=HTMLResponse)
def htmx_toggle_activity(request: Request, activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404)
    db.update_activity(activity_id, enabled=not a["enabled"])
    a = db.get_activity(activity_id)
    p = db.get_profile(a["profile_id"])
    a["profile_name"] = p["name"] if p else "?"
    return _tpl(request, "partials/activity_card.html", activity=a)


@router.delete("/activities/{activity_id}", response_class=HTMLResponse)
def htmx_delete_activity(activity_id: int):
    db.delete_activity(activity_id)
    return HTMLResponse("")


@router.post("/activities/{activity_id}/run")
async def htmx_run_activity(activity_id: int):
    tool_registry.load_builtin_tools()
    return await run_activity(activity_id)


# ==================== Setup wizard ====================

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
    key = current["LLM_API_KEY"] or ""
    current["LLM_API_KEY_MASKED"] = ("•" * max(0, len(key) - 4) + key[-4:]) if key else ""
    return _tpl(request, "setup.html", cfg=current)


# ==================== Template gallery ====================

@router.get("/templates", response_class=HTMLResponse)
def page_templates(request: Request):
    from core.activity_templates import TEMPLATES
    profiles = db.list_profiles()
    return _tpl(request, "templates.html", items=TEMPLATES, profiles=profiles)


# ==================== Connectors ====================

@router.get("/connectors", response_class=HTMLResponse)
def page_connectors(request: Request):
    from tools.connectors.base import all_types
    from core import connectors as conn_db
    return _tpl(request, "connectors.html",
        connectors=conn_db.list_connectors(),
        types=[{
            "type": t.type, "label": t.label, "icon": t.icon,
            "description": t.description, "docs_url": t.docs_url,
            "fields": [f.__dict__ for f in t.fields],
            "tool_names": t.tool_names,
        } for t in all_types()],
    )


# ==================== Machines (paired MCP companions) ====================

@router.get("/machines", response_class=HTMLResponse)
def page_machines(request: Request):
    from agent import mcp_bridge
    machines = []
    for m in db.list_machines():
        machines.append({
            **m,
            "online": mcp_bridge.get_session(m["id"]) is not None,
            "last_seen_local": _to_local(m.get("last_seen_at")) if m.get("last_seen_at") else "",
        })
    # Public base URL for ws:// hint — fall back to the request's own host.
    ws_host = request.url.netloc
    ws_scheme = "wss" if request.url.scheme == "https" else "ws"
    ws_base = f"{ws_scheme}://{ws_host}"
    return _tpl(request, "machines.html",
                machines=machines, ws_base=ws_base)
