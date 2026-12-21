"""Zero-config everyday tools for non-technical users (stdlib HTML parser + free public APIs).

- `web_read_page`    : Read clean article/page text from any URL without needing RSS.
- `web_search`       : Search the web via DuckDuckGo HTML without an API key.
- `weather_forecast` : Friendly Vietnamese weather & rain forecast (Open-Meteo, zero API key).
"""
from __future__ import annotations

import html as html_lib
from html.parser import HTMLParser
import os
import re
import time
import unicodedata
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from agent.tools import tool
from tools.http_tools import _check_url

_MAX_HTML_BYTES = 256 * 1024
_UA = "Mozilla/5.0 (compatible; TempoAgent/0.8; +https://github.com/Osiurs/tempo-agent)"

# Bounded in-memory URL cache (10 min TTL) & gentle same-host cooldown (S4)
_PAGE_CACHE_TTL = 600.0
_PAGE_CACHE_MAX = 64
_HOST_MIN_INTERVAL = 10.0
_HOST_TRACK_MAX = 128
_PAGE_CACHE: dict[tuple[str, int], tuple[float, dict]] = {}
_HOST_LAST_FETCH: dict[str, float] = {}


def clear_everyday_caches() -> None:
    """Reset in-memory page cache and host rate-limit trackers (used in tests)."""
    _PAGE_CACHE.clear()
    _HOST_LAST_FETCH.clear()


class _ReadableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-readable-text extractor."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe", "nav", "footer", "form", "template"}
    _BLOCK_TAGS = {"p", "div", "article", "section", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.meta_desc: str = ""
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        elif t == "meta":
            ad = {(k or "").lower(): (v or "") for k, v in attrs}
            name = ad.get("name", "").lower() or ad.get("property", "").lower()
            if name in ("description", "og:description") and not self.meta_desc:
                self.meta_desc = ad.get("content", "").strip()
        elif t in self._BLOCK_TAGS and self._skip_depth == 0:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in self._BLOCK_TAGS and self._skip_depth == 0:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            cleaned = re.sub(r"[ \t\r]+", " ", data)
            if cleaned.strip():
                self.text_parts.append(cleaned)


def extract_readable_text(raw_html: str, max_chars: int = 8000) -> dict:
    parser = _ReadableHTMLParser()
    try:
        parser.feed(raw_html or "")
        parser.close()
    except Exception:
        pass
    title = re.sub(r"\s+", " ", "".join(parser.title_parts)).strip()
    raw_text = "".join(parser.text_parts)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines()]
    lines = [ln for ln in lines if ln]
    body = "\n".join(lines)
    truncated = len(body) > max_chars
    return {
        "title": title[:300],
        "description": parser.meta_desc[:400],
        "content": body[:max_chars],
        "truncated": truncated,
    }


