"""Lightweight optional password protection for Web UI & REST API.

Zero external dependencies (uses stdlib hmac/hashlib/base64).
- When `config.app_password` is empty (default): disabled, zero friction.
- When `config.app_password` is set (via `.env` or the Setup UI):
  - Browser users sign in at `/login` (sets an HttpOnly HMAC-signed cookie).
  - API clients can pass `Authorization: Bearer <password>` or Basic Auth.
  -Changing the password automatically invalidates old session cookies.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import time
from collections import deque
from threading import Lock
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from core.config import config
from core.connectors import get_secret_key_bytes

COOKIE_NAME = "tempo_session"
_PUBLIC_PREFIXES = ("/static/", "/ws/mcp", "/tempo-local/native/")
_PUBLIC_EXACT = {
    "/login", "/logout", "/api/healthz", "/sw.js",
    "/manifest.json", "/favicon.ico", "/tempo-local/client.py",
    "/tempo-local/install.bat", "/tempo-local/install.command",
}

# --- In-memory login rate limiter (per client IP, sliding window, bounded RAM) ---
# Protects /login from brute-force without pulling in slowapi or redis.
_LOGIN_RATE_LIMIT = 5          # max failed attempts
_LOGIN_RATE_WINDOW = 60.0      # within this many seconds
_MAX_TRACKED_IPS = 1024        # hard cap so spoofed/distributed floods never bloat RAM
_login_attempts: dict[str, deque[float]] = {}
_login_attempts_lock = Lock()


_TRUSTED_LOCAL_NETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7")
)


def _is_trusted_proxy_peer(host: str) -> bool:
    """Only trust X-Forwarded-For when the direct socket peer is loopback/RFC1918
    (local nginx/Caddy/ngrok/Docker bridge) or TRUST_PROXY_HEADERS=true."""
    if config.trust_proxy_headers:
        return True
    if not host or host in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return any(addr in net for net in _TRUSTED_LOCAL_NETS)
    except ValueError:
        return False


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if _is_trusted_proxy_peer(peer):
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff[:64]
    return (peer or "unknown")[:64]


def _prune_stale_locked(now: float) -> None:
    """Evict expired IP buckets and enforce _MAX_TRACKED_IPS under lock."""
    expired_keys = [
        k for k, dq in _login_attempts.items()
        if not dq or (now - dq[-1]) > _LOGIN_RATE_WINDOW
    ]
    for k in expired_keys:
        _login_attempts.pop(k, None)
    while len(_login_attempts) >= _MAX_TRACKED_IPS:
        oldest_key = next(iter(_login_attempts))
        _login_attempts.pop(oldest_key, None)


def _login_check_rate_limit(ip: str) -> tuple[bool, float]:
    """Return (allowed, seconds_until_retry). Does NOT record this attempt."""
    now = time.monotonic()
    with _login_attempts_lock:
        hits = _login_attempts.get(ip)
        if hits is None:
            return True, 0.0
        while hits and (now - hits[0]) > _LOGIN_RATE_WINDOW:
            hits.popleft()
        if not hits:
            _login_attempts.pop(ip, None)
            return True, 0.0
        if len(hits) >= _LOGIN_RATE_LIMIT:
            retry_in = _LOGIN_RATE_WINDOW - (now - hits[0])
            return False, max(1.0, retry_in)
        return True, 0.0


def _login_record_failure(ip: str) -> None:
    now = time.monotonic()
    with _login_attempts_lock:
        if len(_login_attempts) >= _MAX_TRACKED_IPS or len(_login_attempts) % 64 == 0:
            _prune_stale_locked(now)
        dq = _login_attempts.setdefault(ip, deque())
        while dq and (now - dq[0]) > _LOGIN_RATE_WINDOW:
            dq.popleft()
        dq.append(now)


def _login_reset(ip: str) -> None:
    with _login_attempts_lock:
        _login_attempts.pop(ip, None)


def _sanitize_next_url(raw: str | None) -> str:
    candidate = (raw or "/").strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    if any(ch in candidate for ch in ("\r", "\n", "\x00", "\\")):
        return "/"
    return candidate


def make_session_token(password: str) -> str:
    secret = get_secret_key_bytes()
    pwd_digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
    sig = hmac.new(secret, f"tempo-auth:{pwd_digest}".encode("utf-8"), hashlib.sha256).hexdigest()
    return sig


def is_request_authenticated(request: Request) -> bool:
    expected_pwd = (config.app_password or "").strip()
    if not expected_pwd:
        return True

    expected_token = make_session_token(expected_pwd)
    cookie_val = request.cookies.get(COOKIE_NAME) or ""
    if cookie_val and hmac.compare_digest(cookie_val, expected_token):
        return True

    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
        if hmac.compare_digest(provided.encode("utf-8"), expected_pwd.encode("utf-8")):
            return True
    elif auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            _, _, provided = decoded.partition(":")
            if hmac.compare_digest(provided.encode("utf-8"), expected_pwd.encode("utf-8")):
                return True
        except Exception:
            pass
    return False


def is_https_request(request: Request) -> bool:
    """True when the request arrived over HTTPS (directly or behind a TLS-terminating proxy)."""
    if request.url.scheme == "https":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def _normalize_host(raw: str) -> str:
    """Lowercase netloc (first item if comma-separated) with default :80 / :443 stripped."""
    h = (raw or "").split(",")[0].strip().strip('"').lower()
    if not h:
        return ""
    if h.endswith(":443"):
        h = h[:-4]
    elif h.endswith(":80"):
        h = h[:-3]
    return h


def _is_ip_or_local_host(netloc: str) -> bool:
    """True when netloc is localhost, loopback, private LAN, or a raw IP literal."""
    h = _normalize_host(netloc)
    if not h:
        return False
    if h.startswith("["):
        host_only = h.split("]", 1)[0].lstrip("[")
    else:
        host_only = h.split(":", 1)[0]
    if host_only in {"localhost", "127.0.0.1", "::1", "0.0.0.0", "testserver"}:
        return True
    if host_only.endswith((".local", ".localhost", ".internal")):
        return True
    try:
        ipaddress.ip_address(host_only)
        return True
    except ValueError:
        return False


def is_public_unprotected_request(request: Request) -> bool:
    """True when Tempo is accessed via a public domain/IP (e.g. ngrok, Cloudflare Tunnel, VPS)
    while APP_PASSWORD is still empty."""
    if (config.app_password or "").strip():
        return False
    # Note: uvicorn's default ProxyHeadersMiddleware may have already unwrapped
    # request.client.host to the remote visitor's public IP, so inspect X-Forwarded-Host
    # unconditionally for UI warning purposes.
    raw_host = (
        (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
        or (request.headers.get("x-original-host") or "").split(",")[0].strip()
        or (request.headers.get("host") or request.url.netloc or "").strip()
    )
    if not raw_host:
        return False
    if raw_host.startswith("["):
        host = raw_host.split("]", 1)[0].lstrip("[").lower()
    else:
        host = raw_host.split(":", 1)[0].strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "::1", "0.0.0.0", "testserver"}:
        return False
    if host.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return False
    except ValueError:
        pass
    return True


def _expected_hosts(request: Request) -> set[str]:
    """Collect valid target hosts for CSRF Origin/Referer comparison.

    Includes `Host`, `X-Forwarded-Host`, `X-Original-Host`, RFC 7239 `Forwarded: host=...`,
    and configured `CORS_ORIGINS`. Safe against browser CSRF because cross-origin HTML forms
    and non-preflighted requests cannot set `X-Forwarded-Host`, while `uvicorn`'s built-in
    `ProxyHeadersMiddleware` rewrites `request.client.host` to the visitor's public IP before
    ASGI middlewares run.
    """
    hosts: set[str] = set()
    for raw in (
        request.url.netloc,
        request.headers.get("host"),
        request.headers.get("x-forwarded-host"),
        request.headers.get("x-original-host"),
    ):
        norm = _normalize_host(raw or "")
        if norm:
            hosts.add(norm)

    fwd = request.headers.get("forwarded") or ""
    for part in fwd.split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip().lower() == "host" and v:
            norm = _normalize_host(v)
            if norm:
                hosts.add(norm)

    if config.cors_origins:
        from urllib.parse import urlparse
        for o in config.cors_origins.split(","):
            norm = _normalize_host(urlparse(o.strip()).netloc)
            if norm:
                hosts.add(norm)
    return hosts


def _is_cross_site_mutation(request: Request) -> bool:
    """Defense-in-depth CSRF check for state-changing requests (POST/PUT/PATCH/DELETE).

    Follows OWASP / W3C Fetch Metadata best practices:
    1. Bearer / Basic API clients are immune to cookie CSRF -> allow.
    2. Browser-enforced `Sec-Fetch-Site` forbidden header (cannot be forged by JS/HTML):
       - `same-origin` or `none` -> guaranteed same-origin browser action -> allow
         (crucial because Chromium sends `Origin: null` on same-origin `<form method="post">`
         navigations when `Referrer-Policy: no-referrer` is set, and tunnels like `ngrok`
         may rewrite `Host: localhost:8000`).
       - `cross-site` or `same-site` -> cross-origin or sibling-subdomain browser attack
         (including sandboxed `<iframe>`, `data:`, and external forms/fetch) -> block (403).
    3. Fallback when `Sec-Fetch-Site` is absent (older browsers / non-Fetch clients):
       strictly validate `Origin` (rejecting `Origin: null`) and `Referer` against `_expected_hosts`.
    """
    if request.method.upper() not in ("POST", "PUT", "PATCH", "DELETE"):
        return False
    # Bearer / Basic API clients are immune to browser cookie CSRF
    auth_hdr = (request.headers.get("authorization") or "").strip().lower()
    if auth_hdr.startswith(("bearer ", "basic ")):
        return False

    sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch in ("cross-site", "same-site"):
        return True
    if sec_fetch in ("same-origin", "none"):
        return False

    expected = _expected_hosts(request)

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return True
        from urllib.parse import urlparse
        parsed_orig = urlparse(origin)
        orig_host = _normalize_host(parsed_orig.netloc)
        if not orig_host or orig_host not in expected:
            return True
        return False

    # Legacy browser fallback (N2): if neither Sec-Fetch-Site nor Origin was sent,
    # verify Referer host whenever Referer is present.
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        from urllib.parse import urlparse
        parsed_ref = urlparse(referer)
        ref_host = _normalize_host(parsed_ref.netloc)
        if not ref_host or ref_host not in expected:
            return True
    return False


class OptionalAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if _is_cross_site_mutation(request):
            return JSONResponse(
                {"detail": "Yêu cầu từ nguồn bên ngoài bị chặn để bảo vệ an toàn (CSRF)."},
                status_code=403,
            )

        if not (config.app_password or "").strip():
            return await call_next(request)

        path = request.url.path
        if path in _PUBLIC_EXACT or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            return await call_next(request)

        if is_request_authenticated(request):
            return await call_next(request)

        if request.headers.get("hx-request") == "true":
            return JSONResponse(
                {"detail": "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại."},
                status_code=401,
                headers={"HX-Redirect": "/login"},
            )

        if path.startswith("/api/"):
            return JSONResponse(
                {"detail": "Yêu cầu mật khẩu truy cập (Authorization: Bearer <APP_PASSWORD>)."},
                status_code=401,
            )

        next_url = quote(str(request.url.path), safe="/")
        return RedirectResponse(url=f"/login?next={next_url}", status_code=303)


router = APIRouter(include_in_schema=False)


def _render_login_html(error: str = "", next_url: str = "/") -> str:
    safe_error = html.escape(error or "", quote=True)
    safe_next_attr = html.escape(_sanitize_next_url(next_url), quote=True)
    err_block = (
        f'<div class="mb-4 rounded-xl bg-rose-50 dark:bg-rose-500/10 border border-rose-200 '
        f'dark:border-rose-500/20 px-3.5 py-2.5 text-xs text-rose-700 dark:text-rose-300">{safe_error}</div>'
        if safe_error
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="vi" class="h-full antialiased">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Đăng nhập · Tempo</title>
  <link rel="stylesheet" href="/static/vendor/ph-regular.css">
  <link rel="stylesheet" href="/static/vendor/ph-fill.css">
  <link rel="stylesheet" href="/static/app.tailwind.css">
  <link rel="stylesheet" href="/static/app.css">
  <script>
    try {{
      var s = localStorage.getItem('tempo-theme');
      if (s === 'dark' || (!s && matchMedia('(prefers-color-scheme: dark)').matches))
        document.documentElement.classList.add('dark');
    }} catch (e) {{}}
  </script>
</head>
<body class="min-h-full bg-zinc-50 dark:bg-zinc-950 text-zinc-900 dark:text-zinc-100 flex items-center justify-center p-4">
  <div class="w-full max-w-md space-y-4">
    <div class="card p-6 md:p-8 shadow-lg space-y-5">
      <div class="flex items-center gap-3">
        <span class="inline-flex w-10 h-10 rounded-xl bg-accent-700 items-center justify-center shrink-0">
          <i class="ph-fill ph-waveform text-lg text-white"></i>
        </span>
        <div>
          <div class="font-semibold text-base tracking-tight">Trợ lý Tempo</div>
          <div class="text-xs text-zinc-500">Trợ lý AI cá nhân cho công việc &amp; đời sống hằng ngày</div>
        </div>
      </div>

      <!-- Brief friendly introduction for first-time visitors -->
      <div class="rounded-xl bg-zinc-50 dark:bg-zinc-900/70 border border-zinc-200/80 dark:border-zinc-800 p-3.5 space-y-2 text-xs text-zinc-600 dark:text-zinc-400">
        <div class="flex items-center gap-2">
          <i class="ph-fill ph-chat-circle-dots text-accent-600 text-sm shrink-0"></i>
          <span>Hỏi đáp, soạn thảo, tạo bảng Excel &amp; đặt lịch nhắc bằng tiếng Việt tự nhiên</span>
        </div>
        <div class="flex items-center gap-2">
          <i class="ph-fill ph-desktop text-accent-600 text-sm shrink-0"></i>
          <span>Kết nối máy tính cá nhân siêu nhẹ — đọc Word/Excel/PDF/Ảnh trực tiếp trên máy chủ</span>
        </div>
        <div class="flex items-center gap-2">
          <i class="ph-fill ph-shield-check text-accent-600 text-sm shrink-0"></i>
          <span>Không gian riêng tư của bạn đang được bảo vệ bằng mật khẩu</span>
        </div>
      </div>

      {err_block}
      <form method="post" action="/login" class="space-y-4">
        <input type="hidden" name="next" value="{safe_next_attr}">
        <div>
          <label for="tempo-pwd" class="text-xs font-medium text-zinc-600 dark:text-zinc-400">Mật khẩu của bạn</label>
          <div class="relative mt-1.5">
            <input id="tempo-pwd" type="password" name="password" required autofocus placeholder="Nhập mật khẩu để mở Trợ lý..."
                   class="w-full pl-3.5 pr-10 py-2.5 rounded-xl border border-zinc-200 dark:border-zinc-800
                          bg-white dark:bg-zinc-900 text-sm focus:outline-none focus:border-accent-500">
            <button type="button" id="toggle-pwd" aria-label="Hiện hoặc ẩn mật khẩu" title="Hiện / ẩn mật khẩu"
                    class="absolute inset-y-0 right-0 px-3 flex items-center text-zinc-400 hover:text-zinc-700 dark:hover:text-zinc-200">
              <i id="toggle-pwd-icon" class="ph ph-eye text-base"></i>
            </button>
          </div>
        </div>
        <button type="submit"
                class="press w-full py-2.5 rounded-xl bg-accent-700 hover:bg-accent-600 text-white text-sm font-semibold transition-colors">
          Mở trợ lý Tempo
        </button>
      </form>

      <details class="pt-1 border-t border-zinc-100 dark:border-zinc-800 text-xs text-zinc-500">
        <summary class="cursor-pointer select-none hover:text-zinc-800 dark:hover:text-zinc-200 font-medium">
          Bạn quên mật khẩu truy cập?
        </summary>
        <div class="mt-2 space-y-1.5 leading-relaxed text-[11.5px]">
          <p>Trên máy chủ đang chạy Tempo, mở cửa sổ dòng lệnh tại thư mục dự án và chạy 1 lệnh duy nhất để đặt lại hoặc gỡ mật khẩu:</p>
          <code class="block rounded-lg bg-zinc-100 dark:bg-zinc-900 px-2.5 py-1.5 font-mono text-[11px] text-zinc-800 dark:text-zinc-200">python -m cli.main reset-password --clear</code>
        </div>
      </details>
    </div>
  </div>
  <script>
    (function () {{
      var btn = document.getElementById('toggle-pwd');
      var inp = document.getElementById('tempo-pwd');
      var ico = document.getElementById('toggle-pwd-icon');
      if (btn && inp && ico) {{
        btn.addEventListener('click', function () {{
          var show = inp.type === 'password';
          inp.type = show ? 'text' : 'password';
          ico.className = show ? 'ph ph-eye-slash text-base' : 'ph ph-eye text-base';
        }});
      }}
    }})();
  </script>
</body>
</html>"""


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if not (config.app_password or "").strip() or is_request_authenticated(request):
        return RedirectResponse(url="/", status_code=303)
    safe_next = _sanitize_next_url(next)
    return HTMLResponse(_render_login_html(next_url=safe_next))


