"""Notification / messaging tools."""
from __future__ import annotations

import logging

from agent.tools import tool

logger = logging.getLogger(__name__)


@tool(
    name="log_message",
    description="Ghi một dòng thông báo vào log của server. Dùng cho ghi chú/debug nội bộ.",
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


def _escape_applescript(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


@tool(
    name="desktop_notify",
    description="Hiện thông báo trên desktop. Chạy được trên Linux (notify-send), macOS (osascript), Windows (powershell).",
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
    import os
    import platform
    import shutil
    import subprocess

    safe_title = str(title or "")[:200]
    safe_body = str(body or "")[:500]

    # Always push to Tempo's Web/PWA notification center so Docker/Cloud/Mobile users see it!
    in_app_saved = False
    try:
        from core import db
        from agent.context import current_activity_id
        aid = current_activity_id.get()
        db.create_notification(
            title=safe_title or "Thông báo từ Tempo",
            body=safe_body,
            level="info",
            source="agent",
            activity_id=aid if aid and aid > 0 else None,
        )
        in_app_saved = True
    except Exception:
        pass

    system = platform.system()
    os_sent = False
    try:
        if system == "Linux" and shutil.which("notify-send"):
            subprocess.run(["notify-send", safe_title, safe_body], check=False, timeout=5)
            os_sent = True
        elif system == "Darwin":
            script = (
                f'display notification "{_escape_applescript(safe_body)}" '
                f'with title "{_escape_applescript(safe_title)}"'
            )
            subprocess.run(["osascript", "-e", script], check=False, timeout=5)
            os_sent = True
        elif system == "Windows":
            env = {
                **os.environ,
                "TEMPO_NOTIFY_TITLE": safe_title,
                "TEMPO_NOTIFY_BODY": safe_body,
            }
            ps = (
                '[System.Reflection.Assembly]::LoadWithPartialName("System.Windows.Forms") | Out-Null;'
                '$n = New-Object System.Windows.Forms.NotifyIcon;'
                '$n.Icon = [System.Drawing.SystemIcons]::Information;'
                '$n.Visible = $true;'
                '$n.ShowBalloonTip(5000, $env:TEMPO_NOTIFY_TITLE, $env:TEMPO_NOTIFY_BODY, "Info");'
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, check=False, timeout=5)
            os_sent = True
        else:
            logger.info("[notify] %s: %s", safe_title, safe_body)
        return {"ok": True, "in_app": in_app_saved, "os_desktop": os_sent}
    except Exception as exc:  # noqa: BLE001
        if in_app_saved:
            return {"ok": True, "in_app": True, "os_desktop": False}
        return {"ok": False, "error": str(exc)}