@tool(
    name="web_read_page",
    description=(
        "Đọc nội dung văn bản sạch (tiêu đề, mô tả, nội dung chính) của một trang web hoặc bài báo "
        "từ đường link URL mà không cần RSS. Tự động lưu đệm 10 phút theo URL để tránh gọi quá dày."
    ),
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Địa chỉ trang web bắt đầu bằng http:// hoặc https://"},
            "max_chars": {"type": "integer", "default": 8000, "description": "Số ký tự tối đa lấy về"},
        },
        "required": ["url"],
    },
)
async def web_read_page(url: str, max_chars: int = 8000) -> dict:
    err = _check_url(url)
    if err:
        return {"ok": False, "error": err}
    clean_url = url.strip()
    limit = max(500, min(int(max_chars or 8000), 20000))
    now = time.monotonic()

    # 1. Return cached copy if fresh (protects target sites & speeds up frequent schedules)
    cache_key = (clean_url, limit)
    cached = _PAGE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _PAGE_CACHE_TTL:
        return {**cached[1], "cached": True}

    # 2. Gentle same-host rate-limit so misconfigured schedules don't hammer one domain
    host = (urlparse(clean_url).hostname or "").lower()
    if host:
        last_ts = _HOST_LAST_FETCH.get(host)
        if last_ts is not None and (now - last_ts) < _HOST_MIN_INTERVAL:
            wait_s = int(_HOST_MIN_INTERVAL - (now - last_ts)) + 1
            return {
                "ok": False,
                "rate_limited": True,
                "error": f"Trang '{host}' vừa được đọc gần đây — vui lòng đợi khoảng {wait_s} giây để tránh bị trang web chặn.",
            }
        if len(_HOST_LAST_FETCH) >= _HOST_TRACK_MAX:
            _HOST_LAST_FETCH.pop(next(iter(_HOST_LAST_FETCH)), None)
        _HOST_LAST_FETCH[host] = now

    try:
        from tools.net_guard import MAX_REDIRECTS, REDIRECT_STATUSES, resolve_redirect_url
        current_url = clean_url
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False, headers={"User-Agent": _UA}) as client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url) as r:
                    loc = r.headers.get("location") if hasattr(r, "headers") else None
                    if r.status_code in REDIRECT_STATUSES and loc:
                        nxt, rerr = resolve_redirect_url(current_url, loc)
                        if rerr or not nxt:
                            return {"ok": False, "error": rerr or "Chuyển hướng bị chặn."}
                        current_url = nxt
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in r.aiter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= _MAX_HTML_BYTES:
                            break
                    raw = b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
                    if not r.is_success:
                        return {"ok": False, "status": r.status_code, "error": f"Trang web trả về mã lỗi {r.status_code}."}
                    extracted = extract_readable_text(raw, max_chars=limit)
                    res = {"ok": True, "url": str(r.url), "cached": False, **extracted}
                    if len(_PAGE_CACHE) >= _PAGE_CACHE_MAX:
                        expired = [k for k, (ts, _) in _PAGE_CACHE.items() if (now - ts) >= _PAGE_CACHE_TTL]
                        for k in expired:
                            _PAGE_CACHE.pop(k, None)
                        while len(_PAGE_CACHE) >= _PAGE_CACHE_MAX:
                            _PAGE_CACHE.pop(next(iter(_PAGE_CACHE)), None)
                    _PAGE_CACHE[cache_key] = (now, res)
                    return res
            return {"ok": False, "error": "Trang web chuyển hướng quá nhiều lần (tối đa 5 bước)."}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Không đọc được trang web: {exc}"}


def _unwrap_ddg_url(href: str) -> str:
    href = html_lib.unescape((href or "").strip())
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    qs = parse_qs(parsed.query)
    if "uddg" in qs and qs["uddg"]:
        return unquote(qs["uddg"][0])
    return href


