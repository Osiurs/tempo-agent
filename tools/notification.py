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
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show($toast);exit 0"
    "}catch{"
    "Add-Type -AssemblyName System.Windows.Forms;Add-Type -AssemblyName System.Drawing;"
    "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
    "$n.Visible=$true;$n.BalloonTipTitle=$t;$n.BalloonTipText=if($b){$b}else{$t};"
    "$n.ShowBalloonTip(5000);Start-Sleep -Milliseconds 1200;$n.Dispose();exit 0}"
)


@tool(
    name="desktop_notify",
    description="Hiện thông báo trên desktop (tự động gửi về máy tính cá nhân đã ghép nối + Trung tâm thông báo Web).",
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

    # 1. Always push to Tempo's Web/PWA notification center so Browser/Mobile users see it!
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

    # 2. Forward directly to any paired personal computers currently Online via /ws/mcp!
    remote_machines = 0
    try:
        from agent import mcp_bridge
        remote_machines = mcp_bridge.push_desktop_notify(safe_title or "Thông báo từ Tempo", safe_body)
    except Exception:
        remote_machines = 0

    if remote_machines > 0:
        return {"ok": True, "in_app": in_app_saved, "os_desktop": False, "remote_machines": remote_machines}

    # 3. Fallback when running Tempo locally on the user's own computer (0 remote paired PCs online)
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
            ps_bin = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
            if ps_bin:
                env = {
                    **os.environ,
                    "TEMPO_NOTIFY_TITLE": safe_title,
                    "TEMPO_NOTIFY_BODY": safe_body,
                }
                subprocess.run(
                    [ps_bin, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _WINDOWS_TOAST_PS],
                    env=env,
                    check=False,
                    timeout=8,
                )
                os_sent = True
        else:
            logger.info("[notify] %s: %s", safe_title, safe_body)
        return {"ok": True, "in_app": in_app_saved, "os_desktop": os_sent, "remote_machines": 0}
    except Exception as exc:  # noqa: BLE001
        if in_app_saved:
            return {"ok": True, "in_app": True, "os_desktop": False, "remote_machines": 0}
        return {"ok": False, "error": str(exc)}
