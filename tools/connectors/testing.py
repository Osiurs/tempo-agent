"""Dispatch test_connection by type."""
from __future__ import annotations

from tools.connectors import mail, messaging, notion, github


_TESTS = {
    "imap":            mail.test_imap,
    "smtp":            mail.test_smtp,
    "telegram":        messaging.test_telegram,
    "discord_webhook": messaging.test_discord,
    "slack_webhook":   messaging.test_slack,
    "notion":          notion.test_notion,
    "github":          github.test_github,
}


def test(ctype: str, creds: dict) -> dict:
    fn = _TESTS.get(ctype)
    if fn is None:
        return {"ok": False, "error": f"Không hỗ trợ test cho type '{ctype}'"}
    try:
        return fn(creds)
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
