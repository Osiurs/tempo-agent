"""Shared in-memory LLM health check cache with auto-sync on real LLM activity.

Fixes stale red banners on the Dashboard:
- Fingerprints current (provider, base_url, model, api_key_hash) so saving new
  settings or changing keys immediately invalidates old cached errors.
- `mark_llm_ok()` is called automatically whenever `LLMClient.chat()` or
  `/api/settings/test` succeeds, instantly clearing any stale error state.
- Uses a short TTL (30s) for error states vs 300s for healthy states so transient
  network hiccups recover automatically without forcing a manual button click.
"""
from __future__ import annotations

import hashlib
import time

from agent.llm import is_local_endpoint
from core.config import config

_OK_TTL = 300.0
_ERR_TTL = 30.0

_STATE: dict = {
    "ts": 0.0,
    "ok": False,
    "error": None,
    "code": None,
    "checked": False,
    "sig": None,
}


def _config_sig() -> tuple[str, str, str, str]:
    provider = (config.llm_provider or "openai").strip().lower()
    base = (config.llm_api_base or "").strip().rstrip("/")
    model = (config.llm_model or "").strip()
    key = (config.llm_api_key or "").strip()
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12] if key else ""
    return (provider, base, model, key_hash)


def invalidate_llm_health() -> None:
    """Clear cached health status (e.g. right after settings change)."""
    _STATE.update({
        "ts": 0.0,
        "ok": False,
        "error": None,
        "code": None,
        "checked": False,
        "sig": None,
    })


def mark_llm_ok(code: int = 200) -> None:
    """Record a verified live LLM success so the Dashboard banner clears immediately."""
    _STATE.update({
        "ts": time.time(),
        "ok": True,
        "error": None,
        "code": code,
        "checked": True,
        "sig": _config_sig(),
    })


def mark_llm_error(error: str, code: int | None = None) -> None:
    """Record an LLM error against the current config fingerprint."""
    _STATE.update({
        "ts": time.time(),
        "ok": False,
        "error": error,
        "code": code,
        "checked": True,
        "sig": _config_sig(),
    })


def snapshot_llm_health(now: float | None = None) -> dict:
    ts = _STATE.get("ts") or 0.0
    now_ts = now if now is not None else time.time()
    age = max(0, int(now_ts - ts)) if ts else None
    return {
        "ok": bool(_STATE.get("ok")),
        "error": _STATE.get("error"),
        "code": _STATE.get("code"),
        "age_seconds": age,
        "checked": bool(_STATE.get("checked")),
    }


async def check_llm_health(force: bool = False) -> dict:
    """Ping LLM endpoint with a minimal request to detect dead key / dead server."""
    now = time.time()
    sig = _config_sig()
    ttl = _OK_TTL if _STATE.get("ok") else _ERR_TTL
    if (
        not force
        and _STATE.get("checked")
        and _STATE.get("sig") == sig
        and (now - float(_STATE.get("ts") or 0.0)) < ttl
    ):
        return snapshot_llm_health(now)

    provider, base, model, _ = sig
    key = (config.llm_api_key or "").strip()

    if not base or not model:
        mark_llm_error("Chưa cài đặt endpoint hoặc model.", code=None)
        return snapshot_llm_health(now)
    if not key and not is_local_endpoint(base):
        mark_llm_error("Chưa có API Key.", code=None)
        return snapshot_llm_health(now)

    from tools.net_guard import validate_public_url
    url_err = validate_public_url(base, allow_local=True)
    if url_err:
        mark_llm_error(url_err, code=None)
        return snapshot_llm_health(now)

    try:
        import httpx
        if provider == "anthropic":
            anth_base = base[:-3] if base.endswith("/v1") else base
            url = f"{anth_base}/v1/messages"
            headers = {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
            body = {"model": model, "max_tokens": 4, "messages": [{"role": "user", "content": "ping"}]}
        else:
            url = f"{base}/chat/completions"
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            body = {"model": model, "max_tokens": 4, "messages": [{"role": "user", "content": "ping"}]}

        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as c:
            r = await c.post(url, headers=headers, json=body)
        if r.status_code == 200:
            mark_llm_ok(200)
        else:
            from agent.errors import translate_http_status
            err = translate_http_status(r.status_code, body=r.text, url=url)
            mark_llm_error(err.user_message, code=r.status_code)
    except Exception as exc:  # noqa: BLE001
        from agent.errors import translate_llm_error
        err = translate_llm_error(exc)
        mark_llm_error(err.user_message, code=None)
    return snapshot_llm_health(now)
