"""Chat-style outbound connectors: Telegram, Discord webhook, Slack webhook."""
from __future__ import annotations

import httpx


# ---------- Telegram ----------

def telegram_send(creds: dict, text: str, chat_id: str | None = None,
                  parse_mode: str | None = None) -> dict:
    token = str(creds.get("bot_token") or "").strip()
    if not token:
        return {"ok": False, "error": "Vui lòng nhập Bot Token của Telegram (lấy từ @BotFather)."}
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
    # Exceptions bubble up — the dispatcher translates them into friendly messages.
    token = str(creds.get("bot_token") or "").strip()
    if not token:
        return {"ok": False, "error": "Vui lòng dán Bot Token của Telegram (lấy từ @BotFather) trước khi bấm kiểm tra."}
    r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
    if r.status_code == 200:
        me = r.json().get("result", {})
        return {"ok": True, "info": f"@{me.get('username')} ({me.get('first_name')})"}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def detect_telegram_chat(bot_token: str, send_greeting: bool = True) -> dict:
    """Auto-discover the most recent chat_id from Telegram getUpdates so non-tech
    users never have to hunt for @userinfobot."""
    token = (bot_token or "").strip()
    if not token:
        return {"ok": False, "error": "Vui lòng dán Bot Token trước khi bấm tự tìm Chat ID."}
    try:
        me_r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=12)
        if me_r.status_code != 200:
            return {"ok": False, "error": "Bot Token không hợp lệ — hãy kiểm tra lại mã từ @BotFather."}
        bot_username = (me_r.json().get("result") or {}).get("username", "")

        up_r = httpx.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"limit": 20, "timeout": 1},
            timeout=15,
        )
        if up_r.status_code != 200:
            return {"ok": False, "error": f"Telegram trả về lỗi ({up_r.status_code}). Nếu bot đang cài Webhook ở nơi khác, hãy gỡ Webhook hoặc nhập Chat ID thủ công."}
        updates = (up_r.json().get("result") or [])
        for upd in reversed(updates):
            msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if cid is not None:
                title = (
                    chat.get("title")
                    or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x)
                    or chat.get("username")
                    or str(cid)
                )
                username = chat.get("username")
                label = f"{title} (@{username})" if username else title
                if send_greeting:
                    try:
                        httpx.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": str(cid),
                                "text": "👋 Xin chào! Tempo Agent đã tự động nhận diện thành công khung chat này.",
                            },
                            timeout=10,
                        )
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "chat_id": str(cid),
                    "chat_label": label,
                    "bot_username": bot_username,
                }
        bot_hint = f"@{bot_username}" if bot_username else "Bot của bạn"
        return {
            "ok": False,
            "error": f"Chưa thấy tin nhắn nào gửi tới {bot_hint}. Hãy mở Telegram, bấm Start / nhắn 'Xin chào' cho {bot_hint}, rồi bấm lại nút này nhé!",
            "bot_username": bot_username,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Không kết nối được Telegram: {exc}"}


# ---------- Discord webhook ----------

def discord_send(creds: dict, content: str, username: str | None = None) -> dict:
    from tools.net_guard import validate_webhook_url
    url = str(creds.get("webhook_url") or "").strip()
    err = validate_webhook_url("discord_webhook", url)
    if err:
        return {"ok": False, "error": err}
    payload = {"content": content[:2000]}  # Discord hard limit
    u = username or creds.get("default_username")
    if u:
        payload["username"] = u
    r = httpx.post(url, json=payload, timeout=20, follow_redirects=False)
    if r.status_code in (200, 204):
        return {"ok": True}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def test_discord(creds: dict) -> dict:
    from tools.net_guard import validate_webhook_url
    url = str(creds.get("webhook_url") or "").strip()
    err = validate_webhook_url("discord_webhook", url)
    if err:
        return {"ok": False, "error": err}
    # Discord webhooks accept GET to return their config.
    r = httpx.get(url, timeout=15, follow_redirects=False)
    if r.status_code == 200:
        info = r.json()
        return {"ok": True, "info": f"webhook: {info.get('name','?')} in #{info.get('channel_id','?')}"}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


# ---------- Slack webhook ----------

def slack_send(creds: dict, text: str) -> dict:
    from tools.net_guard import validate_webhook_url
    url = str(creds.get("webhook_url") or "").strip()
    err = validate_webhook_url("slack_webhook", url)
    if err:
        return {"ok": False, "error": err}
    r = httpx.post(url, json={"text": text}, timeout=20, follow_redirects=False)
    if r.status_code == 200 and r.text.strip() == "ok":
        return {"ok": True}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}


def test_slack(creds: dict) -> dict:
    from tools.net_guard import validate_webhook_url
    url = str(creds.get("webhook_url") or "").strip()
    err = validate_webhook_url("slack_webhook", url)
    if err:
        return {"ok": False, "error": err}
    # Only a real POST tells us if the webhook is live; we send a tiny ping.
    r = httpx.post(url, json={"text": "Tempo connection test"}, timeout=15, follow_redirects=False)
    if r.status_code == 200 and r.text.strip() == "ok":
        return {"ok": True, "info": "Đã gửi 'Tempo connection test' vào channel"}
    return {"ok": False, "status": r.status_code, "error": r.text[:300]}
