#!/usr/bin/env python3
"""Tempo Local Companion — Unified Thin-Client Desktop App (GUI + System Tray + CLI).

Single source of truth served at `/tempo-local/client.py`, imported by the
`tempo-local` package (`tempo-local gui`), and packaged into standalone
Windows `.exe` / macOS `.app` binaries via PyInstaller (`tempo-local/build_companion.py`).

Design principles:
- Ultra-lightweight on the user's PC: zero heavy Office/PDF/OCR libraries.
  Binary documents (.docx, .xlsx, .pptx, .pdf) and images (.png, .jpg, .webp)
  are streamed as raw base64 (up to 8 MB) so Tempo Server handles all extraction & AI.
- Safe by construction: every file operation is strictly sandboxed inside the
  user-chosen allowed directories, blocks `.env*` and `*.key` secret files, and
  `move_file` never permanently deletes user data.
- Non-tech friendly: double-click GUI with multi-folder graphical picker, 1-click
  pre-paired codes / `tempo://pair` deep links, autostart toggle, and background
  System Tray mode (`pystray` when available, or minimize-on-close taskbar mode).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import datetime, timezone
import inspect
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlparse
import webbrowser
from pathlib import Path

try:
    import websockets
except ImportError:
    if getattr(sys, "frozen", False):
        raise
    print("→ Đang tự động cài đặt thư viện kết nối gọn nhẹ (websockets)...", flush=True)
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "--user", "websockets"])
    import websockets

DEFAULT_SERVER = "__TEMPO_DEFAULT_SERVER__"
DEFAULT_PAIR_CODE = "__TEMPO_DEFAULT_CODE__"
CONFIG_PATH = Path.home() / ".config" / "tempo-local" / "client.json"
DEFAULT_ALLOW_DIR = Path.home() / "Documents" / "Tempo"

BINARY_DOC_EXTS = {".docx", ".xlsx", ".pptx", ".pdf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_BINARY_DOC_BYTES = 8 * 1024 * 1024
MAX_WS_FRAME_BYTES = 16 * 1024 * 1024
_SKIP_SEARCH_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".idea", ".vscode", "AppData", "Library"}

# Reference to the live System Tray icon, set once it is created. On Windows this
# is the most reliable way to raise a notification: its balloon goes through the
# already-registered Shell_NotifyIcon, so it is not silently dropped the way a
# WinRT toast is when the 'Windows PowerShell' AppUserModelID isn't registered.
_ACTIVE_TRAY = None

WINDOWS_PS = (
    "$ErrorActionPreference='Stop';"
    "$t=[string]$env:TEMPO_NOTIFY_TITLE;$b=[string]$env:TEMPO_NOTIFY_BODY;"
    "try{"
    "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
    "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]|Out-Null;"
    "$xml=New-Object Windows.Data.Xml.Dom.XmlDocument;"
    "$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text></text><text></text></binding></visual></toast>');"
    "$nodes=$xml.GetElementsByTagName('text');"
    "$nodes.Item(0).AppendChild($xml.CreateTextNode($t))|Out-Null;"
    "$nodes.Item(1).AppendChild($xml.CreateTextNode($b))|Out-Null;"
    "$toast=[Windows.UI.Notifications.ToastNotification]::new($xml);"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show($toast);exit 0"
    "}catch{"
    "Add-Type -AssemblyName System.Windows.Forms;Add-Type -AssemblyName System.Drawing;"
    "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
    "$n.Visible=$true;$n.BalloonTipTitle=$t;$n.BalloonTipText=if($b){$b}else{$t};"
    "$n.ShowBalloonTip(5000);Start-Sleep -Milliseconds 1200;$n.Dispose();exit 0}"
)


def _clean_placeholder(val: str) -> str:
    s = (val or "").strip()
    return "" if s.startswith("__TEMPO_") and s.endswith("__") else s


def normalize_pair_code(val: str) -> str:
    """Normalize a 6-digit code like '482-915' or '482 915' into '482915'."""
    return "".join(ch for ch in (val or "").strip().upper() if not ch.isspace() and ch != "-")


def parse_deep_link(uri: str) -> tuple[str, str]:
    """Parse `tempo://pair?server=https://...&code=482915` into (server, code)."""
    raw = (uri or "").strip()
    if not raw.lower().startswith("tempo://"):
        return "", ""
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    srv = (qs.get("server", [""])[0] or "").strip()
    code = normalize_pair_code(qs.get("code", [""])[0] or "")
    return srv, code


def _ws_url(server: str) -> str:
    base = server.strip().rstrip("/")
    if base.startswith("http://"):
        base = "ws://" + base[7:]
    elif base.startswith("https://"):
        base = "wss://" + base[8:]
    elif not base.startswith(("ws://", "wss://")):
        base = "wss://" + base
    return f"{base}/ws/mcp"


def _ws_headers(*, token: str = "", code: str = "") -> dict:
    h = {}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if code:
        h["X-Tempo-Pair-Code"] = code
    key = "additional_headers" if "additional_headers" in inspect.signature(websockets.connect).parameters else "extra_headers"
    return {key: h}


def _save_cfg(data: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(CONFIG_PATH), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    finally:
        os.close(fd)


def _load_cfg() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _is_secret_name(name: str) -> bool:
    low = (name or "").lower()
    return low.startswith(".env") or low.endswith(".key") or low == ".fernet.key"


def _resolve_allowed_path(raw_path: str, roots: list[Path]) -> tuple[Path | None, str | None]:
    raw = str(raw_path or "").strip()
    if not raw:
        return None, "Thiếu đường dẫn path."
    p = Path(os.path.expandvars(raw)).expanduser()
    if ".." in p.parts:
        return None, "Không được dùng '..' trong đường dẫn."
    if not p.is_absolute() and roots:
        p = roots[0] / p
    try:
        target = p.resolve()
    except OSError as exc:
        return None, f"Đường dẫn không hợp lệ: {exc}"
    if _is_secret_name(target.name):
        return None, "Không được phép thao tác với tệp khoá bảo mật (.env / .key)."
    if not any(target == r or r in target.parents for r in roots):
        allowed_str = ", ".join(str(r) for r in roots)
        return None, f"Đường dẫn nằm ngoài thư mục cho phép ({allowed_str})."
    return target, None


def _image_mime(ext: str) -> str:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext.lower(), "image/png")


def _read_file(args: dict, roots: list[Path]) -> dict:
    target, err = _resolve_allowed_path(args.get("path", ""), roots)
    if err or target is None:
        return {"ok": False, "error": err}
    if not target.exists() or not target.is_file():
        return {"ok": False, "error": "Tệp không tồn tại."}
    st_size = target.stat().st_size
    ext = target.suffix.lower()
    if ext in BINARY_DOC_EXTS or ext in IMAGE_EXTS:
        if st_size > MAX_BINARY_DOC_BYTES:
            return {"ok": False, "error": f"Tệp quá lớn ({st_size // 1024} KB, tối đa {MAX_BINARY_DOC_BYTES // (1024 * 1024)} MB)."}
        raw = target.read_bytes()
        out = {
            "ok": True,
            "path": str(target),
            "size": st_size,
            "encoding": "base64",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        }
        if ext in IMAGE_EXTS:
            out["mime_type"] = _image_mime(ext)
        return out
    max_b = max(1, min(int(args.get("max_bytes") or 65536), 262144))
    with target.open("rb") as fp:
        data = fp.read(max_b)
    return {"ok": True, "path": str(target), "size": st_size, "content": data.decode("utf-8", errors="replace")}


def _write_file(args: dict, roots: list[Path]) -> dict:
    target, err = _resolve_allowed_path(args.get("path", ""), roots)
    if err or target is None:
        return {"ok": False, "error": err}
    if target.exists() and not bool(args.get("overwrite")):
        return {"ok": False, "error": "Tệp đã tồn tại. Gửi overwrite=true nếu muốn ghi đè."}
    if args.get("encoding") == "base64" and isinstance(args.get("content_b64"), str):
        try:
            raw = base64.b64decode(args["content_b64"], validate=False)
        except Exception as exc:
            return {"ok": False, "error": f"Dữ liệu base64 không hợp lệ: {exc}"}
        if len(raw) > MAX_BINARY_DOC_BYTES:
            return {"ok": False, "error": "Dữ liệu tệp vượt ngưỡng 8 MB."}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return {"ok": True, "path": str(target), "bytes": target.stat().st_size, "binary": True}
    content = args.get("content")
    if content is None:
        return {"ok": False, "error": "Thiếu nội dung content."}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(content), encoding="utf-8")
    return {"ok": True, "path": str(target), "bytes": target.stat().st_size}


def _list_dir(args: dict, roots: list[Path]) -> dict:
    raw = str(args.get("path") or "").strip() or (str(roots[0]) if roots else "")
    target, err = _resolve_allowed_path(raw, roots)
    if err or target is None:
        return {"ok": False, "error": err}
    if not target.exists() or not target.is_dir():
        return {"ok": False, "error": "Thư mục không tồn tại."}
    pat = str(args.get("pattern") or "*")
    entries = []
    for p in sorted(target.glob(pat))[:500]:
        if _is_secret_name(p.name):
            continue
        try:
            st = p.stat()
            entries.append({
                "name": p.name,
                "type": "dir" if p.is_dir() else "file",
                "size": st.st_size if p.is_file() else None,
                "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
            })
        except OSError:
            continue
    return {"ok": True, "path": str(target), "allowed_roots": [str(r) for r in roots], "entries": entries}


def _search_files(args: dict, roots: list[Path]) -> dict:
    """Recursively search files across allowed folders by filename substring and/or extensions."""
    raw_base = str(args.get("path") or "").strip()
    if raw_base:
        base_dir, err = _resolve_allowed_path(raw_base, roots)
        if err or base_dir is None:
            return {"ok": False, "error": err}
        search_roots = [base_dir]
    else:
        search_roots = [r for r in roots if r.exists() and r.is_dir()]

    query = str(args.get("query") or "").strip().lower()
    raw_exts = args.get("extensions") or []
    if isinstance(raw_exts, str):
        raw_exts = [x.strip() for x in raw_exts.split(",") if x.strip()]
    ext_filter = {("." + x.lower().lstrip(".")) for x in raw_exts if isinstance(x, str) and x.strip()}
    limit = max(1, min(int(args.get("limit") or 50), 200))

    matches: list[dict] = []
    scanned = 0
    max_scan = 5000

    for root_dir in search_roots:
        for cur_root, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_SEARCH_DIRS and not d.startswith(".")]
            for fn in filenames:
                scanned += 1
                if scanned > max_scan:
                    break
                if _is_secret_name(fn) or fn.startswith("~$"):
                    continue
                if query and query not in fn.lower():
                    continue
                p = Path(cur_root) / fn
                ext = p.suffix.lower()
                if ext_filter and ext not in ext_filter:
                    continue
                try:
                    st = p.stat()
                    matches.append({
                        "name": fn,
                        "path": str(p),
                        "ext": ext,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                    })
                except OSError:
                    continue
            if scanned > max_scan:
                break

    matches.sort(key=lambda x: x["mtime"], reverse=True)
    trimmed = [{k: v for k, v in item.items() if k != "mtime"} for item in matches[:limit]]
    return {
        "ok": True,
        "query": query,
        "count": len(trimmed),
        "total_matched": len(matches),
        "allowed_roots": [str(r) for r in roots],
        "files": trimmed,
    }


def _move_file(args: dict, roots: list[Path]) -> dict:
    """Safely move or rename a file strictly inside allowed directories (never deletes permanently)."""
    src, err_s = _resolve_allowed_path(args.get("src", ""), roots)
    if err_s or src is None:
        return {"ok": False, "error": f"Đường dẫn nguồn không hợp lệ: {err_s}"}
    dst, err_d = _resolve_allowed_path(args.get("dst", ""), roots)
    if err_d or dst is None:
        return {"ok": False, "error": f"Đường dẫn đích không hợp lệ: {err_d}"}
    if not src.exists() or not src.is_file():
        return {"ok": False, "error": f"Tệp nguồn không tồn tại: {src}"}
    if dst.exists() and dst.is_dir():
        dst = (dst / src.name).resolve()
        if _is_secret_name(dst.name) or not any(dst == r or r in dst.parents for r in roots):
            return {"ok": False, "error": "Đường dẫn đích sau khi ghép tên tệp không hợp lệ."}
    if dst.exists() and not bool(args.get("overwrite")):
        return {"ok": False, "error": f"Tệp đích đã tồn tại ({dst.name}). Đặt overwrite=true nếu muốn ghi đè."}
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"ok": True, "src": str(src), "dst": str(dst)}


def _clipboard_read() -> dict:
    """Read plain text from the user's OS clipboard on demand."""
    max_chars = 30_000
    try:
        if sys.platform == "darwin" and shutil.which("pbpaste"):
            out = subprocess.check_output(["pbpaste"], timeout=4).decode("utf-8", errors="replace")
            return {"ok": True, "content": out[:max_chars], "truncated": len(out) > max_chars}
        if sys.platform in ("win32", "cygwin"):
            ps = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
            if ps:
                out = subprocess.check_output(
                    [ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", "Get-Clipboard -Raw"],
                    timeout=5,
                ).decode("utf-8", errors="replace")
                return {"ok": True, "content": out[:max_chars], "truncated": len(out) > max_chars}
        if sys.platform.startswith("linux"):
            for cmd in (["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]):
                if shutil.which(cmd[0]):
                    out = subprocess.check_output(cmd, timeout=4).decode("utf-8", errors="replace")
                    return {"ok": True, "content": out[:max_chars], "truncated": len(out) > max_chars}
        import tkinter as tk
        r = tk.Tk()
        r.withdraw()
        try:
            txt = r.clipboard_get()
        finally:
            r.destroy()
        return {"ok": True, "content": str(txt)[:max_chars], "truncated": len(str(txt)) > max_chars}
    except Exception as exc:
        return {"ok": False, "error": f"Clipboard hiện đang trống hoặc không đọc được: {exc}"}


def _clipboard_write(args: dict) -> dict:
    text = str(args.get("text") or "")
    if not text:
        return {"ok": False, "error": "Thiếu nội dung text cần chép vào Clipboard."}
    try:
        if sys.platform == "darwin" and shutil.which("pbcopy"):
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=4)
            return {"ok": True, "chars": len(text)}
        if sys.platform in ("win32", "cygwin"):
            ps = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
            if ps:
                subprocess.run(
                    [ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", "$input | Set-Clipboard"],
                    input=text.encode("utf-8"),
                    check=True,
                    timeout=5,
                )
                return {"ok": True, "chars": len(text)}
        if sys.platform.startswith("linux"):
            for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
                if shutil.which(cmd[0]):
                    subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=4)
                    return {"ok": True, "chars": len(text)}
        import tkinter as tk
        r = tk.Tk()
        r.withdraw()
        try:
            r.clipboard_clear()
            r.clipboard_append(text)
            r.update()
        finally:
            r.destroy()
        return {"ok": True, "chars": len(text)}
    except Exception as exc:
        return {"ok": False, "error": f"Không chép được vào Clipboard: {exc}"}


def _open_url(args: dict) -> dict:
    raw = str(args.get("url") or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "error": "Chỉ cho phép mở đường dẫn trang web bắt đầu bằng http:// hoặc https://."}
    if any(ch in raw for ch in ("\n", "\r", "\x00")):
        return {"ok": False, "error": "Đường dẫn chứa ký tự không hợp lệ."}
    ok = webbrowser.open(raw, new=2)
    return {"ok": bool(ok), "url": raw}


# Extensions we refuse to "open" because the OS would EXECUTE them rather than
# just display them. Running a program is shell_run's job (with its own
# allowlist) — keeping these out of open_file stops a "mở tài liệu" request from
# turning into code execution if the assistant is ever steered toward one.
_OPEN_BLOCKED_EXTS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".scr", ".pif", ".cpl", ".lnk",
    ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta",
    ".jar", ".reg", ".sh", ".bash", ".zsh", ".command", ".app", ".pkg", ".run",
}


def _open_file(args: dict, roots: list[Path]) -> dict:
    """Open a document, image or folder with the machine's default app.

    Strictly limited to the user's allowed folders, and refuses to launch
    executables/scripts (see _OPEN_BLOCKED_EXTS).
    """
    target, err = _resolve_allowed_path(args.get("path", ""), roots)
    if err or target is None:
        return {"ok": False, "error": err}
    if not target.exists():
        return {"ok": False, "error": "Tệp hoặc thư mục không tồn tại."}
    if target.is_file() and target.suffix.lower() in _OPEN_BLOCKED_EXTS:
        return {
            "ok": False,
            "error": (
                f"Vì an toàn, không mở trực tiếp tệp chương trình/kịch bản ({target.suffix}). "
                "Chỉ mở tài liệu, ảnh hoặc thư mục."
            ),
        }
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(target))  # type: ignore[attr-defined]  # noqa: S606 (Windows only)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except Exception as exc:
        return {"ok": False, "error": f"Không mở được: {exc}"}
    return {"ok": True, "path": str(target), "kind": "dir" if target.is_dir() else "file"}


