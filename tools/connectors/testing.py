"""Dispatch test_connection by type."""
from __future__ import annotations

from agent.errors import translate_http_status, translate_llm_error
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


def _normalize_failure(result: dict) -> dict:
    """Post-process a connector test result so UI gets a friendly `error` + optional `raw`.

    Connector-specific test functions return either `{ok: False, error: <raw body>, status: <code>}`
    for HTTP responses, or `{ok: False, error: <str(exc)>}` for exceptions they caught.
    Translate the first kind via status code; keep the second as-is since those tend to
    already be application-level ("Thiếu chat_id").
    """
    if result.get("ok") is not False:
        return result
    status = result.get("status")
    raw_error = result.get("error") or ""
    if isinstance(status, int):
        err = translate_http_status(status, body=raw_error)
        return {"ok": False, "status": status, "error": err.user_message, "raw": err.raw}
    # No HTTP status — leave `error` as-is but expose a `raw` mirror for the toggle.
    out = dict(result)
    out.setdefault("raw", raw_error)
    return out


def test(ctype: str, creds: dict) -> dict:
    fn = _TESTS.get(ctype)
    if fn is None:
        return {"ok": False, "error": f"Không hỗ trợ test cho type '{ctype}'", "raw": f"Unknown type: {ctype}"}
    try:
        return _normalize_failure(fn(creds))
    except Exception as e:  # noqa: BLE001
        err = translate_llm_error(e)
        return {"ok": False, "error": err.user_message, "raw": err.raw, "status": err.status}
