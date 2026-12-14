"""Notification / messaging tools."""
from __future__ import annotations

import logging

from agent.tools import tool

logger = logging.getLogger(__name__)


@tool(
    name="log_message",
    description="Log a message to the server logs. Use for internal notes/debugging.",
    parameters={
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "level": {"type": "string", "enum": ["info", "warning", "error"], "default": "info"},
        },
        "required": ["message"],
    },
)
def log_message(message: str, level: str = "info") -> dict:
    getattr(logger, level, logger.info)(message)
    return {"ok": True}


@tool(
    name="desktop_notify",
    description="Show a desktop notification. Works on Linux (notify-send), macOS (osascript), Windows (powershell).",
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["title", "body"],
    },
)
def desktop_notify(title: str, body: str) -> dict:
    import platform
    import shutil
    import subprocess

    system = platform.system()
    try:
        if system == "Linux" and shutil.which("notify-send"):
            subprocess.run(["notify-send", title, body], check=False, timeout=5)
        elif system == "Darwin":
            script = f'display notification "{body}" with title "{title}"'
            subprocess.run(["osascript", "-e", script], check=False, timeout=5)
        elif system == "Windows":
            ps = (
                f'[System.Reflection.Assembly]::LoadWithPartialName("System.Windows.Forms") | Out-Null;'
                f'$n = New-Object System.Windows.Forms.NotifyIcon;'
                f'$n.Icon = [System.Drawing.SystemIcons]::Information;'
                f'$n.Visible = $true;'
                f'$n.ShowBalloonTip(5000, "{title}", "{body}", "Info");'
            )
            subprocess.run(["powershell", "-Command", ps], check=False, timeout=5)
        else:
            logger.info("[notify] %s: %s", title, body)
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
