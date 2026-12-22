"""Web UI routes — serves HTML pages (Jinja2) + HTMX partials."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates

from agent import tools as tool_registry
from agent.llm import is_local_endpoint
from agent.runner import run_activity
from core import db
from core.config import config
from scheduler.engine import is_scheduler_running, notify_scheduler_reload
from scheduler.resolver import is_in_window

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
    total = max(0, int(delta.total_seconds()))
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d:
        return f"{d} ngày {h}g"
    if h:
        return f"{h}g {m:02d}p"
    return f"{m} phút"


_TZ_LABELS_VI = {
    "Asia/Ho_Chi_Minh": "Việt Nam (GMT+7)",
    "Asia/Saigon": "Việt Nam (GMT+7)",
    "Asia/Bangkok": "GMT+7",
    "UTC": "Quốc tế (UTC)",
    "Asia/Tokyo": "Nhật Bản (GMT+9)",
    "Asia/Singapore": "Singapore (GMT+8)",
    "Europe/London": "London (Anh)",
    "America/Los_Angeles": "Los Angeles (Mỹ)",
}

_PROFILE_LABELS_VI = {
    "General": "Chung",
    "Work": "Công việc",
    "Personal": "Cá nhân",
    "Default": "Mặc định",
}


def _timezone_vi(tz_name: str | None) -> str:
    raw = (tz_name or "").strip()
    return _TZ_LABELS_VI.get(raw, raw or "—")


def _profile_name_vi(name: str | None) -> str:
    raw = str(name or "").strip()
    return _PROFILE_LABELS_VI.get(raw, raw or "?")


def _cron_from_cfg(cfg) -> str | None:
    if not cfg or cfg.get("type") != "cron":
        return None
    return " ".join(str(cfg.get(k, "*")) for k in ("minute", "hour", "day", "month", "day_of_week"))


_DOW_MAP = {
    "0": "CN", "1": "T2", "2": "T3", "3": "T4", "4": "T5", "5": "T6", "6": "T7", "7": "CN",
    "mon": "T2", "tue": "T3", "wed": "T4", "thu": "T5", "fri": "T6", "sat": "T7", "sun": "CN",
}


def _dow_to_vi(dow: str) -> str:
    low = dow.strip().lower()
    if low == "*":
        return "hàng ngày"
    parts = []
    for seg in low.split(","):
        if "-" in seg:
            a, b = seg.split("-", 1)
            parts.append(f"{_DOW_MAP.get(a, a)} đến {_DOW_MAP.get(b, b)}")
        else:
            parts.append(_DOW_MAP.get(seg, seg))
    return ", ".join(parts)


def _cron_to_vi(cron) -> str:
    if not cron:
        return ""
    parts = str(cron).strip().split()
    if len(parts) != 5:
        return str(cron)
    mi, hr, dom, mon, dow = parts

    m = re.match(r"^\*/(\d+)$", mi)
    if m and hr == "*" and dom == "*" and mon == "*":
        prefix = "" if dow == "*" else f"{_dow_to_vi(dow)}, "
        return f"{prefix}mỗi {m.group(1)} phút"

    m = re.match(r"^\*/(\d+)$", hr)
    if mi.isdigit() and m and dom == "*" and mon == "*":
        prefix = "" if dow == "*" else f"{_dow_to_vi(dow)}, "
        return f"{prefix}mỗi {m.group(1)} giờ"

    m = re.match(r"^(\d+)-(\d+)/(\d+)$", hr)
    if mi.isdigit() and m and dom == "*" and mon == "*":
        prefix = "" if dow == "*" else f"{_dow_to_vi(dow)}, "
        return f"{prefix}mỗi {m.group(3)} giờ ({int(m.group(1)):02d}h–{int(m.group(2)):02d}h)"

    if mi.isdigit() and hr == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"mỗi giờ, phút :{int(mi):02d}"

    if mi.isdigit() and re.match(r"^\d+(,\d+)+$", hr) and dom == "*" and mon == "*":
        times = ", ".join(f"{int(h):02d}:{int(mi):02d}" for h in hr.split(","))
        if dow == "*":
            return f"mỗi ngày lúc {times}"
        return f"{_dow_to_vi(dow)} lúc {times}"

    if mi.isdigit() and hr.isdigit() and dom == "*" and mon == "*":
        t_str = f"{int(hr):02d}:{int(mi):02d}"
        if dow == "*":
            return f"{t_str} hàng ngày"
        return f"{_dow_to_vi(dow)} lúc {t_str}"

    if mi.isdigit() and hr.isdigit() and dom.isdigit() and mon == "*" and dow == "*":
        return f"ngày {int(dom)} hàng tháng lúc {int(hr):02d}:{int(mi):02d}"

    return str(cron)


def _interval_to_vi(cfg: dict) -> str:
    if not cfg:
        return ""
    if cfg.get("type") == "date" and cfg.get("run_date"):
        try:
            dt = datetime.fromisoformat(str(cfg["run_date"]).replace("Z", "+00:00"))
            return f"1 lần lúc {dt.strftime('%H:%M · %d/%m/%Y')}"
        except Exception:
            return f"1 lần ({cfg.get('run_date')})"
    if cfg.get("type") != "interval":
        return ""
    if cfg.get("seconds"):
        return f"mỗi {cfg['seconds']} giây"
    if cfg.get("minutes"):
        return f"mỗi {cfg['minutes']} phút"
    if cfg.get("hours"):
        return f"mỗi {cfg['hours']} giờ"
    return "định kỳ"


def _parse_error(err) -> dict:
    """Return {'user': str, 'raw': str, 'status': int|None} from a stored error."""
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


_SAFE_INTERNAL_ROUTES = (
    "/machines",
    "/setup",
    "/connectors",
    "/inbox",
    "/activities",
    "/templates",
    "/chat",
    "/profiles",
    "/executions",
)
_MD_LINK = re.compile(
    r"\[([^\[\]\n]+?)\]\(\s*((?:https?://|/api/files/download\?path=|/[a-z][a-z0-9_\-/]*(?:#[a-z0-9_\-]+)?)[^\s\)\"'\<\>]*)\s*\)"
)
_MD_FENCE = re.compile(r"```([a-zA-Z0-9_+\-]*)\n([\s\S]*?)```")
_MD_BOLD = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_ITALIC = re.compile(r"(?<![*\w])\*([^*\n]+?)\*(?!\w)")
_MD_CODE = re.compile(r"`([^`\n]+?)`")
_MD_H = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
_MD_LI = re.compile(r"^\s*[-*]\s+(.+)$", re.MULTILINE)
_MD_OLI = re.compile(r"^\s*(\d+)\.\s+(.+)$", re.MULTILINE)
_TABLE_SEP_CELL = re.compile(r"^:?-{2,}:?$")


def _is_safe_internal_route(url: str) -> bool:
    base = url.split("#", 1)[0].split("?", 1)[0].rstrip("/") or "/"
    if base in _SAFE_INTERNAL_ROUTES:
        return True
    if base.startswith("/activities/") and base[len("/activities/"):].isdigit():
        return True
    return False


def _safe_md_link(match: re.Match) -> str:
    label, raw_url = match.group(1), match.group(2)
    # Reject escaped quotes / angle brackets inside URLs to prevent attribute injection
    if any(tok in raw_url for tok in ("&quot;", "&#34;", "&#39;", "&lt;", "&gt;", "\"", "'", "<", ">")):
        return match.group(0)
    low_url = raw_url.lower()
    if low_url.startswith("/api/files/download?path="):
        return (
            f'<a href="{raw_url}" download '
            f'class="text-accent-700 dark:text-accent-400 underline font-semibold">{label}</a>'
        )
    if raw_url.startswith("/") and _is_safe_internal_route(raw_url):
        return (
            f'<a href="{raw_url}" '
            f'class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-accent-50 dark:bg-accent-500/15 '
            f'text-accent-700 dark:text-accent-300 hover:underline font-semibold text-[12.5px]">{label} →</a>'
        )
    if not low_url.startswith(("http://", "https://")):
        return match.group(0)
    return (
        f'<a href="{raw_url}" target="_blank" rel="noopener noreferrer" '
        f'class="text-accent-700 dark:text-accent-400 underline font-medium">{label}</a>'
    )


def _format_inline_md(s: str) -> str:
    s = _MD_LINK.sub(_safe_md_link, s)
    s = _MD_BOLD.sub(r"<strong>\1</strong>", s)
    s = _MD_ITALIC.sub(r"<em>\1</em>", s)
    s = _MD_CODE.sub(r'<code class="bg-zinc-200 dark:bg-zinc-800 rounded px-1 font-mono text-[11px]">\1</code>', s)
    return s


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    parts = re.split(r"(?<!\\)\|", s)
    return [p.replace(r"\|", "|").strip() for p in parts]


def _is_md_table_sep(line: str) -> list[str] | None:
    if "|" not in line:
        return None
    cells = _split_md_table_row(line)
    if not cells or not all(_TABLE_SEP_CELL.match(c) for c in cells):
        return None
    aligns: list[str] = []
    for c in cells:
        if c.startswith(":") and c.endswith(":"):
            aligns.append("text-center")
        elif c.endswith(":"):
            aligns.append("text-right")
        else:
            aligns.append("text-left")
    return aligns


def _extract_gfm_tables(text: str, placeholders: list[str]) -> str:
    """Replace GFM pipe tables with compact single-line HTML table placeholders
    (no internal newlines so `whitespace-pre-wrap` containers render cleanly)."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if (
            i + 1 < n
            and "|" in lines[i]
            and lines[i].strip()
        ):
            aligns = _is_md_table_sep(lines[i + 1])
            headers = _split_md_table_row(lines[i]) if aligns else []
            if aligns and headers and len(headers) >= 1 and len(aligns) == len(headers):
                col_count = len(headers)
                body_rows: list[list[str]] = []
                j = i + 2
                while j < n and "|" in lines[j] and lines[j].strip():
                    if _is_md_table_sep(lines[j]) is not None:
                        j += 1
                        continue
                    row_cells = _split_md_table_row(lines[j])
                    if len(row_cells) < col_count:
                        row_cells.extend([""] * (col_count - len(row_cells)))
                    elif len(row_cells) > col_count:
                        row_cells = row_cells[:col_count]
                    body_rows.append(row_cells)
                    j += 1

                ths = "".join(
                    f'<th class="px-3 py-2 font-semibold text-zinc-800 dark:text-zinc-100 '
                    f'bg-zinc-100/90 dark:bg-zinc-800/90 border-b border-zinc-200 dark:border-zinc-700 '
                    f'{aligns[c]}">{_format_inline_md(headers[c])}</th>'
                    for c in range(col_count)
                )
                trs = []
                for r_idx, r_cells in enumerate(body_rows):
                    row_bg = (
                        "bg-white dark:bg-zinc-900/60"
                        if r_idx % 2 == 0
                        else "bg-zinc-50/80 dark:bg-zinc-900/30"
                    )
                    tds = "".join(
                        f'<td class="px-3 py-2 border-t border-zinc-200/80 dark:border-zinc-800 '
                        f'text-zinc-700 dark:text-zinc-200 align-top {aligns[c]}">'
                        f'{_format_inline_md(r_cells[c])}</td>'
                        for c in range(col_count)
                    )
                    trs.append(f'<tr class="{row_bg}">{tds}</tr>')

                table_html = (
                    '<div class="overflow-x-auto my-2 rounded-xl border border-zinc-200 dark:border-zinc-800 whitespace-normal">'
                    '<table class="min-w-full text-xs border-collapse">'
                    f"<thead><tr>{ths}</tr></thead>"
                    f'<tbody>{"".join(trs)}</tbody>'
                    "</table></div>"
                )
                tok = f"\x00MD_BLOCK_{len(placeholders)}\x00"
                placeholders.append(table_html)
                out.append(tok)
                i = j
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _output_md(text) -> "Markup":
    """Render safe GFM markdown in AI outputs: tables, fenced code blocks, links (external,
    downloads, and safe internal app routes), bold, italic, inline code, headings, and lists.
    Normalizes Unicode to NFC and HTML-escapes first so raw tags/scripts can never execute."""
    import unicodedata
    from markupsafe import Markup, escape
    if text is None:
        return Markup("")
    norm = unicodedata.normalize("NFC", str(text)).replace("\r\n", "\n")
    t = str(escape(norm))

    placeholders: list[str] = []

    def _stash_fence(m: re.Match) -> str:
        code_body = m.group(2).strip("\n")
        html_block = (
            '<pre class="my-2 p-3 rounded-xl bg-zinc-900 text-zinc-100 font-mono text-xs '
            f'overflow-x-auto whitespace-pre"><code>{code_body}</code></pre>'
        )
        tok = f"\x00MD_BLOCK_{len(placeholders)}\x00"
        placeholders.append(html_block)
        return tok

    t = _MD_FENCE.sub(_stash_fence, t)
    t = _extract_gfm_tables(t, placeholders)
    t = _format_inline_md(t)
    t = _MD_H.sub(lambda m: f'<div class="font-semibold text-zinc-800 dark:text-zinc-200 mt-2">{m.group(2)}</div>', t)
    t = _MD_LI.sub(r'<div class="pl-3 before:content-[\'•\'] before:text-zinc-400 before:mr-1.5">\1</div>', t)
    t = _MD_OLI.sub(r'<div class="pl-3"><span class="font-semibold text-zinc-500 mr-1.5">\1.</span>\2</div>', t)

    for idx, block_html in enumerate(placeholders):
        t = t.replace(f"\x00MD_BLOCK_{idx}\x00", block_html)
    return Markup(t)


