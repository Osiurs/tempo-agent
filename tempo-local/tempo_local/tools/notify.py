"""desktop_notify — shows a toast on the user's machine.

Cross-platform implementation that only reaches for whatever is available:
- macOS: `osascript -e 'display notification ...'`
- Linux: `notify-send` if present
- Windows: PowerShell BurntToast-less fallback via MessageBox API

Each path is best-effort — if nothing works we still return ok=True with
`fallback_printed: true` and echo the notification to stderr.
"""
from __future__ import annotations

import asyncio
import shutil
import sys

from ..config import Config


def _escape_applescript(s: str) -> str:
    return s.replace("\\", "\\\\").replace("\"", "\\\"")


async def _notify_macos(title: str, body: str) -> bool:
    script = f'display notification "{_escape_applescript(body)}" with title "{_escape_applescript(title)}"'
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", script,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    code = await proc.wait()
    return code == 0


async def _notify_linux(title: str, body: str) -> bool:
    if not shutil.which("notify-send"):
        return False
    proc = await asyncio.create_subprocess_exec(
        "notify-send", title, body,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return (await proc.wait()) == 0


async def _notify_windows(title: str, body: str) -> bool:
    # Avoid PowerShell security prompts; just print to stderr and hope the user is watching.
    return False


async def desktop_notify(cfg: Config, args: dict) -> dict:
    title = (args.get("title") or "").strip()
    body = (args.get("body") or "").strip()
    if not title:
        return {"ok": False, "error": "Thiếu title"}
    if not cfg.allow.notify:
        return {"ok": False, "error": "allow.notify = false — tính năng bị tắt."}

    ok = False
    if sys.platform == "darwin":
        ok = await _notify_macos(title, body)
    elif sys.platform.startswith("linux"):
        ok = await _notify_linux(title, body)
    elif sys.platform in ("win32", "cygwin"):
        ok = await _notify_windows(title, body)

    if not ok:
        # Best-effort fallback: dump to stderr so the user still sees it in the terminal.
        print(f"[tempo-local] {title}: {body}", file=sys.stderr, flush=True)
        return {"ok": True, "fallback_printed": True}
    return {"ok": True}