def _parse_ddg_html(raw_html: str, limit: int = 5) -> list[dict]:
    results: list[dict] = []
    # Match result links and snippets from DuckDuckGo lite/html markup
    blocks = re.split(r'class="[^"]*result__body[^"]*"', raw_html or "")
    for blk in blocks[1:]:
        a_m = re.search(r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>', blk)
        if not a_m:
            continue
        url = _unwrap_ddg_url(a_m.group(1))
        title = re.sub(r"<[^>]+>", "", a_m.group(2))
        title = re.sub(r"\s+", " ", html_lib.unescape(title)).strip()
        snip_m = re.search(r'class="[^"]*result__snippet[^"]*"[^>]*>([\s\S]*?)</(?:a|div|span)>', blk)
        snippet = ""
        if snip_m:
            snippet = re.sub(r"<[^>]+>", "", snip_m.group(1))
            snippet = re.sub(r"\s+", " ", html_lib.unescape(snippet)).strip()
        if title and url.startswith(("http://", "https://")):
            results.append({"title": title, "url": url, "snippet": snippet[:300]})
            if len(results) >= limit:
                break
    return results


def _get_brave_search_key() -> str:
    key = (os.getenv("BRAVE_SEARCH_API_KEY") or "").strip()
    if key:
        return key
    try:
        from core import db
        return (db.get_setting("BRAVE_SEARCH_API_KEY") or "").strip()
    except Exception:
        return ""


@tool(
    name="web_search",
    description=(
        "Tìm kiếm thông tin, tin tức trên Internet theo từ khoá (best-effort miễn phí không cần API Key; "
        "tự động ưu tiên Brave Search API nếu đã cấu hình BRAVE_SEARCH_API_KEY để ổn định hơn). "
        "Trả về danh sách tiêu đề, link và tóm tắt."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Từ khoá tìm kiếm (VD: 'giá vàng SJC hôm nay', 'tin tức AI mới nhất')"},
            "limit": {"type": "integer", "default": 5, "description": "Số kết quả tối đa (1–10)"},
        },
        "required": ["query"],
    },
)
async def web_search(query: str, limit: int = 5) -> dict:
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Vui lòng nhập từ khoá tìm kiếm."}
    lim = max(1, min(int(limit or 5), 10))

    # Optional Tier-1: Official Brave Search API (2,000 free queries/month, zero captcha risk)
    brave_key = _get_brave_search_key()
    if brave_key:
        try:
            async with httpx.AsyncClient(timeout=12.0, headers={"User-Agent": _UA}) as client:
                br = await client.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    params={"q": q, "count": lim, "search_lang": "vi"},
                    headers={"Accept": "application/json", "X-Subscription-Token": brave_key},
                )
            if br.status_code == 200:
                web_items = ((br.json() or {}).get("web") or {}).get("results") or []
                items = [
                    {
                        "title": str(it.get("title") or "").strip(),
                        "url": str(it.get("url") or "").strip(),
                        "snippet": str(it.get("description") or "").strip()[:300],
                    }
                    for it in web_items[:lim]
                    if it.get("title") and it.get("url")
                ]
                return {"ok": True, "source": "brave", "query": q, "count": len(items), "results": items}
        except Exception:
            pass  # Fall through gracefully to free DuckDuckGo HTML

    # Tier-2: Zero-key best-effort DuckDuckGo HTML search
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            r = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": q, "kl": "vn-vi"},
            )
        if r.status_code not in (200, 202):
            return {"ok": False, "status": r.status_code, "error": f"Công cụ tìm kiếm tạm bận (HTTP {r.status_code})."}
        items = _parse_ddg_html(r.text, limit=lim)
        return {"ok": True, "source": "duckduckgo", "query": q, "count": len(items), "results": items}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Không tìm kiếm được: {exc}"}


# ---- Vietnamese Weather Forecast (Open-Meteo, zero API key) ----

_VN_CITIES: dict[str, tuple[str, float, float]] = {
    "ha noi": ("Hà Nội", 21.0285, 105.8542),
    "hanoi": ("Hà Nội", 21.0285, 105.8542),
    "ho chi minh": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "tp hcm": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "tphcm": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "hcm": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "sai gon": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "saigon": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "da nang": ("Đà Nẵng", 16.0544, 108.2022),
    "danang": ("Đà Nẵng", 16.0544, 108.2022),
    "hai phong": ("Hải Phòng", 20.8449, 106.6881),
    "can tho": ("Cần Thơ", 10.0452, 105.7469),
    "hue": ("Huế", 16.4637, 107.5909),
    "nha trang": ("Nha Trang", 12.2388, 109.1967),
    "da lat": ("Đà Lạt", 11.9404, 108.4583),
    "vung tau": ("Vũng Tàu", 10.3460, 107.0843),
    "bien hoa": ("Biên Hoà", 10.9574, 106.8426),
    "quy nhon": ("Quy Nhơn", 13.7830, 109.2197),
    "buon ma thuot": ("Buôn Ma Thuột", 12.6667, 108.0500),
    "vinh": ("Vinh", 18.6796, 105.6813),
    "ha long": ("Hạ Long", 20.9599, 107.0425),
    "thanh hoa": ("Thanh Hoá", 19.8067, 105.7852),
    "nam dinh": ("Nam Định", 20.4388, 106.1621),
    "thai nguyen": ("Thái Nguyên", 21.5942, 105.8482),
    "phan thiet": ("Phan Thiết", 10.9289, 108.1021),
    "phu quoc": ("Phú Quốc", 10.2270, 103.9632),
    "sa pa": ("Sa Pa", 22.3364, 103.8438),
    "sapa": ("Sa Pa", 22.3364, 103.8438),
}