def _notify_via_tray(title: str, body: str) -> bool:
    """Raise a notification through the live System Tray icon's balloon.

    This is the reliable Windows path: the balloon rides the already-registered
    Shell_NotifyIcon, so it is not silently swallowed the way a WinRT toast is
    when the 'Windows PowerShell' AppUserModelID isn't registered. Returns False
    (so the caller can fall back) when there is no tray or pystray refuses.
    """
    tray = _ACTIVE_TRAY
    if tray is None:
        return False
    try:
        tray.notify(body or title, title)  # pystray: notify(message, title=None)
        return True
    except Exception:
        return False


async def _desktop_notify(args: dict) -> dict:
    title = str(args.get("title") or "").strip()
    body = str(args.get("body") or "").strip()
    if not title:
        return {"ok": False, "error": "Thiếu title"}
    ok = False
    if sys.platform == "darwin":
        esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
        p = await asyncio.create_subprocess_exec("osascript", "-e", f'display notification "{esc(body)}" with title "{esc(title)}"')
        ok = (await p.wait()) == 0
    elif sys.platform.startswith("linux") and shutil.which("notify-send"):
        p = await asyncio.create_subprocess_exec("notify-send", title, body)
        ok = (await p.wait()) == 0
    elif sys.platform in ("win32", "cygwin"):
        # Prefer the tray balloon (reliable); only fall back to a WinRT toast,
        # which can be dropped silently even though PowerShell still exits 0.
        ok = _notify_via_tray(title, body)
        if not ok:
            ps = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
            if ps:
                env = {**os.environ, "TEMPO_NOTIFY_TITLE": title[:200], "TEMPO_NOTIFY_BODY": body[:500]}
                p = await asyncio.create_subprocess_exec(ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", WINDOWS_PS, env=env)
                ok = (await asyncio.wait_for(p.wait(), timeout=8.0)) == 0
    if not ok:
        print(f"[Tempo] {title}: {body}", file=sys.stderr, flush=True)
        return {"ok": True, "fallback_printed": True}
    return {"ok": True}


TOOLS_SPEC = [
    {
        "name": "desktop_notify",
        "description": "Hiển thị thông báo đẩy trực tiếp trên màn hình máy tính cá nhân của bạn.",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "read_file",
        "description": "Đọc tệp văn bản, tài liệu (.docx, .xlsx, .pptx, .pdf) hoặc hình ảnh (.png, .jpg, .webp) trong các thư mục cho phép trên máy cá nhân (Server tự trích xuất nội dung/OCR).",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "max_bytes": {"type": "integer", "default": 65536}},
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Lưu tệp văn bản hoặc tệp tài liệu nhị phân (base64) vào thư mục cho phép trên máy cá nhân.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
                "encoding": {"type": "string", "description": "Đặt 'base64' kèm content_b64 khi ghi tệp nhị phân"},
                "content_b64": {"type": "string"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_dir",
        "description": "Liệt kê danh sách tệp trong thư mục cho phép trên máy cá nhân (bỏ trống path để xem thư mục mặc định).",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "pattern": {"type": "string", "default": "*"}},
        },
    },
    {
        "name": "search_files",
        "description": "Tìm kiếm nhanh tệp xuyên qua tất cả thư mục con được phép trên máy cá nhân theo tên hoặc đuôi tệp (.pdf, .docx, .xlsx...), sắp xếp từ mới nhất.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Từ khoá trong tên tệp (bỏ trống để lọc theo đuôi hoặc lấy tệp mới nhất)"},
                "extensions": {"type": "array", "items": {"type": "string"}, "description": "Danh sách đuôi tệp tuỳ chọn, VD: ['.pdf', '.docx', '.xlsx']"},
                "path": {"type": "string", "description": "Thư mục con cần tìm (bỏ trống để tìm trên toàn bộ thư mục cho phép)"},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "move_file",
        "description": "Di chuyển hoặc đổi tên tệp để sắp xếp gọn thư mục trên máy cá nhân (chỉ hoạt động bên trong thư mục cho phép, không xoá tệp).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "src": {"type": "string", "description": "Đường dẫn tệp hiện tại"},
                "dst": {"type": "string", "description": "Đường dẫn mới hoặc thư mục đích"},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["src", "dst"],
        },
    },
    {
        "name": "clipboard_read",
        "description": "Đọc đoạn văn bản người dùng vừa copy trong Clipboard máy tính cá nhân (để dịch, tóm tắt, viết lại...).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "clipboard_write",
        "description": "Chép nhanh văn bản kết quả vào Clipboard máy tính cá nhân để người dùng chỉ việc Ctrl+V dán.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "open_url",
        "description": "Mở một đường dẫn trang web (https://...) trên trình duyệt mặc định của máy tính cá nhân.",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "open_file",
        "description": (
            "Mở một tệp (tài liệu, ảnh...) hoặc thư mục đã có trên máy tính cá nhân bằng ứng dụng mặc định "
            "(Word, Excel, trình xem ảnh, File Explorer...). Chỉ mở được tệp/thư mục nằm trong thư mục cho "
            "phép; không mở tệp chương trình/kịch bản (.exe, .bat, .ps1...). Dùng khi người dùng muốn 'mở', "
            "'xem' hoặc 'bật' một tệp đã có sẵn trên máy họ."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp hoặc thư mục cần mở trên máy cá nhân"},
            },
            "required": ["path"],
        },
    },
]