@router.post("/login")
async def login_submit(request: Request):
    # Parse urlencoded body manually so python-multipart isn't required as an extra dependency!
    from urllib.parse import parse_qs
    raw = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw, keep_blank_values=True)
    password = (parsed.get("password", [""])[0] or "").strip()
    safe_next = _sanitize_next_url(parsed.get("next", ["/"])[0])

    ip = _client_ip(request)
    allowed, retry_in = _login_check_rate_limit(ip)
    if not allowed:
        return HTMLResponse(
            _render_login_html(
                error=f"Quá nhiều lần thử sai. Vui lòng đợi {int(retry_in)}s rồi thử lại.",
                next_url=safe_next,
            ),
            status_code=429,
            headers={"Retry-After": str(int(retry_in))},
        )

    expected = (config.app_password or "").strip()
    if not expected or hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8")):
        _login_reset(ip)
        resp = RedirectResponse(url=safe_next, status_code=303)
        if expected:
            resp.set_cookie(
                COOKIE_NAME,
                make_session_token(expected),
                httponly=True,
                secure=is_https_request(request),
                samesite="lax",
                max_age=30 * 86400,
            )
        return resp
    _login_record_failure(ip)
    return HTMLResponse(_render_login_html(error="Mật khẩu chưa đúng, vui lòng thử lại.", next_url=safe_next), status_code=401)


@router.post("/logout")
@router.get("/logout")
def logout(request: Request):
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(
        COOKIE_NAME,
        httponly=True,
        secure=is_https_request(request),
        samesite="lax",
    )
    return resp