_WMO_VI: dict[int, str] = {
    0: "Trời quang đãng, nắng đẹp",
    1: "Trời hầu như quang mây",
    2: "Có mây rải rác",
    3: "Trời nhiều mây, âm u",
    45: "Có sương mù",
    48: "Sương mù dày",
    51: "Mưa phùn nhẹ",
    53: "Mưa phùn vừa",
    55: "Mưa phùn dày",
    61: "Mưa nhỏ — nên mang ô/áo mưa",
    63: "Mưa vừa — nhớ mang áo mưa",
    65: "Mưa to — hạn chế ra ngoài nếu không gấp",
    71: "Tuyết rơi nhẹ",
    80: "Mưa rào rải rác — nên đem áo mưa",
    81: "Mưa rào vừa",
    82: "Mưa rào lớn",
    95: "Có dông — cẩn thận khi di chuyển",
    96: "Dông kèm mưa đá nhỏ",
    99: "Dông bão mạnh",
}


def _strip_vi(s: str) -> str:
    norm = unicodedata.normalize("NFD", (s or "").lower())
    out = "".join(c for c in norm if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9 ]+", " ", out.replace("đ", "d")).strip()


@tool(
    name="weather_forecast",
    description=(
        "Xem thời tiết hiện tại và dự báo trong ngày (nhiệt độ, độ ẩm, khả năng mưa, lời khuyên mang áo mưa) "
        "cho bất kỳ tỉnh/thành phố nào bằng tiếng Việt (không cần API Key)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "location": {
                "type": "string",
                "description": "Tên thành phố (VD: 'Hà Nội', 'TP.HCM', 'Đà Nẵng', 'Đà Lạt', 'Tokyo'...)",
                "default": "Hà Nội",
            },
        },
    },
)
async def weather_forecast(location: str = "Hà Nội") -> dict:
    raw_loc = (location or "Hà Nội").strip()
    key = re.sub(r"\s+", " ", _strip_vi(raw_loc))
    resolved_name = raw_loc
    lat: float | None = None
    lon: float | None = None

    if key in _VN_CITIES:
        resolved_name, lat, lon = _VN_CITIES[key]
    else:
        for city_key, (cname, clat, clon) in _VN_CITIES.items():
            if city_key in key:
                resolved_name, lat, lon = cname, clat, clon
                break

    try:
        async with httpx.AsyncClient(timeout=12.0, headers={"User-Agent": _UA}) as client:
            if lat is None or lon is None:
                geo = await client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": raw_loc, "count": 1, "language": "vi", "format": "json"},
                )
                if geo.status_code == 200:
                    results = (geo.json() or {}).get("results") or []
                    if results:
                        top = results[0]
                        lat = float(top["latitude"])
                        lon = float(top["longitude"])
                        country = top.get("country") or ""
                        resolved_name = f"{top.get('name', raw_loc)}" + (f", {country}" if country else "")
                if lat is None or lon is None:
                    return {"ok": False, "error": f"Không tìm thấy địa điểm '{raw_loc}'."}

            w = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                    "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "timezone": "auto",
                    "forecast_days": 1,
                },
            )
            if w.status_code != 200:
                return {"ok": False, "error": f"Dịch vụ thời tiết trả về mã {w.status_code}."}
            data = w.json()
            cur = data.get("current") or {}
            daily = data.get("daily") or {}
            code = int(cur.get("weather_code") or 0)
            condition_vi = _WMO_VI.get(code, "Thời tiết bình thường")
            rain_prob = ((daily.get("precipitation_probability_max") or [None])[0])
            tmax = ((daily.get("temperature_2m_max") or [None])[0])
            tmin = ((daily.get("temperature_2m_min") or [None])[0])
            temp = cur.get("temperature_2m")
            feels = cur.get("apparent_temperature")
            hum = cur.get("relative_humidity_2m")

            summary = (
                f"{resolved_name}: hiện tại {temp}°C (cảm giác như {feels}°C), độ ẩm {hum}%, {condition_vi.lower()}."
            )
            if tmin is not None and tmax is not None:
                summary += f" Trong ngày dao động {tmin}°C – {tmax}°C."
            if rain_prob is not None:
                summary += f" Khả năng mưa tối đa: {rain_prob}%."
            return {
                "ok": True,
                "location": resolved_name,
                "temperature_c": temp,
                "feels_like_c": feels,
                "humidity_pct": hum,
                "temp_min_c": tmin,
                "temp_max_c": tmax,
                "rain_probability_pct": rain_prob,
                "condition_vi": condition_vi,
                "summary_vi": summary,
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Không lấy được dữ liệu thời tiết: {exc}"}


# ---- Safe Exact Calculator (AST-only, zero eval) ----

def _eval_math_ast(node) -> float | int:
    import ast
    import math
    import operator

    bin_ops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
        ast.Pow: lambda a, b: operator.pow(a, b) if abs(b) <= 1000 else (_ for _ in ()).throw(ValueError("Số mũ quá lớn")),
    }
    unary_ops = {
        ast.UAdd: operator.pos,
        ast.USub: operator.neg,
    }
    safe_funcs = {
        "abs": abs,
        "round": round,
        "min": min,
        "max": max,
        "sum": lambda *args: sum(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else sum(args),
        "sqrt": math.sqrt,
        "ceil": math.ceil,
        "floor": math.floor,
    }

    if isinstance(node, ast.Expression):
        return _eval_math_ast(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Tuple) or isinstance(node, ast.List):
        if len(node.elts) > 500:
            raise ValueError("Danh sách số quá dài.")
        return [_eval_math_ast(e) for e in node.elts]  # type: ignore[return-value]
    if isinstance(node, ast.BinOp) and type(node.op) in bin_ops:
        left = _eval_math_ast(node.left)
        right = _eval_math_ast(node.right)
        return bin_ops[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in unary_ops:
        return unary_ops[type(node.op)](_eval_math_ast(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in safe_funcs:
        args = [_eval_math_ast(a) for a in node.args]
        return safe_funcs[node.func.id](*args)
    raise ValueError("Biểu thức chứa toán tử hoặc hàm không được hỗ trợ.")


@tool(
    name="calculate",
    description=(
        "Máy tính số học chính xác trên Server (cộng, trừ, nhân, chia, phần trăm %, luỹ thừa, "
        "round, sum, min, max, sqrt) — dùng khi tính tiền, hoá đơn, phần trăm, tổng bảng Excel để không tính nhẩm sai."
    ),
    parameters={
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "Biểu thức số học (VD: '(1250000 + 480000) * 1.08', '15% * 3500000', 'round(100 / 3, 2)')",
            },
        },
        "required": ["expression"],
    },
)
def calculate(expression: str) -> dict:
    import ast
    raw = str(expression or "").strip()
    if not raw or len(raw) > 500:
        return {"ok": False, "error": "Biểu thức tính toán không hợp lệ."}
    # Normalize common human notation: `15%` -> `(15/100)`, `×` -> `*`, `÷` -> `/`
    normalized = raw.replace("×", "*").replace("÷", "/").replace("^", "**")
    normalized = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", normalized)
    try:
        tree = ast.parse(normalized, mode="eval")
        val = _eval_math_ast(tree)
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        formatted_vi = f"{val:,.2f}".rstrip("0").rstrip(".") if isinstance(val, float) else f"{val:,}"
        return {
            "ok": True,
            "expression": raw,
            "result": val,
            "formatted": formatted_vi,
        }
    except ZeroDivisionError:
        return {"ok": False, "error": "Lỗi chia cho 0."}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Không tính được biểu thức '{raw}': {exc}"}


# ---- Everyday Personal Todo Checklist ----

@tool(
    name="todo_manage",
    description=(
        "Quản lý danh sách việc cần làm hằng ngày của người dùng (thêm việc mới, xem danh sách, "
        "đánh dấu hoàn thành hoặc xoá việc)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "list", "complete", "uncomplete", "delete"],
                "description": "Thao tác cần thực hiện",
            },
            "title": {
                "type": "string",
                "description": "Tên việc cần làm (dùng khi action='add')",
            },
            "due_note": {
                "type": "string",
                "description": "Ghi chú thời hạn tuỳ chọn (VD: 'Chiều nay 16h', 'Thứ Sáu')",
            },
            "todo_id": {
                "type": "integer",
                "description": "Mã số #id của việc (dùng khi complete / uncomplete / delete)",
            },
            "include_done": {
                "type": "boolean",
                "default": True,
                "description": "Có hiển thị cả việc đã hoàn thành khi list hay không",
            },
        },
        "required": ["action"],
    },
)
def todo_manage(
    action: str,
    title: str = "",
    due_note: str = "",
    todo_id: int | None = None,
    include_done: bool = True,
) -> dict:
    from core import db
    act = (action or "").strip().lower()
    if act == "add":
        if not (title or "").strip():
            return {"ok": False, "error": "Thiếu tên việc cần thêm (title)."}
        item = db.add_todo(title=title, due_note=due_note)
        return {"ok": True, "action": "add", "item": item}
    if act == "list":
        items = db.list_todos(include_done=bool(include_done))
        pending_cnt = sum(1 for x in items if not x.get("done"))
        return {"ok": True, "action": "list", "pending_count": pending_cnt, "items": items}
    if act in ("complete", "uncomplete"):
        if not todo_id:
            return {"ok": False, "error": "Thiếu mã công việc (todo_id)."}
        updated = db.set_todo_done(int(todo_id), done=(act == "complete"))
        if not updated:
            return {"ok": False, "error": f"Không tìm thấy mục việc #{todo_id}."}
        return {"ok": True, "action": act, "item": updated}
    if act == "delete":
        if not todo_id:
            return {"ok": False, "error": "Thiếu mã công việc (todo_id)."}
        deleted = db.delete_todo(int(todo_id))
        if not deleted:
            return {"ok": False, "error": f"Không tìm thấy mục việc #{todo_id}."}
        return {"ok": True, "action": "delete", "todo_id": int(todo_id)}
    return {"ok": False, "error": f"Thao tác '{action}' không hợp lệ."}