async def dispatch_tool_call(tname: str, targs: dict, roots: list[Path]) -> dict:
    if tname == "desktop_notify":
        return await _desktop_notify(targs)
    if tname == "read_file":
        return _read_file(targs, roots)
    if tname == "write_file":
        return _write_file(targs, roots)
    if tname == "list_dir":
        return _list_dir(targs, roots)
    if tname == "search_files":
        return _search_files(targs, roots)
    if tname == "move_file":
        return _move_file(targs, roots)
    if tname == "clipboard_read":
        return await asyncio.to_thread(_clipboard_read)
    if tname == "clipboard_write":
        return await asyncio.to_thread(_clipboard_write, targs)
    if tname == "open_url":
        return await asyncio.to_thread(_open_url, targs)
    if tname == "open_file":
        return await asyncio.to_thread(_open_file, targs, roots)
    return {"ok": False, "error": f"Tool không hỗ trợ: {tname}"}


async def do_pair(server: str, code: str, on_log=None) -> int:
    def _emit(msg: str) -> None:
        print(msg, flush=True)
        if on_log:
            on_log(msg)

    clean_code = normalize_pair_code(code)
    async with websockets.connect(_ws_url(server), max_size=MAX_WS_FRAME_BYTES, **_ws_headers(code=clean_code)) as ws:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if msg.get("method") != "auth/ok":
            reason = (msg.get("params") or {}).get("reason", msg)
            _emit(f"✗ Ghép máy thất bại: {reason}")
            return 1
        params = msg.get("params") or {}
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {
            "platform": sys.platform, "hostname": socket.gethostname(), "python": platform.python_version(),
        }}))
        await asyncio.sleep(0.05)
        old = _load_cfg()
        old["server"] = server.strip()
        old["token"] = params["token"]
        old.setdefault("allow_dirs", [str(DEFAULT_ALLOW_DIR)])
        _save_cfg(old)
        _emit(f"✓ Đã ghép máy '{params.get('machine_name')}' thành công!")
        return 0


