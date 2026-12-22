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


_WINDOWS_TOAST_PS = (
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
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show($toast);"
    "exit 0"
    "}catch{"
    "Add-Type -AssemblyName System.Windows.Forms;"
    "Add-Type -AssemblyName System.Drawing;"
    "$n=New-Object System.Windows.Forms.NotifyIcon;"
    "$n.Icon=[System.Drawing.SystemIcons]::Information;"
    "$n.Visible=$true;"
    "$n.BalloonTipTitle=$t;"
    "$n.BalloonTipText=if($b){$b}else{$t};"
    "$n.ShowBalloonTip(5000);"
    "Start-Sleep -Milliseconds 1200;"
    "$n.Dispose();"
    "exit 0"
    "}"
)


def _notify_via_tray(title: str, body: str) -> bool:
    """Reliable Windows path: use the live System Tray icon's balloon
    (Shell_NotifyIcon) instead of a WinRT toast, which is dropped silently when
    the 'Windows PowerShell' AppUserModelID isn't registered. Returns False when
    no tray is active (e.g. headless) so the caller falls back."""
    try:
        from .. import companion  # lazy: avoids an import cycle with the tools package
        tray = getattr(companion, "_ACTIVE_TRAY", None)
        if tray is None:
            return False
        tray.notify(body or title, title)  # pystray: notify(message, title=None)
        return True
    except Exception:
        return False


async def _notify_windows(title: str, body: str) -> bool:
    import os
    ps_bin = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return False
    env = {
        **os.environ,
        "TEMPO_NOTIFY_TITLE": title[:200],
        "TEMPO_NOTIFY_BODY": body[:500],
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            ps_bin,
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            _WINDOWS_TOAST_PS,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        code = await asyncio.wait_for(proc.wait(), timeout=8.0)
        return code == 0
    except Exception:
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
        # Tray balloon first (reliable), WinRT toast only as a fallback.
        ok = _notify_via_tray(title, body) or await _notify_windows(title, body)

    if not ok:
        # Best-effort fallback: dump to stderr so the user still sees it in the terminal.
        print(f"[tempo-local] {title}: {body}", file=sys.stderr, flush=True)
        return {"ok": True, "fallback_printed": True}
    return {"ok": True}