# ---- Direct Conversational Scheduling & Reminders ----

@tool(
    name="schedule_task",
    description=(
        "Đặt lịch nhắc nhở 1 lần hoặc tạo công việc tự động lặp lại theo lịch từ câu tiếng Việt tự nhiên "
        "(VD: 'sau 30 phút nữa', 'sáng mai 7h', 'mỗi sáng 7h30 thứ 2 đến thứ 6'). "
        "Dùng ngay khi người dùng nhờ nhắc việc hoặc hẹn giờ làm định kỳ trong khung trò chuyện."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Tên ngắn gọn dễ hiểu của lời nhắc / công việc (VD: 'Nhắc uống thuốc', 'Điểm tin sáng')",
            },
            "when_vi": {
                "type": "string",
                "description": "Thời điểm hoặc chu kỳ bằng tiếng Việt (VD: 'sau 20 phút nữa', 'chiều nay 16h', '7h sáng mỗi ngày', hoặc biểu thức cron 5 trường)",
            },
            "instruction": {
                "type": "string",
                "description": "Lời dặn chi tiết cho AI thực hiện khi đến giờ (VD: 'Hiện thông báo nhắc uống nước bằng desktop_notify')",
            },
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Danh sách mã công cụ cần dùng khi đến giờ (mặc định ['desktop_notify'] cho lời nhắc màn hình)",
            },
            "enabled": {
                "type": "boolean",
                "default": True,
                "description": "True để bật lịch chạy ngay, False để lưu dạng nháp tạm tắt",
            },
        },
        "required": ["name", "when_vi", "instruction"],
    },
)
def schedule_task(
    name: str,
    when_vi: str,
    instruction: str,
    tools: list[str] | None = None,
    enabled: bool = True,
) -> dict:
    from api.web import _cron_to_vi
    from core import db
    from core.natural_cron import parse_natural_schedule
    from scheduler.engine import _build_trigger, notify_scheduler_reload

    clean_name = (name or "").strip()[:120]
    clean_when = (when_vi or "").strip()
    clean_prompt = (instruction or "").strip()[:4000]
    if not clean_name or not clean_when or not clean_prompt:
        return {"ok": False, "error": "Vui lòng cung cấp đủ tên việc, thời gian và nội dung thực hiện."}

    parsed = parse_natural_schedule(clean_when)
    trigger_cfg: dict | None = None
    schedule_label = clean_when

    if parsed.get("ok") and isinstance(parsed.get("trigger_config"), dict):
        trigger_cfg = parsed["trigger_config"]
        schedule_label = parsed.get("human_vi") or _cron_to_vi(parsed.get("cron") or "") or clean_when
    else:
        parts = clean_when.split()
        if len(parts) == 5:
            cand = {"type": "cron", "minute": parts[0], "hour": parts[1], "day": parts[2], "month": parts[3], "day_of_week": parts[4]}
            try:
                if _build_trigger(cand) is not None:
                    trigger_cfg = cand
                    schedule_label = _cron_to_vi(clean_when) or clean_when
            except Exception:
                trigger_cfg = None

    if not trigger_cfg:
        return {
            "ok": False,
            "error": parsed.get("error") or f"Chưa hiểu lịch '{clean_when}'. Hãy dùng dạng như 'sau 30 phút nữa', 'sáng mai 8h', hoặc '7h30 sáng mỗi ngày'.",
        }

    picked_tools = [str(t).strip() for t in (tools or ["desktop_notify"]) if str(t).strip()]
    if "desktop_notify" not in picked_tools and not any(t.endswith("_send") or "send_" in t or "write" in t for t in picked_tools):
        picked_tools.append("desktop_notify")

    profiles = db.list_profiles()
    pid = profiles[0]["id"] if profiles else db.create_profile("Mặc định", description="Nhóm công việc tự động 24/7")
    aid = db.create_activity(
        profile_id=pid,
        name=clean_name,
        description=f"Tạo từ Trợ lý ({schedule_label})",
        prompt=clean_prompt,
        trigger_type="schedule",
        trigger_config=trigger_cfg,
        tools=picked_tools,
        enabled=bool(enabled),
    )
    notify_scheduler_reload()
    return {
        "ok": True,
        "activity_id": aid,
        "name": clean_name,
        "schedule_vi": schedule_label,
        "enabled": bool(enabled),
        "tools": picked_tools,
    }