async def do_run(extra_dirs: list[str] | None = None, stop_event: asyncio.Event | None = None, on_status=None, on_log=None) -> int:
    def _emit(msg: str) -> None:
        print(msg, flush=True)
        if on_log:
            on_log(msg)

    cfg = _load_cfg()
    if not cfg.get("server") or not cfg.get("token"):
        _emit("✗ Chưa ghép máy. Hãy nhập Mã ghép nối 6 chữ số trước.")
        if on_status:
            on_status("unpaired")
        return 1
    raw_dirs = list(extra_dirs or cfg.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)])
    roots = [Path(d).expanduser().resolve() for d in raw_dirs if str(d).strip()]
    if not roots:
        roots = [DEFAULT_ALLOW_DIR.expanduser().resolve()]
    for r in roots:
        if r == DEFAULT_ALLOW_DIR.expanduser().resolve():
            r.mkdir(parents=True, exist_ok=True)
    delay = 2.0
    _emit(f"→ Đang kết nối tới {cfg['server']} | Thư mục cho phép ({len(roots)}): {', '.join(str(r) for r in roots)}")
    while not (stop_event and stop_event.is_set()):
        try:
            if on_status:
                on_status("connecting")
            async with websockets.connect(_ws_url(cfg["server"]), max_size=MAX_WS_FRAME_BYTES, ping_interval=20, **_ws_headers(token=cfg["token"])) as ws:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if first.get("method") == "auth/failed":
                    _emit("✗ Mã kết nối hết hiệu lực hoặc máy đã bị tắt trên Tempo.")
                    if on_status:
                        on_status("auth_failed")
                    return 1
                delay = 2.0
                await ws.send(json.dumps({"jsonrpc": "2.0", "method": "client/hello", "params": {
                    "platform": sys.platform, "hostname": socket.gethostname(), "python": platform.python_version(),
                }}))
                if on_status:
                    on_status("online")
                _emit("✓ Đã trực tuyến! Sẵn sàng nhận thông báo & hỗ trợ tệp trên máy bạn.")
                while not (stop_event and stop_event.is_set()):
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=1.5)
                    except asyncio.TimeoutError:
                        continue
                    msg = json.loads(raw)
                    mid, method = msg.get("id"), msg.get("method")
                    if mid is None:
                        continue
                    if method == "initialize":
                        res = {"protocolVersion": "tempo-mcp/0.1", "capabilities": {"tools": {}}}
                    elif method == "tools/list":
                        res = {"tools": TOOLS_SPEC}
                    elif method == "tools/call":
                        p = msg.get("params") or {}
                        tname, targs = str(p.get("name") or ""), (p.get("arguments") or {})
                        _emit(f"⚡ Trợ lý thực hiện: {tname}")
                        # Reload live allow_dirs so GUI folder edits apply immediately without reconnect
                        live_dirs = _load_cfg().get("allow_dirs") or raw_dirs
                        live_roots = [Path(d).expanduser().resolve() for d in live_dirs if str(d).strip()] or roots
                        res = await dispatch_tool_call(tname, targs, live_roots)
                    else:
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Unknown"}}))
                        continue
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}))
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            if stop_event and stop_event.is_set():
                break
            if on_status:
                on_status("reconnecting")
            status = _ws_handshake_status(exc)
            if status in (404, 403, 410):
                # Server reachable but the path/tunnel is wrong — classically the
                # address changed (e.g. ngrok hands out a new URL after a
                # restart). Point the user at "Đổi máy chủ" instead of looping.
                _emit(
                    f"✗ Máy chủ trả HTTP {status} tại địa chỉ này — rất có thể ĐỊA CHỈ MÁY CHỦ ĐÃ ĐỔI "
                    f"(ví dụ ngrok cấp URL mới sau khi khởi động lại máy chủ). Hãy bấm “Đổi máy chủ”, "
                    f"dán địa chỉ mới hiển thị ở trang “Máy tính cá nhân”, rồi Ghép & Kết nối lại. "
                    f"(Vẫn tự thử lại sau {delay:.0f}s phòng khi địa chỉ này sống lại.)"
                )
            else:
                _emit(f"! Tạm mất kết nối ({exc}), tự thử lại sau {delay:.0f}s...")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
    return 0