templates.env.filters["localtime"] = _to_local
templates.env.filters["duration_vi"] = _format_duration_vi
templates.env.filters["cron_vi"] = _cron_to_vi
templates.env.filters["error_user"] = _error_user
templates.env.filters["error_raw"] = _error_raw
templates.env.filters["tool_label"] = tool_registry.friendly_tool_label
templates.env.filters["output_md"] = _output_md
templates.env.filters["profile_vi"] = _profile_name_vi

router = APIRouter(include_in_schema=False)


# ==================== PWA root Service Worker & Manifest ====================

@router.get("/sw.js")
def root_service_worker():
    return FileResponse(
        path=str(ROOT / "web" / "static" / "sw.js"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@router.get("/manifest.json")
def root_manifest():
    return FileResponse(
        path=str(ROOT / "web" / "static" / "manifest.json"),
        media_type="application/manifest+json",
    )


# ==================== render helper + global ctx ====================

def _nav_counts():
    try:
        from agent import mcp_bridge
        from core import connectors as conn_db
        pending_cnt = len(db.list_pending_approvals(status="pending", limit=99))
        unread_cnt = db.count_unread_notifications()
        all_machines = db.list_machines()
        online_machines_cnt = sum(1 for m in all_machines if mcp_bridge.get_session(m["id"]) is not None)
        return {
            "activities": len(db.list_activities()),
            "profiles": len(db.list_profiles()),
            "connectors": len(conn_db.list_connectors()),
            "machines": len(all_machines),
            "online_machines": online_machines_cnt,
            "pending_approvals": pending_cnt,
            "unread_notifications": unread_cnt,
            "inbox_badge": pending_cnt if pending_cnt > 0 else None,
        }
    except Exception:
        return None


# ---------- LLM health check (cached ~5 minutes OK, 30s error; auto-clears on live LLM success) ----------
from agent.health import (  # noqa: E402
    _STATE as _LLM_HEALTH_CACHE,
    check_llm_health as _check_llm_health,
    snapshot_llm_health as _snapshot_llm_health,
)


def _fmt_compact_tokens(n: int) -> str:
    n = max(0, int(n or 0))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1_000:.1f}K".replace(".0K", "K")
    return str(n)


def _system_status(request: Request | None = None) -> dict:
    try:
        from api.main import START_TIME, app as _fastapi_app
        uptime = _format_uptime(datetime.now(timezone.utc) - START_TIME)
        ver = f"v{_fastapi_app.version}"
    except Exception:
        uptime = "—"
        ver = "v1.0.2"
    try:
        from scheduler.engine import get_vacation_state
        vacation = get_vacation_state()
    except Exception:
        vacation = {"paused": False, "until": None}
    try:
        from core.token_budget import calculate_usage
        b = calculate_usage()
        budget = {
            "enabled": bool(b.get("enabled")),
            "pct": float(b.get("pct") or 0.0),
            "used": int(b.get("used") or 0),
            "limit": int(b.get("limit") or 0),
            "exceeded": bool(b.get("exceeded")),
            "period_label_vi": b.get("period_label_vi") or "hôm nay",
            "short_limit": _fmt_compact_tokens(int(b.get("limit") or 0)),
            "short_label": (
                f"{int(round(float(b.get('pct') or 0)))}% · "
                f"{_fmt_compact_tokens(int(b.get('used') or 0))}/{_fmt_compact_tokens(int(b.get('limit') or 0))}"
                if b.get("enabled")
                else "Chưa đặt"
            ),
        }
    except Exception:
        budget = {"enabled": False, "pct": 0.0, "used": 0, "limit": 0, "exceeded": False, "period_label_vi": "hôm nay", "short_limit": "0", "short_label": "Chưa đặt"}
    public_unprotected = False
    if request is not None:
        try:
            from api.auth import is_public_unprotected_request
            public_unprotected = is_public_unprotected_request(request)
        except Exception:
            public_unprotected = False
    try:
        from core.connectors import fernet_key_source
        fernet_src = fernet_key_source()
    except Exception:
        fernet_src = "keyfile"
    model = (config.llm_model or "").split(":")[-1][:20] or None
    llm_ok = bool((config.llm_api_key or "").strip() or is_local_endpoint(config.llm_api_base))
    return {
        "version": ver,
        "model": model,
        "timezone": config.timezone,
        "timezone_vi": _timezone_vi(config.timezone),
        "uptime": uptime,
        "scheduler_running": is_scheduler_running(),
        "llm_configured": llm_ok,
        "password_enabled": bool((config.app_password or "").strip()),
        "public_unprotected": public_unprotected,
        "fernet_source": fernet_src,
        "failure_alert_channel": config.failure_alert_channel,
        "vacation": vacation,
        "budget": budget,
    }


def _tpl(request: Request, name: str, status_code: int = 200, **ctx):
    ctx.setdefault("nav_counts", _nav_counts())
    ctx.setdefault("status", _system_status(request))
    return templates.TemplateResponse(request=request, name=name, context=ctx, status_code=status_code)


def render_not_found(request: Request):
    """Friendly HTML 404 for browser page requests (API paths keep JSON)."""
    return _tpl(request, "404.html", status_code=404)


def _attach_profile_names(
    activities: list[dict],
    profiles: list[dict],
    all_activities: list[dict] | None = None,
) -> list[dict]:
    pmap = {p["id"]: p["name"] for p in profiles}
    catalog = all_activities if all_activities is not None else activities
    amap = {a["id"]: a["name"] for a in catalog}
    for a in activities:
        a["profile_name"] = pmap.get(a["profile_id"], "?")
        conds = a.get("conditions") if isinstance(a.get("conditions"), dict) else {}
        next_id = conds.get("on_success_activity_id")
        if next_id:
            try:
                nid = int(next_id)
                a["chain_target_id"] = nid
                a["chain_target_name"] = amap.get(nid) or (db.get_activity(nid) or {}).get("name")
            except (TypeError, ValueError):
                a["chain_target_id"] = None
                a["chain_target_name"] = None
        else:
            a["chain_target_id"] = None
            a["chain_target_name"] = None
    return activities


def _attach_activity_counts(profiles: list[dict]) -> list[dict]:
    all_acts = db.list_activities()
    counts: dict[int, int] = {}
    for a in all_acts:
        counts[a["profile_id"]] = counts.get(a["profile_id"], 0) + 1
    for p in profiles:
        p["activity_count"] = counts.get(p["id"], 0)
    return profiles


# ==================== dashboard & schedule helpers ====================

def _parse_hhmm(s) -> float:
    parts = str(s).split(":")
    h = int(parts[0])
    m = int(parts[1]) if len(parts) > 1 else 0
    return h + m / 60


def _compute_window_bands(tw: dict | None, today_isoweekday: int) -> list[dict]:
    """Return 0, 1, or 2 [start, end] hour segments on [0..24] for today's 24h timeline."""
    if not tw:
        return []
    days = tw.get("days") or [1, 2, 3, 4, 5, 6, 7]
    if today_isoweekday not in days:
        return []
    try:
        start = max(0.0, min(24.0, _parse_hhmm(tw.get("start", "00:00"))))
        end = max(0.0, min(24.0, _parse_hhmm(tw.get("end", "23:59"))))
    except Exception:
        return []
    if start <= end:
        return [{"start": start, "end": end}]
    # Overnight window (e.g. 22:00 -> 06:00): split into [0..end] and [start..24]
    bands = []
    if end > 0:
        bands.append({"start": 0.0, "end": end})
    if start < 24:
        bands.append({"start": start, "end": 24.0})
    return bands


def _next_fire_for_activity(activity: dict, profile: dict | None, now: datetime) -> tuple[datetime | None, str]:
    """Compute the next fire datetime (respecting profile enabled & time_window) and human trigger label."""
    if not activity.get("enabled") or activity.get("trigger_type") != "schedule":
        return None, ""
    if profile is not None and not profile.get("enabled"):
        return None, ""

    cfg = activity.get("trigger_config") or {}
    window = profile.get("time_window") if profile else None
    cron = _cron_from_cfg(cfg)

    if cron:
        label = _cron_to_vi(cron)
        try:
            from croniter import croniter
            itr = croniter(cron, now)
            for _ in range(60):
                nxt = itr.get_next(datetime)
                if nxt.tzinfo is None:
                    nxt = nxt.replace(tzinfo=_tz())
                if is_in_window(nxt, window):
                    return nxt, label
        except Exception:
            return None, label
        return None, label

    if cfg.get("type") == "interval":
        label = _interval_to_vi(cfg)
        step = int(cfg.get("seconds") or (cfg.get("minutes") or 0) * 60 or (cfg.get("hours") or 0) * 3600)
        if step > 0:
            candidate = now + timedelta(seconds=step)
            for _ in range(60):
                if is_in_window(candidate, window):
                    return candidate, label
                candidate += timedelta(seconds=step)
        return None, label

    if cfg.get("type") == "date" and cfg.get("run_date"):
        label = _interval_to_vi(cfg)
        try:
            dt = datetime.fromisoformat(str(cfg["run_date"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz())
            if dt >= now and is_in_window(dt, window):
                return dt, label
        except Exception:
            return None, label
        return None, label

    return None, ""


def _build_timeline(activities, profiles, executions_today):
    try:
        from croniter import croniter
    except Exception:
        croniter = None
    pmap = {p["id"]: p for p in profiles}
    now = _now_local()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = midnight + timedelta(days=1)

    execs_by_act: dict[int, list[tuple[float, str]]] = {}
    for e in executions_today:
        try:
            dt = datetime.fromisoformat(str(e["started_at"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            lt = dt.astimezone(_tz())
            kind = "fail" if e.get("status") in ("failed", "timeout") else "ok"
            execs_by_act.setdefault(e["activity_id"], []).append((lt.hour + lt.minute / 60, kind))
        except Exception:
            pass

    rows = []
    for a in activities:
        if not a.get("enabled") or a.get("trigger_type") != "schedule":
            continue
        p = pmap.get(a["profile_id"])
        if p and not p.get("enabled"):
            continue
        cfg = a.get("trigger_config") or {}
        cron = _cron_from_cfg(cfg)
        profile_name = p["name"] if p else "?"
        window = p.get("time_window") if p else None
        bands = _compute_window_bands(window, now.isoweekday())

        meta_sched = _cron_to_vi(cron) if cron else _interval_to_vi(cfg)
        meta = f"{profile_name} · {meta_sched}" if meta_sched else profile_name

        # Actual past runs today from DB
        marks = [{"hour": hr, "kind": kind} for (hr, kind) in execs_by_act.get(a["id"], [])]

        # Upcoming scheduled ticks from `now` until midnight
        if cron and croniter:
            try:
                itr = croniter(cron, now)
                for _ in range(96):
                    nxt = itr.get_next(datetime)
                    if nxt >= tomorrow:
                        break
                    if is_in_window(nxt, window):
                        marks.append({"hour": nxt.hour + nxt.minute / 60, "kind": "next"})
            except Exception:
                pass
        elif cfg.get("type") == "interval":
            step = int(cfg.get("seconds") or (cfg.get("minutes") or 0) * 60 or (cfg.get("hours") or 0) * 3600)
            if step >= 300:
                t = now + timedelta(seconds=step)
                while t < tomorrow and len(marks) < 60:
                    if is_in_window(t, window):
                        marks.append({"hour": t.hour + t.minute / 60, "kind": "next"})
                    t += timedelta(seconds=step)
        elif cfg.get("type") == "date" and cfg.get("run_date"):
            try:
                dt = datetime.fromisoformat(str(cfg["run_date"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_tz())
                if now <= dt < tomorrow and is_in_window(dt, window):
                    marks.append({"hour": dt.hour + dt.minute / 60, "kind": "next"})
            except Exception:
                pass

        rows.append({"id": a["id"], "name": a["name"], "meta": meta, "bands": bands, "marks": marks})
        if len(rows) >= 6:
            break
    return rows


def _build_queue(activities, profiles, limit=4):
    pmap = {p["id"]: p for p in profiles}
    now = _now_local()
    horizon = now + timedelta(hours=48)
    upcoming = []
    for a in activities:
        p = pmap.get(a["profile_id"])
        nxt, label = _next_fire_for_activity(a, p, now)
        if nxt and nxt <= horizon:
            upcoming.append((nxt, {
                "id": a["id"],
                "name": a["name"],
                "profile": p["name"] if p else "?",
                "trigger": label or "theo lịch",
                "at": nxt,
            }))
    upcoming.sort(key=lambda x: x[0])
    out = []
    for dt, item in upcoming[:limit]:
        delta = dt - now
        mins = max(0, int(delta.total_seconds() // 60))
        if mins < 1:
            eta = "ngay bây giờ"
        elif mins < 60:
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


def _enrich_activity_cards(activities: list[dict], profiles: list[dict], all_activities: list[dict] | None = None) -> list[dict]:
    """Attach profile name, profile_enabled state, chain target, last execution summary, and next run time."""
    _attach_profile_names(activities, profiles, all_activities=all_activities)
    pmap = {p["id"]: p for p in profiles}
    latest_map = db.get_latest_executions_by_activity()
    now = _now_local()
    for a in activities:
        parent_p = pmap.get(a["profile_id"])
        a["profile_enabled"] = bool(parent_p.get("enabled", True)) if parent_p is not None else True
        conds = a.get("conditions") if isinstance(a.get("conditions"), dict) else {}
        a["require_approval"] = bool(conds.get("require_approval"))
        last_ex = latest_map.get(a["id"])
        if last_ex:
            a["last_status"] = last_ex.get("status")
            a["last_at"] = _to_local(last_ex.get("started_at"), "%H:%M · %d/%m")
        else:
            a["last_status"] = None
            a["last_at"] = None
        nxt_dt, _ = _next_fire_for_activity(a, parent_p, now)
        a["next_run_short"] = nxt_dt.strftime("%H:%M · %d/%m") if nxt_dt else None
    return activities


# ==================== Pages ====================

@router.get("/", response_class=HTMLResponse)
def page_dashboard(request: Request):
    from core import connectors as conn_db
    now = _now_local()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    utc_cutoff = midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    utc_prev = (midnight - timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    profiles = db.list_profiles()
    activities = db.list_activities()
    all_execs = db.list_executions(limit=500)

    today = [e for e in all_execs if e["started_at"] >= utc_cutoff]
    prev_day = [e for e in all_execs if utc_prev <= e["started_at"] < utc_cutoff]

    runs_today = len(today)
    ok_today = sum(1 for e in today if e.get("status") == "success")
    fail_today = sum(1 for e in today if e.get("status") in ("failed", "timeout"))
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
    recent = all_execs[:8]
    actions_by_exec = db.list_actions_for_executions([e["id"] for e in recent])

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
        tool_names = list(dict.fromkeys(a["tool_name"] for a in actions_by_exec.get(e["id"], [])))
        tool_labels = [tool_registry.friendly_tool_label(n) for n in tool_names[:3]]
        tools_str = ", ".join(tool_names[:3]) + ("…" if len(tool_names) > 3 else "")
        tools_friendly = ", ".join(tool_labels) + ("…" if len(tool_names) > 3 else "")
        recent_runs.append({
            "id": e["id"],
            "activity_id": e["activity_id"],
            "name": amap.get(e["activity_id"], f"Activity #{e['activity_id']}"),
            "profile": pmap_name.get(activity_profile.get(e["activity_id"]), "?"),
            "at": _to_local(e["started_at"], "%H:%M:%S"),
            "tools": tools_str or "—",
            "tools_friendly": tools_friendly or "—",
            "dur": _format_duration_vi(dur) if dur is not None else "—",
            "tok": f"{e.get('tokens_used') or 0:,}".replace(",", " "),
            "status": e.get("status"),
        })

    # Latest readable AI outputs for the Assistant Feed on Dashboard
    latest_results = []
    for e in all_execs:
        if e.get("status") == "success" and e.get("output"):
            out_txt = e["output"] if isinstance(e["output"], str) else str(e["output"])
            if out_txt.strip():
                latest_results.append({
                    "execution_id": e["id"],
                    "activity_id": e["activity_id"],
                    "name": amap.get(e["activity_id"], f"Công việc #{e['activity_id']}"),
                    "at": _to_local(e["started_at"], "%H:%M · %d/%m"),
                    "output": out_txt.strip(),
                })
                if len(latest_results) >= 3:
                    break

    pending_approvals = db.list_pending_approvals(status="pending", limit=5)

    error_items = []
    seen = set()
    for e in today:
        if e.get("status") in ("failed", "timeout") and e["activity_id"] not in seen:
            seen.add(e["activity_id"])
            friendly_err = _error_user(e.get("error")).strip().split("\n")[0][:160]
            error_items.append({
                "activity_id": e["activity_id"],
                "execution_id": e["id"],
                "name": amap.get(e["activity_id"], f"Activity #{e['activity_id']}"),
                "at": _to_local(e["started_at"], "%H:%M"),
                "error": friendly_err or "Không có chi tiết lỗi",
            })
            if len(error_items) >= 3:
                break

    timeline_rows = _build_timeline(activities, profiles, today)
    queue = _build_queue(activities, profiles)
    next_minute_label = None
    if queue:
        try:
            mins = max(0, int((queue[0].get("at") - now).total_seconds() // 60))
            next_minute_label = "ít hơn 1 phút" if mins == 0 else f"{mins} phút"
        except Exception:
            next_minute_label = queue[0].get("eta")

    runs_delta = runs_today - len(prev_day)
    sys_status = _system_status(request)
    has_conn = len(conn_db.list_connectors()) > 0
    onboarding = {
        "has_llm": sys_status["llm_configured"],
        "has_activity": len(activities) > 0,
        "has_connector_or_run": has_conn or len(all_execs) > 0,
    }
    onboarding["all_done"] = onboarding["has_llm"] and onboarding["has_activity"] and onboarding["has_connector_or_run"]
    manual_only_count = sum(1 for a in activities if a.get("trigger_type") != "schedule")

    chain_choices = [{"id": item["id"], "name": item["name"]} for item in activities]
    return _tpl(request, "dashboard.html",
        status=sys_status,
        onboarding=onboarding,
        total_activities=len(activities),
        manual_only_count=manual_only_count,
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
        latest_results=latest_results,
        pending_approvals=pending_approvals,
        next_minute_label=next_minute_label,
        profiles=profiles,
        chain_choices=chain_choices,
    )


@router.get("/inbox", response_class=HTMLResponse)
def page_inbox(request: Request):
    from tools import file_ops
    activities = db.list_activities()
    amap = {a["id"]: a["name"] for a in activities}

    approvals = db.list_pending_approvals(status="pending", limit=50)
    for ap in approvals:
        args = ap.get("arguments") if isinstance(ap.get("arguments"), dict) else {}
        tname = ap.get("tool_name") or ""
        editable = ""
        if tname in ("telegram_send_message", "slack_send", "notion_append_text"):
            editable = str(args.get("text") or "")
        elif tname == "discord_send":
            editable = str(args.get("content") or "")
        elif tname in ("smtp_send_mail", "notion_create_page", "github_create_issue"):
            editable = str(args.get("body") or "")
        elif tname in ("write_file", "local_write_file"):
            editable = str(args.get("content") or "")
        ap["editable_text"] = editable

    execs = db.list_executions(limit=80, status="success")
    actions_by_exec = db.list_actions_for_executions([e["id"] for e in execs])
    results = []
    for e in execs:
        if not e.get("output"):
            continue
        out_txt = e["output"] if isinstance(e["output"], str) else str(e["output"])
        if not out_txt.strip():
            continue
        tool_names = list(dict.fromkeys(act["tool_name"] for act in actions_by_exec.get(e["id"], [])))
        tool_labels = [tool_registry.friendly_tool_label(n) for n in tool_names[:3]]
        results.append({
            "execution_id": e["id"],
            "activity_id": e["activity_id"],
            "activity_name": amap.get(e["activity_id"], f"Công việc #{e['activity_id']}"),
            "started_at": e["started_at"],
            "output_text": out_txt.strip(),
            "tools_friendly": ", ".join(tool_labels) if tool_labels else "—",
        })
        if len(results) >= 35:
            break

    files = file_ops.list_storage_files(limit=200)
    return _tpl(request, "inbox.html",
        approvals=approvals,
        results=results,
        files=files,
    )


@router.get("/profiles", response_class=HTMLResponse)
def page_profiles(request: Request):
    profiles = _attach_activity_counts(db.list_profiles())
    return _tpl(request, "profiles.html", profiles=profiles)


def _ensure_default_profile() -> list[dict]:
    """Return current profiles; if none exist, auto-create 'Mặc định' (24/7) so
    the activity form never shows an empty profile dropdown."""
    profiles = db.list_profiles()
    if profiles:
        return profiles
    db.create_profile(
        name="Mặc định",
        description="Nhóm công việc tự động 24/7",
        time_window=None,
        enabled=True,
    )
    notify_scheduler_reload()
    return db.list_profiles()


@router.get("/activities", response_class=HTMLResponse)
def page_activities(request: Request, profile: int | None = None):
    profiles = _ensure_default_profile()
    all_acts = db.list_activities()
    activities = db.list_activities(profile_id=profile) if profile is not None else list(all_acts)
    _enrich_activity_cards(activities, profiles, all_activities=all_acts)
    chain_choices = [{"id": item["id"], "name": item["name"]} for item in all_acts]
    return _tpl(request, "activities.html",
        profiles=profiles,
        activities=activities,
        current_profile=profile,
        chain_choices=chain_choices,
    )


@router.get("/activities/{activity_id}", response_class=HTMLResponse)
def page_activity_detail(request: Request, activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404)
    profiles = db.list_profiles()
    all_acts = db.list_activities()
    _enrich_activity_cards([a], profiles, all_activities=all_acts)
    pmap = {p["id"]: p for p in profiles}
    parent_profile = pmap.get(a["profile_id"])

    cron = _cron_from_cfg(a.get("trigger_config"))
    schedule_vi = _cron_to_vi(cron) if cron else _interval_to_vi(a.get("trigger_config") or {}) or None

    executions = db.list_executions(activity_id=activity_id, limit=20)
    actions_by_exec = db.list_actions_for_executions([e["id"] for e in executions])

    ok = sum(1 for e in executions if e.get("status") == "success")
    fail = sum(1 for e in executions if e.get("status") in ("failed", "timeout"))
    running = sum(1 for e in executions if e.get("status") == "running")
    total = len(executions)
    finished = total - running
    success_pct = f"{(ok/finished*100):.1f}".replace(".", ",") if finished else "—"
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

    nxt_dt, _ = _next_fire_for_activity(a, parent_profile, _now_local())
    next_run = nxt_dt.strftime("%H:%M · %d/%m") if nxt_dt else None

    for e in executions:
        acts = actions_by_exec.get(e["id"], [])
        e["actions"] = acts
        tool_names = list(dict.fromkeys(act["tool_name"] for act in acts))
        tool_labels = [tool_registry.friendly_tool_label(n) for n in tool_names[:3]]
        e["tools_str"] = (", ".join(tool_names[:3]) + ("…" if len(tool_names) > 3 else "")) if tool_names else "—"
        e["tools_friendly"] = (", ".join(tool_labels) + ("…" if len(tool_names) > 3 else "")) if tool_labels else "—"

    stats = {
        "total": total, "ok": ok, "fail": fail, "running": running,
        "success_pct": success_pct,
        "tokens_total": f"{tokens_total:,}".replace(",", " "),
        "avg_dur": _format_duration_vi(avg_dur) if avg_dur else "—",
    }

    memory = db.get_activity_memory(activity_id)
    chain_choices = [{"id": item["id"], "name": item["name"]} for item in all_acts]
    return _tpl(request, "activity_detail.html",
        activity=a,
        profiles=profiles,
        chain_choices=chain_choices,
        cron=cron, schedule_vi=schedule_vi,
        executions=executions,
        stats=stats,
        next_run=next_run,
        memory=memory,
    )


@router.get("/activities/{activity_id}/live", response_class=HTMLResponse)
def htmx_activity_live(request: Request, activity_id: int):
    """Partial: stats + 20 lần chạy gần nhất.
    Để trang chi tiết tự cập nhật qua HTMX polling mà không reload cả trang."""
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404)
    executions = db.list_executions(activity_id=activity_id, limit=20)
    actions_by_exec = db.list_actions_for_executions([e["id"] for e in executions])

    ok = sum(1 for e in executions if e.get("status") == "success")
    fail = sum(1 for e in executions if e.get("status") in ("failed", "timeout"))
    running = sum(1 for e in executions if e.get("status") == "running")
    total = len(executions)
    finished = total - running
    success_pct = f"{(ok/finished*100):.1f}".replace(".", ",") if finished else "—"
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

    profiles = db.list_profiles()
    pmap = {p["id"]: p for p in profiles}
    nxt_dt, _ = _next_fire_for_activity(a, pmap.get(a["profile_id"]), _now_local())
    next_run = nxt_dt.strftime("%H:%M · %d/%m") if nxt_dt else None

    for e in executions:
        acts = actions_by_exec.get(e["id"], [])
        e["actions"] = acts
        tool_names = list(dict.fromkeys(act["tool_name"] for act in acts))
        tool_labels = [tool_registry.friendly_tool_label(n) for n in tool_names[:3]]
        e["tools_str"] = (", ".join(tool_names[:3]) + ("…" if len(tool_names) > 3 else "")) if tool_names else "—"
        e["tools_friendly"] = (", ".join(tool_labels) + ("…" if len(tool_names) > 3 else "")) if tool_labels else "—"

    stats = {
        "total": total, "ok": ok, "fail": fail, "running": running,
        "success_pct": success_pct,
        "tokens_total": f"{tokens_total:,}".replace(",", " "),
        "avg_dur": _format_duration_vi(avg_dur) if avg_dur else "—",
    }
    return _tpl(request, "partials/activity_live.html",
        activity=a, executions=executions, stats=stats, next_run=next_run)


@router.get("/executions", response_class=HTMLResponse)
def page_executions(request: Request, activity: int | None = None, status: str | None = None):
    activities = db.list_activities()
    amap = {a["id"]: a["name"] for a in activities}
    eff_status = status if status in ("success", "error", "running") else None
    executions = db.list_executions(activity_id=activity, limit=100, status=eff_status)
    actions_by_exec = db.list_actions_for_executions([e["id"] for e in executions])
    for e in executions:
        e["activity_name"] = amap.get(e["activity_id"])
        e["actions"] = actions_by_exec.get(e["id"], [])
    return _tpl(
        request,
        "executions.html",
        executions=executions,
        activities=activities,
        current_activity=activity,
        current_status=eff_status or "all",
    )


# ==================== HTMX partials ====================

@router.post("/profiles/{profile_id}/toggle", response_class=HTMLResponse)
def htmx_toggle_profile(request: Request, profile_id: int):
    p = db.get_profile(profile_id)
    if not p:
        raise HTTPException(404)
    db.update_profile(profile_id, enabled=not p["enabled"])
    notify_scheduler_reload()
    p = db.get_profile(profile_id)
    p["activity_count"] = len(db.list_activities(profile_id=profile_id))
    return _tpl(request, "partials/profile_card.html", profile=p)


@router.delete("/profiles/{profile_id}", response_class=HTMLResponse)
def htmx_delete_profile(profile_id: int):
    db.delete_profile(profile_id)
    notify_scheduler_reload()
    return HTMLResponse("")


@router.post("/activities/{activity_id}/toggle", response_class=HTMLResponse)
def htmx_toggle_activity(request: Request, activity_id: int):
    a = db.get_activity(activity_id)
    if not a:
        raise HTTPException(404)
    db.update_activity(activity_id, enabled=not a["enabled"])
    notify_scheduler_reload()
    a = db.get_activity(activity_id)
    _enrich_activity_cards([a], db.list_profiles(), all_activities=db.list_activities())
    return _tpl(request, "partials/activity_card.html", activity=a)


@router.delete("/activities/{activity_id}", response_class=HTMLResponse)
def htmx_delete_activity(activity_id: int):
    db.delete_activity(activity_id)
    notify_scheduler_reload()
    return HTMLResponse("")


@router.post("/activities/{activity_id}/run")
async def htmx_run_activity(activity_id: int):
    from fastapi.responses import JSONResponse
    if not db.get_activity(activity_id):
        raise HTTPException(404, "Không tìm thấy công việc.")
    tool_registry.load_builtin_tools()
    res = await run_activity(activity_id, force=True)
    if isinstance(res, dict) and res.get("status") == "blocked":
        return JSONResponse(status_code=429, content=res)
    return res


# ==================== Setup wizard ====================

@router.get("/setup", response_class=HTMLResponse)
def page_setup(request: Request):
    overrides = db.get_settings()
    current = {
        "LLM_PROVIDER":          overrides.get("LLM_PROVIDER",          config.llm_provider),
        "LLM_API_BASE":          overrides.get("LLM_API_BASE",          config.llm_api_base),
        "LLM_API_KEY":           overrides.get("LLM_API_KEY",           config.llm_api_key),
        "LLM_MODEL":             overrides.get("LLM_MODEL",             config.llm_model),
        "LLM_MAX_TOKENS":        overrides.get("LLM_MAX_TOKENS",        str(config.llm_max_tokens)),
        "LLM_TEMPERATURE":       overrides.get("LLM_TEMPERATURE",       str(config.llm_temperature)),
        "TIMEZONE":              overrides.get("TIMEZONE",              config.timezone),
        "FAILURE_ALERT_CHANNEL": overrides.get("FAILURE_ALERT_CHANNEL", config.failure_alert_channel),
        "FAILURE_ALERT_TO":      overrides.get("FAILURE_ALERT_TO",      config.failure_alert_to),
    }
    key = current.pop("LLM_API_KEY", "") or ""
    current["LLM_API_KEY_MASKED"] = ("•" * max(0, len(key) - 4) + key[-4:]) if key else ""
    current["HAS_APP_PASSWORD"] = bool((config.app_password or "").strip())

    # Token budget snapshot for pre-filling the Setup form (and showing usage).
    from core.token_budget import get_config as _get_budget_cfg, calculate_usage as _calc_usage
    budget_cfg = _get_budget_cfg()
    current["TOKEN_BUDGET_LIMIT"] = str(budget_cfg["limit"])
    current["TOKEN_BUDGET_PERIOD"] = budget_cfg["period"]
    current["TOKEN_BUDGET_ACTION"] = budget_cfg["action"]
    budget_usage = _calc_usage(budget_cfg)
    return _tpl(request, "setup.html", cfg=current, budget=budget_usage)


# ==================== Template gallery ====================

@router.get("/templates", response_class=HTMLResponse)
def page_templates(request: Request):
    from core import connectors as conn_db
    from core.activity_templates import TEMPLATES
    profiles = db.list_profiles()
    connected_types = {c["type"] for c in conn_db.list_connectors() if c.get("enabled")}
    return _tpl(
        request,
        "templates.html",
        items=TEMPLATES,
        profiles=profiles,
        connected_types=connected_types,
    )


# ==================== Connectors ====================

@router.get("/connectors", response_class=HTMLResponse)
def page_connectors(request: Request):
    from agent import telegram_bot
    from tools.connectors.base import all_types
    from core import connectors as conn_db
    return _tpl(request, "connectors.html",
        connectors=conn_db.list_connectors(),
        telegram_two_way=telegram_bot.is_two_way_enabled(),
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
    from api.auth import is_https_request
    from api.mcp import _safe_public_http_base, available_native_installers, format_pair_code_display

    now_utc = datetime.now(timezone.utc)
    machines = []
    for m in db.list_machines():
        raw_code = m.get("pair_code")
        expired = False
        if raw_code and m.get("pair_expires_at"):
            try:
                exp_dt = datetime.fromisoformat(str(m["pair_expires_at"]).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                expired = now_utc > exp_dt
            except ValueError:
                expired = False
        try:
            q_cnt = db.count_queued_machine_tasks(m["id"])
        except Exception:
            q_cnt = 0
        machines.append({
            **m,
            "online": mcp_bridge.get_session(m["id"]) is not None,
            "pair_code_display": format_pair_code_display(raw_code) if raw_code else "",
            "pair_expired": expired,
            "queued_count": q_cnt,
            "last_seen_local": _to_local(m.get("last_seen_at")) if m.get("last_seen_at") else "",
        })
    ws_host = (
        (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
        or request.url.netloc
    )
    ws_scheme = "wss" if is_https_request(request) else "ws"
    ws_base = f"{ws_scheme}://{ws_host}"
    http_base = _safe_public_http_base(request)
    low_host = (ws_host or "").lower()
    is_ngrok_free = (".ngrok-free." in low_host) or low_host.endswith(".ngrok.io")
    return _tpl(
        request,
        "machines.html",
        machines=machines,
        ws_base=ws_base,
        http_base=http_base,
        native_installers=available_native_installers(),
        is_ngrok_free=is_ngrok_free,
    )


# ==================== Conversational Assistant (/chat) ====================

@router.get("/chat", response_class=HTMLResponse)
def page_chat(request: Request, thread: int | None = None):
    from agent import mcp_bridge
    from agent.assistant import enrich_chat_message_approvals

    raw_threads = db.list_chat_threads(limit=30)
    threads = [
        {
            **t,
            "updated_local": _to_local(t.get("updated_at"), "%H:%M · %d/%m") if t.get("updated_at") else "",
        }
        for t in raw_threads
    ]
    valid_ids = {t["id"] for t in threads}
    active_tid = int(thread) if (thread and int(thread) in valid_ids) else (threads[0]["id"] if threads else 1)

    rows = db.list_chat_messages(limit=60, thread_id=active_tid)
    messages = []
    for r in rows:
        enriched = enrich_chat_message_approvals(r)
        messages.append({
            **enriched,
            "content_html": str(_output_md(r.get("content") or "")) if r.get("role") == "assistant" else "",
            "created_local": _to_local(r.get("created_at"), "%H:%M") if r.get("created_at") else "",
        })
    online_machines = [
        {"id": m["id"], "name": m["name"], "platform": m.get("platform") or ""}
        for m in db.list_machines()
        if mcp_bridge.get_session(m["id"]) is not None
    ]
    mem = db.get_assistant_memory() or {"content": "", "updated_at": None}
    return _tpl(
        request,
        "chat.html",
        initial_messages=messages,
        threads=threads,
        active_thread_id=active_tid,
        app_timezone=config.timezone,
        online_machines=online_machines,
        assistant_memory=mem.get("content") or "",
    )


