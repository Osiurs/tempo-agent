"""Chat-style outbound connectors: Telegram, Discord webhook, Slack webhook."""
from __future__ import annotations

import httpx


# ---------- Telegram ----------

def telegram_send(creds: dict, text: str, chat_id: str | None = None,
                  parse_mode: str | None = None) -> dict:
    token = creds["bot_token"]
    cid = chat_id or creds.get("default_chat_id")
    if not cid:
        return {"ok": False, "error": "Thiếu chat_id (và không có default_chat_id)"}
    payload: dict = {"chat_id": cid, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    r = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                   json=payload, timeout=20)
    if r.status_code == 200:
        return {"ok": True, "message_id": r.json().get("result", {}).get("message_id")}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def test_telegram(creds: dict) -> dict:
    token = creds["bot_token"]
    try:
        r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
        if r.status_code == 200:
            me = r.json().get("result", {})
            return {"ok": True, "info": f"@{me.get('username')} ({me.get('first_name')})"}
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


# ---------- Discord webhook ----------

def discord_send(creds: dict, content: str, username: str | None = None) -> dict:
    payload = {"content": content[:2000]}  # Discord hard limit
    u = username or creds.get("default_username")
    if u:
        payload["username"] = u
    r = httpx.post(creds["webhook_url"], json=payload, timeout=20)
    if r.status_code in (200, 204):
        return {"ok": True}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def test_discord(creds: dict) -> dict:
    # Discord webhooks accept GET to return their config
    try:
        r = httpx.get(creds["webhook_url"], timeout=15)
        if r.status_code == 200:
            info = r.json()
            return {"ok": True, "info": f"webhook: {info.get('name','?')} in #{info.get('channel_id','?')}"}
        return {"ok": False, "status": r.status_code}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


# ---------- Slack webhook ----------

def slack_send(creds: dict, text: str) -> dict:
    r = httpx.post(creds["webhook_url"], json={"text": text}, timeout=20)
    if r.status_code == 200 and r.text.strip() == "ok":
        return {"ok": True}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def test_slack(creds: dict) -> dict:
    # Only a real POST tells us if the webhook is live; we send a tiny ping.
    try:
        r = httpx.post(creds["webhook_url"],
                       json={"text": "Tempo connection test"}, timeout=15)
        if r.status_code == 200 and r.text.strip() == "ok":
            return {"ok": True, "info": "Đã gửi 'Tempo connection test' vào channel"}
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