def _ws_handshake_status(exc) -> "int | None":
    """Best-effort HTTP status from a failed WebSocket handshake.

    `websockets` raises InvalidStatus (>=12) / InvalidStatusCode (<12) on a
    non-101 response; pull the code out however this version exposes it.
    """
    for attr in ("status_code", "code"):
        v = getattr(exc, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(exc, "response", None)
    v = getattr(resp, "status_code", None)
    if isinstance(v, int):
        return v
    import re as _re
    m = _re.search(r"HTTP (\d{3})", str(exc))
    return int(m.group(1)) if m else None


def _launch_command_parts() -> list[str]:
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve()), "gui"]
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else Path(sys.executable))
    return [exe, str(Path(__file__).resolve()), "gui"]


def _set_autostart(enabled: bool) -> bool:
    parts = _launch_command_parts()
    try:
        if sys.platform in ("win32", "cygwin"):
            # Clean up any legacy Startup .bat file so no CMD window ever flashes on login
            appdata = os.environ.get("APPDATA")
            if appdata:
                legacy_bat = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "TempoCompanion.bat"
                if legacy_bat.exists():
                    try:
                        legacy_bat.unlink()
                    except Exception:
                        pass
            import winreg  # type: ignore[import-not-found]
            quoted = " ".join(f'"{p}"' for p in parts)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as rk:
                if enabled:
                    winreg.SetValueEx(rk, "TempoCompanion", 0, winreg.REG_SZ, quoted)
                else:
                    try:
                        winreg.DeleteValue(rk, "TempoCompanion")
                    except FileNotFoundError:
                        pass
            return True
        if sys.platform == "darwin":
            plist = Path.home() / "Library" / "LaunchAgents" / "com.tempo.companion.plist"
            if enabled:
                plist.parent.mkdir(parents=True, exist_ok=True)
                args_xml = "".join(f"<string>{p}</string>" for p in parts)
                plist.write_text(
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
                    '<plist version="1.0"><dict><key>Label</key><string>com.tempo.companion</string>'
                    f'<key>ProgramArguments</key><array>{args_xml}</array>'
                    '<key>RunAtLoad</key><true/></dict></plist>',
                    encoding="utf-8",
                )
            elif plist.exists():
                plist.unlink()
            return True
        desktop = Path.home() / ".config" / "autostart" / "tempo-companion.desktop"
        if enabled:
            desktop.parent.mkdir(parents=True, exist_ok=True)
            exec_line = " ".join(f'"{p}"' for p in parts)
            desktop.write_text(
                f"[Desktop Entry]\nType=Application\nName=Tempo Companion\nExec={exec_line}\nX-GNOME-Autostart-enabled=true\n",
                encoding="utf-8",
            )
        elif desktop.exists():
            desktop.unlink()
        return True
    except Exception:
        return False


