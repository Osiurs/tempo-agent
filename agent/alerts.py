"""Automatic failure notifications when an activity fails or times out (TB2).

Supports pushing friendly Vietnamese alerts via:
- `auto`    : first enabled connector in order Telegram -> Discord -> Slack -> Email (SMTP),
              falling back to `desktop_notify`
- `telegram`: configured Telegram bot connector
- `discord` : configured Discord webhook connector
- `slack`   : configured Slack webhook connector
- `smtp`    : configured SMTP mail connector
- `desktop` : OS desktop notification (`desktop_notify`)
- `off`     : disabled (default)

Includes a bounded in-memory per-activity cooldown (5 minutes, max 256 keys) so
a misconfigured every-minute cron job never floods the user's phone or RAM.
"""
from __future__ import annotations

import asyncio
import logging
import time
from threading import Lock

from core import connectors as conn_db
from core.config import config

logger = logging.getLogger(__name__)

_ALERT_COOLDOWN_SECONDS = 300.0
_MAX_COOLDOWN_KEYS = 256
_last_alert_at: dict[int, float] = {}
_cooldown_lock = Lock()


def reset_alert_cooldowns() -> None:
    with _cooldown_lock:
        _last_alert_at.clear()


def _should_throttle(activity_id: int) -> bool:
    now = time.monotonic()
    with _cooldown_lock:
        # Evict expired entries if dict grows
        if len(_last_alert_at) >= _MAX_COOLDOWN_KEYS:
            expired = [k for k, ts in _last_alert_at.items() if (now - ts) > _ALERT_COOLDOWN_SECONDS]
            for k in expired:
                _last_alert_at.pop(k, None)
            while len(_last_alert_at) >= _MAX_COOLDOWN_KEYS:
                _last_alert_at.pop(next(iter(_last_alert_at)), None)
        prev = _last_alert_at.get(activity_id)
        if prev is not None and (now - prev) < _ALERT_COOLDOWN_SECONDS:
            return True
        _last_alert_at[activity_id] = now
        return False


def _first_enabled_creds(ctype: str) -> dict | None:
    try:
        rows = conn_db.list_by_type(ctype, enabled_only=True)
        for row in rows:
            creds = row.get("credentials") or {}
            if creds:
                return creds
    except Exception:
        logger.exception("Failed reading connector credentials for %s", ctype)
        return None
    return None


def _deliver_sync(channel: str, title: str, message: str, alert_to: str = "") -> dict:
    from tools.connectors import mail, messaging
    from tools.notification import desktop_notify

    ch = (channel or "off").strip().lower()
    if ch in ("", "off", "none", "false"):
        return {"ok": False, "skipped": True, "reason": "Đang tắt thông báo lỗi"}

    candidates: list[str]
    if ch == "auto":
        candidates = ["telegram", "discord", "slack", "smtp", "desktop"]
    elif ch in ("telegram", "discord", "discord_webhook", "slack", "slack_webhook", "smtp", "desktop"):
        norm_map = {"discord_webhook": "discord", "slack_webhook": "slack"}
        candidates = [norm_map.get(ch, ch)]
    else:
        return {"ok": False, "error": f"Kênh thông báo '{channel}' không hợp lệ."}

    last_err = "Chưa có kênh kết nối phù hợp (hãy thêm Telegram/Discord/Slack/Email ở mục Kết nối)."
    for cand in candidates:
        try:
            if cand == "telegram":
                creds = _first_enabled_creds("telegram")
                if not creds:
                    continue
                res = messaging.telegram_send(creds, text=f"⚠️ {title}\n\n{message}")
                if res.get("ok"):
                    return {"ok": True, "channel": "telegram"}
                last_err = res.get("error") or "Gửi Telegram thất bại"

            elif cand == "discord":
                creds = _first_enabled_creds("discord_webhook")
                if not creds:
                    continue
                res = messaging.discord_send(creds, content=f"⚠️ **{title}**\n{message}")
                if res.get("ok"):
                    return {"ok": True, "channel": "discord"}
                last_err = res.get("error") or "Gửi Discord thất bại"

            elif cand == "slack":
                creds = _first_enabled_creds("slack_webhook")
                if not creds:
                    continue
                res = messaging.slack_send(creds, text=f"⚠️ *{title}*\n{message}")
                if res.get("ok"):
                    return {"ok": True, "channel": "slack"}
                last_err = res.get("error") or "Gửi Slack thất bại"

            elif cand == "smtp":
                creds = _first_enabled_creds("smtp")
                if not creds:
                    continue
                recipient = (alert_to or config.failure_alert_to or creds.get("username") or "").strip()
                if not recipient:
                    last_err = "Thiếu địa chỉ Email nhận thông báo lỗi."
                    continue
                res = mail.smtp_send_mail(creds, to=recipient, subject=f"[Tempo] {title}", body=message)
                if res.get("ok"):
                    return {"ok": True, "channel": "smtp", "to": recipient}
                last_err = res.get("error") or "Gửi Email thất bại"

            elif cand == "desktop":
                res = desktop_notify(title=title, body=message)
                if res.get("ok"):
                    return {"ok": True, "channel": "desktop"}
                last_err = res.get("error") or "Hiện thông báo màn hình thất bại"
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            logger.warning("Failure alert via %s errored: %s", cand, exc)

    return {"ok": False, "error": last_err}


async def send_failure_alert(
    activity_id: int,
    activity_name: str,
    status: str,
    user_error: str,
    *,
    force: bool = False,
    channel_override: str | None = None,
    alert_to_override: str | None = None,
) -> dict:
    """Send an alert for a failed/timed-out activity without blocking the event loop."""
    channel = (channel_override if channel_override is not None else config.failure_alert_channel or "off").strip().lower()
    if channel in ("", "off", "none", "false"):
        return {"ok": False, "skipped": True, "reason": "Đang tắt thông báo lỗi"}

    if not force and _should_throttle(activity_id):
        return {"ok": False, "skipped": True, "reason": "Đang trong thời gian chờ chống lặp (5 phút)"}

    status_vi = "Quá thời gian chạy" if status == "timeout" else "Gặp lỗi khi chạy"
    title = f"Công việc '{activity_name}' bị lỗi"
    clean_err = (user_error or "Không rõ nguyên nhân").strip()[:400]
    body = (
        f"Trạng thái: {status_vi}\n"
        f"Công việc: {activity_name} (#{activity_id})\n"
        f"Chi tiết: {clean_err}"
    )
    alert_to = alert_to_override if alert_to_override is not None else config.failure_alert_to
    try:
        from core import db
        db.create_notification(
            title=title,
            body=clean_err,
            level="error" if status != "budget_exceeded" else "warning",
            source="budget" if status == "budget_exceeded" else "alert",
            activity_id=activity_id if activity_id and activity_id > 0 else None,
        )
    except Exception:
        pass
    try:
        return await asyncio.to_thread(_deliver_sync, channel, title, body, alert_to)
    except Exception as exc:  # noqa: BLE001
        logger.warning("send_failure_alert unexpected error: %s", exc)
        return {"ok": False, "error": str(exc)}