@tool(
    name="list_scheduled_tasks",
    description="Xem danh sách các lịch nhắc nhở và công việc tự động hiện có của người dùng.",
    parameters={"type": "object", "properties": {}},
)
def list_scheduled_tasks() -> dict:
    from api.web import _cron_from_cfg, _cron_to_vi, _interval_to_vi
    from core import db
    acts = db.list_activities()
    items = []
    for a in acts[:50]:
        cfg = a.get("trigger_config") or {}
        cron = _cron_from_cfg(cfg)
        sched = _cron_to_vi(cron) if cron else (_interval_to_vi(cfg) or ("Khi bấm nút" if a.get("trigger_type") == "manual" else a.get("trigger_type")))
        items.append({
            "id": a["id"],
            "name": a["name"],
            "enabled": bool(a.get("enabled")),
            "schedule_vi": sched,
        })
    return {"ok": True, "count": len(items), "items": items}


@tool(
    name="toggle_scheduled_task",
    description="Bật, tạm tắt hoặc xoá một lịch nhắc nhở / công việc tự động theo ID.",
    parameters={
        "type": "object",
        "properties": {
            "activity_id": {"type": "integer", "description": "Mã số #id của công việc"},
            "action": {"type": "string", "enum": ["enable", "disable", "delete"], "default": "disable"},
        },
        "required": ["activity_id", "action"],
    },
)
def toggle_scheduled_task(activity_id: int, action: str = "disable") -> dict:
    from core import db
    from scheduler.engine import notify_scheduler_reload
    aid = int(activity_id)
    act = db.get_activity(aid)
    if not act:
        return {"ok": False, "error": f"Không tìm thấy công việc #{aid}."}
    mode = (action or "").strip().lower()
    if mode == "delete":
        db.delete_activity(aid)
        notify_scheduler_reload()
        return {"ok": True, "activity_id": aid, "name": act["name"], "action": "deleted"}
    new_enabled = mode == "enable"
    db.update_activity(aid, enabled=new_enabled)
    notify_scheduler_reload()
    return {"ok": True, "activity_id": aid, "name": act["name"], "enabled": new_enabled}