def register_uri_scheme() -> bool:
    """Register `tempo://` custom protocol handler in user space (no admin needed on Windows/Linux)."""
    parts = _launch_command_parts()
    try:
        if sys.platform in ("win32", "cygwin"):
            import winreg  # type: ignore[import-not-found]
            cmd_str = " ".join(f'"{p}"' for p in parts[:-1]) + ' "%1"'
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\tempo") as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:Tempo Companion Protocol")
                winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\tempo\shell\open\command") as ck:
                winreg.SetValueEx(ck, "", 0, winreg.REG_SZ, cmd_str)
            return True
        if sys.platform.startswith("linux"):
            apps_dir = Path.home() / ".local" / "share" / "applications"
            apps_dir.mkdir(parents=True, exist_ok=True)
            dfile = apps_dir / "tempo-companion-url.desktop"
            exec_base = " ".join(f'"{p}"' for p in parts[:-1])
            dfile.write_text(
                f"[Desktop Entry]\nType=Application\nName=Tempo Companion\nExec={exec_base} %u\n"
                "StartupNotify=false\nMimeType=x-scheme-handler/tempo;\nNoDisplay=true\n",
                encoding="utf-8",
            )
            if shutil.which("xdg-mime"):
                subprocess.run(["xdg-mime", "default", dfile.name, "x-scheme-handler/tempo"], check=False, timeout=4)
            return True
    except Exception:
        return False
    return False


def _create_tray_icon(on_show, on_quit):
    """Start a cross-platform System Tray icon if `pystray` + `Pillow` are installed."""
    try:
        import pystray  # type: ignore[import-not-found]
        from PIL import Image, ImageDraw  # type: ignore[import-not-found]
    except Exception:
        return None

    img = Image.new("RGBA", (64, 64), (4, 120, 87, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse((8, 8, 56, 56), fill=(16, 185, 129, 255))
    draw.rectangle((28, 18, 36, 46), fill=(255, 255, 255, 255))
    draw.rectangle((18, 26, 24, 38), fill=(255, 255, 255, 255))
    draw.rectangle((40, 24, 46, 40), fill=(255, 255, 255, 255))

    menu = pystray.Menu(
        pystray.MenuItem("Mở cửa sổ Tempo Companion", lambda icon, item: on_show(), default=True),
        pystray.MenuItem("Thoát hẳn Tempo Companion", lambda icon, item: on_quit()),
    )
    icon = pystray.Icon("tempo_companion", img, "Tempo Companion — Kết nối Máy tính cá nhân", menu)
    global _ACTIVE_TRAY
    _ACTIVE_TRAY = icon
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


def run_gui(initial_server: str = "", initial_code: str = "") -> int:
    embedded_srv = _clean_placeholder(DEFAULT_SERVER)
    embedded_code = _clean_placeholder(DEFAULT_PAIR_CODE)
    eff_server = (initial_server or "").strip() or embedded_srv
    eff_code = normalize_pair_code((initial_code or "").strip() or embedded_code)

    try:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            raise RuntimeError("No GUI display")
        import tkinter as tk
        from tkinter import filedialog, messagebox
    except Exception:
        cfg = _load_cfg()
        srv = eff_server or cfg.get("server") or ""
        if eff_code and srv:
            rc = asyncio.run(do_pair(srv, eff_code))
            if rc != 0:
                return rc
        return asyncio.run(do_run())

    # Register `tempo://` protocol silently on startup so 1-click Web pairing works thereafter
    register_uri_scheme()

    cfg = _load_cfg()
    default_srv = eff_server or cfg.get("server") or ""
    allow_dirs: list[str] = list(cfg.get("allow_dirs") or [str(DEFAULT_ALLOW_DIR)])

    root = tk.Tk()
    root.title("Tempo Companion — Kết nối Máy tính cá nhân")
    root.geometry("560x550")
    root.configure(padx=16, pady=14)

    status_var = tk.StringVar(value="⚪ Chưa kết nối — Nhập mã 6 chữ số hiển thị trên Web")
    server_var = tk.StringVar(value=default_srv)
    code_var = tk.StringVar(value=eff_code)
    autostart_var = tk.BooleanVar(value=bool(cfg.get("autostart", False)))
    is_online = {"flag": False}

    tk.Label(root, text="Tempo Companion", font=("Segoe UI", 14, "bold")).pack(anchor="w")
    status_lbl = tk.Label(root, textvariable=status_var, font=("Segoe UI", 10, "bold"), fg="#047857")
    status_lbl.pack(anchor="w", pady=(2, 10))

    pair_box = tk.LabelFrame(root, text=" Ghép nối nhanh bằng Mã 6 chữ số (như đăng nhập Zalo / TV) ", padx=10, pady=8)
    pair_box.pack(fill="x")

    code_row = tk.Frame(pair_box)
    code_row.pack(fill="x")
    tk.Label(code_row, text="Mã ghép 6 chữ số:", font=("Segoe UI", 10, "bold")).pack(side="left")
    tk.Entry(code_row, textvariable=code_var, width=14, justify="center", font=("Consolas", 14, "bold")).pack(side="left", padx=(10, 8))
    tk.Label(code_row, text="(VD: 482-915)", fg="#71717a", font=("Segoe UI", 9)).pack(side="left")

    srv_frame = tk.Frame(pair_box)
    tk.Label(srv_frame, text="Trang web Tempo:").pack(side="left")
    tk.Entry(srv_frame, textvariable=server_var, width=38).pack(side="left", padx=(8, 0), fill="x", expand=True)

    if not default_srv:
        srv_frame.pack(fill="x", pady=(6, 0))
    else:
        srv_hint_row = tk.Frame(pair_box)
        srv_hint_row.pack(fill="x", pady=(4, 0))
        tk.Label(srv_hint_row, text=f"Máy chủ: {default_srv}", fg="#71717a", font=("Segoe UI", 8)).pack(side="left")
        tk.Button(
            srv_hint_row,
            text="Đổi máy chủ",
            font=("Segoe UI", 8),
            relief="flat",
            fg="#047857",
            command=lambda: (srv_hint_row.pack_forget(), srv_frame.pack(fill="x", pady=(6, 0))),
        ).pack(side="right")

    # Multi-folder graphical allowlist section
    dir_sec = tk.LabelFrame(root, text=" Các thư mục cho phép Trợ lý AI hỗ trợ (An toàn, tự chặn tệp mật) ", padx=8, pady=6)
    dir_sec.pack(fill="x", pady=(10, 6))

    dir_listbox = tk.Listbox(dir_sec, height=4, font=("Segoe UI", 9))
    dir_listbox.pack(fill="x", pady=(0, 6))
    for d in allow_dirs:
        dir_listbox.insert("end", d)

    def _current_dirs() -> list[str]:
        items = [dir_listbox.get(i) for i in range(dir_listbox.size())]
        return items or [str(DEFAULT_ALLOW_DIR)]

    def _persist_dirs() -> None:
        cur = _load_cfg()
        cur["allow_dirs"] = _current_dirs()
        if server_var.get().strip():
            cur.setdefault("server", server_var.get().strip())
        _save_cfg(cur)

    def _add_dir_path(chosen: str) -> None:
        clean = str(Path(chosen).expanduser().resolve())
        existing = _current_dirs()
        if clean not in existing:
            dir_listbox.insert("end", clean)
            _persist_dirs()

    def _pick_folder() -> None:
        init_dir = (_current_dirs()[0] if _current_dirs() else str(Path.home()))
        chosen = filedialog.askdirectory(initialdir=init_dir)
        if chosen:
            _add_dir_path(chosen)

    def _remove_selected_folder() -> None:
        sel = dir_listbox.curselection()
        if not sel:
            return
        if dir_listbox.size() <= 1:
            messagebox.showinfo("Giữ tối thiểu 1 thư mục", "Cần giữ lại ít nhất 1 thư mục cho phép.")
            return
        dir_listbox.delete(sel[0])
        _persist_dirs()

    dir_btns = tk.Frame(dir_sec)
    dir_btns.pack(fill="x")
    tk.Button(dir_btns, text="+ Chọn thư mục...", command=_pick_folder).pack(side="left")
    tk.Button(dir_btns, text="+ Tải xuống", command=lambda: _add_dir_path(str(Path.home() / "Downloads"))).pack(side="left", padx=4)
    tk.Button(dir_btns, text="+ Tài liệu", command=lambda: _add_dir_path(str(Path.home() / "Documents"))).pack(side="left", padx=(0, 4))
    tk.Button(dir_btns, text="+ Desktop", command=lambda: _add_dir_path(str(Path.home() / "Desktop"))).pack(side="left")
    tk.Button(dir_btns, text="Bỏ mục chọn", command=_remove_selected_folder).pack(side="right")

    def _toggle_autostart() -> None:
        ok = _set_autostart(autostart_var.get())
        cur = _load_cfg()
        cur["autostart"] = bool(autostart_var.get() and ok)
        _save_cfg(cur)

    tk.Checkbutton(root, text="Tự động mở kết nối ngầm ở khay hệ thống khi bật máy", variable=autostart_var, command=_toggle_autostart).pack(anchor="w", pady=(4, 4))

    log_box = tk.Text(root, height=6, state="disabled", font=("Consolas", 9), bg="#f4f4f5")
    log_box.pack(fill="both", expand=True, pady=(2, 10))

    worker_state: dict = {"loop": None, "stop": None, "thread": None, "tray": None}

    def _append_log(line: str) -> None:
        def _ui() -> None:
            log_box.configure(state="normal")
            log_box.insert("end", line + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(0, _ui)

    def _update_status(st: str) -> None:
        is_online["flag"] = (st == "online")
        mapping = {
            "online": ("🟢 Đang trực tuyến — Trợ lý Tempo đã sẵn sàng!", "#047857"),
            "connecting": ("🟡 Đang kết nối tới máy chủ Tempo...", "#b45309"),
            "reconnecting": ("🟡 Mất mạng tạm thời — đang tự kết nối lại...", "#b45309"),
            "auth_failed": ("🔴 Mã ghép 6 số hết hạn — hãy lấy mã 6 số mới trên trang web", "#be123c"),
            "unpaired": ("⚪ Chưa ghép nối — nhập mã 6 chữ số rồi bấm Kết nối", "#52525b"),
        }
        txt, col = mapping.get(st, ("⚪ Đã dừng", "#52525b"))
        root.after(0, lambda: (status_var.set(txt), status_lbl.configure(fg=col)))

    def _stop_worker() -> None:
        lp, st = worker_state.get("loop"), worker_state.get("stop")
        if lp and st and not lp.is_closed():
            lp.call_soon_threadsafe(st.set)

    def _start_connect() -> None:
        srv = server_var.get().strip()
        code = normalize_pair_code(code_var.get())
        folders = _current_dirs()
        if not srv:
            srv_frame.pack(fill="x", pady=(6, 0))
            messagebox.showwarning("Nhập địa chỉ Tempo", "Vui lòng nhập địa chỉ trang web Tempo của bạn (hoặc bấm nút Tự động ghép nối trên trang web Tempo).")
            return
        _stop_worker()

        def _bg() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_ev = asyncio.Event()
            worker_state["loop"] = loop
            worker_state["stop"] = stop_ev
            try:
                cur = _load_cfg()
                if code:
                    rc = loop.run_until_complete(do_pair(srv, code, on_log=_append_log))
                    if rc == 0:
                        root.after(0, lambda: code_var.set(""))
                    elif not cur.get("token"):
                        _update_status("auth_failed")
                        return
                cur = _load_cfg()
                cur["server"] = srv
                cur["allow_dirs"] = folders
                if cur.get("token"):
                    _save_cfg(cur)
                loop.run_until_complete(do_run(folders, stop_event=stop_ev, on_status=_update_status, on_log=_append_log))
            finally:
                loop.close()

        t = threading.Thread(target=_bg, daemon=True)
        worker_state["thread"] = t
        t.start()

    def _restore_window() -> None:
        root.after(0, lambda: (root.deiconify(), root.lift(), root.focus_force()))

    def _quit_completely() -> None:
        _stop_worker()
        tray = worker_state.get("tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        root.after(0, root.destroy)

    worker_state["tray"] = _create_tray_icon(on_show=_restore_window, on_quit=_quit_completely)

    def _hide_background() -> None:
        if worker_state.get("tray") is not None:
            root.withdraw()
            _append_log("→ Đã ẩn xuống khay hệ thống (System Tray) góc màn hình.")
        else:
            root.iconify()

    def _on_window_close() -> None:
        if worker_state.get("tray") is not None:
            root.withdraw()
            return
        if is_online["flag"]:
            keep = messagebox.askyesnocancel(
                "Giữ kết nối chạy ngầm?",
                "Bạn có muốn thu nhỏ cửa sổ xuống thanh tác vụ để Trợ lý Tempo vẫn tiếp tục kết nối với máy tính không?\n\n"
                "• Chọn Yes: Thu nhỏ & giữ kết nối Online\n"
                "• Chọn No: Ngắt kết nối và thoát hẳn",
            )
            if keep is None:
                return
            if keep:
                root.iconify()
                return
        _quit_completely()

    btn_row = tk.Frame(root)
    btn_row.pack(fill="x")
    tk.Button(btn_row, text="⚡ Ghép & Kết nối ngay", bg="#047857", fg="white", font=("Segoe UI", 10, "bold"), padx=14, pady=5, command=_start_connect).pack(side="left")
    tk.Button(btn_row, text="Tạm ngắt", padx=10, pady=5, command=lambda: (_stop_worker(), _update_status("stopped"))).pack(side="left", padx=6)
    tk.Button(btn_row, text="🗕 Thu gọn chạy ngầm", padx=10, pady=5, command=_hide_background).pack(side="left")
    tk.Button(btn_row, text="Thoát", fg="#be123c", padx=8, pady=5, command=_quit_completely).pack(side="right")

    if (cfg.get("token") and default_srv) or (eff_code and default_srv):
        root.after(250, _start_connect)

    root.protocol("WM_DELETE_WINDOW", _on_window_close)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> None:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        sys.exit(run_gui())
    if len(raw_args) == 1 and raw_args[0].lower().startswith("tempo://"):
        srv, code = parse_deep_link(raw_args[0])
        sys.exit(run_gui(srv, code))

    ap = argparse.ArgumentParser(description="Tempo Local Companion")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_pair = sub.add_parser("pair")
    p_pair.add_argument("--server", "-s", required=True)
    p_pair.add_argument("--code", "-c", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--allow-dir", action="append", help="Thư mục cho phép AI đọc/ghi (mặc định ~/Documents/Tempo)")
    p_gui = sub.add_parser("gui")
    p_gui.add_argument("--server", "-s", default="")
    p_gui.add_argument("--code", "-c", default="")
    p_gui.add_argument("--url", default="", help="Deep link tempo://pair?server=...&code=...")
    args = ap.parse_args(raw_args)
    if args.cmd == "gui":
        if args.url:
            dl_srv, dl_code = parse_deep_link(args.url)
            sys.exit(run_gui(dl_srv or args.server, dl_code or args.code))
        sys.exit(run_gui(args.server, args.code))
    sys.exit(asyncio.run(do_pair(args.server, args.code) if args.cmd == "pair" else do_run(args.allow_dir)))


if __name__ == "__main__":
    main()