# ---- Server-Side Office Document Creator (.xlsx & .docx) + Optional Thin-Client Save ----

@tool(
    name="create_office_document",
    description=(
        "Tạo tệp Word (.docx) hoặc bảng tính Excel (.xlsx) hoàn chỉnh ngay trên Server "
        "(lưu sẵn vào Tủ tệp Tempo kèm đường link tải về, và có thể tự động gửi lưu thẳng về thư mục trên Máy tính cá nhân đang kết nối)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Tên tệp cần tạo, kết thúc bằng .xlsx hoặc .docx (VD: 'bang-chi-tieu-thang-12.xlsx', 'bien-ban-hop.docx')",
            },
            "title": {
                "type": "string",
                "description": "Tiêu đề văn bản (cho .docx) hoặc tên Sheet (cho .xlsx)",
            },
            "paragraphs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Danh sách các đoạn văn bản (dùng cho tệp Word .docx)",
            },
            "rows": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "string"}},
                "description": "Dữ liệu bảng gồm các dòng (dòng đầu là tiêu đề cột) — bắt buộc cho .xlsx và tuỳ chọn cho bảng trong .docx",
            },
            "save_to_local_pc": {
                "type": "boolean",
                "default": False,
                "description": "Đặt True nếu người dùng muốn lưu trực tiếp tệp vừa tạo về thư mục trên Máy tính cá nhân đã ghép nối",
            },
            "local_subpath": {
                "type": "string",
                "description": "Tên tệp hoặc đường dẫn tương đối trên máy cá nhân khi save_to_local_pc=True (mặc định dùng cùng filename)",
            },
        },
        "required": ["filename"],
    },
)
async def create_office_document(
    filename: str,
    title: str = "",
    paragraphs: list[str] | None = None,
    rows: list[list[str]] | None = None,
    save_to_local_pc: bool = False,
    local_subpath: str = "",
) -> dict:
    import base64
    from pathlib import Path
    from urllib.parse import quote
    from tools.doc_reader import build_docx_bytes, build_xlsx_bytes
    from tools.file_ops import _resolve_safe_path, _storage_root

    raw_name = Path(str(filename or "").strip()).name
    if not raw_name:
        return {"ok": False, "error": "Thiếu tên tệp (filename)."}
    ext = Path(raw_name).suffix.lower()
    if ext not in (".docx", ".xlsx"):
        raw_name = f"{raw_name}.xlsx" if rows and not paragraphs else f"{raw_name}.docx"
        ext = Path(raw_name).suffix.lower()

    safe_rows = [["" if c is None else str(c) for c in r] for r in (rows or []) if isinstance(r, (list, tuple))]
    if ext == ".xlsx":
        if not safe_rows:
            return {"ok": False, "error": "Cần truyền dữ liệu bảng `rows` để tạo tệp Excel (.xlsx)."}
        raw_bytes = build_xlsx_bytes(sheet_title=title or "Du lieu", rows=safe_rows)  # type: ignore[arg-type]
    else:
        raw_bytes = build_docx_bytes(title=title, paragraphs=paragraphs or [], table_rows=safe_rows or None)

    rel_path = f"exports/{raw_name}"
    target, err = _resolve_safe_path(rel_path)
    if err or target is None:
        return {"ok": False, "error": err or "Tên tệp không hợp lệ."}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw_bytes)

    try:
        rel_clean = target.resolve().relative_to(_storage_root()).as_posix()
    except ValueError:
        rel_clean = rel_path

    download_url = f"/api/files/download?path={quote(rel_clean)}"
    out: dict = {
        "ok": True,
        "filename": raw_name,
        "format": ext.lstrip("."),
        "bytes": len(raw_bytes),
        "web_storage_path": rel_clean,
        "download_url": download_url,
    }

    if save_to_local_pc:
        from agent import mcp_bridge, tools as tool_registry
        dest_path = (local_subpath or "").strip() or raw_name
        write_payload = {
            "path": dest_path,
            "content": "",
            "encoding": "base64",
            "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "overwrite": True,
        }
        if mcp_bridge.list_online_machines() and tool_registry.get_tool("local_write_file") is not None:
            pc_res = await tool_registry.execute("local_write_file", dict(write_payload))
            out["local_pc_save"] = pc_res
        else:
            queued_ids = mcp_bridge.enqueue_for_offline_machines("write_file", write_payload)
            if queued_ids:
                out["local_pc_save"] = {
                    "ok": True,
                    "queued_offline": True,
                    "queued_machines": queued_ids,
                    "note": "Máy tính cá nhân hiện đang tắt — tệp đã được đưa vào hàng đợi và sẽ tự động gửi về máy ngay khi bật lên.",
                }
            else:
                out["local_pc_save"] = {
                    "ok": False,
                    "error": "Chưa có máy tính cá nhân nào ghép nối. Người dùng vẫn có thể tải trực tiếp qua đường link trên Web.",
                }
    return out

