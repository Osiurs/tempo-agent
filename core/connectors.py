"""CRUD + credential encryption for external-service connectors.

Credentials are encrypted at rest with Fernet (symmetric AES). The key is
auto-generated on first use and stored in the settings table so the user
never sees it. If the key is lost, all saved credentials become
unrecoverable — users will have to re-enter them.
"""
from __future__ import annotations

import json
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from core import db
from core.config import config


_SETTINGS_KEY = "FERNET_KEY"
_cipher: Fernet | None = None
_cipher_scope: tuple[str, str] | None = None


def get_secret_key_bytes() -> bytes:
    """Return a stable secret key (for Fernet & session cookie signing)."""
    _get_cipher()
    return (_cipher_key_cache or "tempo-default").encode("utf-8")


_cipher_key_cache: str = ""


def _get_cipher() -> Fernet:
    global _cipher, _cipher_scope, _cipher_key_cache
    env_key = (os.getenv(_SETTINGS_KEY) or config.fernet_key or "").strip()
    scope = (str(config.database_path), env_key)
    if _cipher is not None and _cipher_scope == scope:
        return _cipher

    key = env_key
    if key:
        try:
            _cipher = Fernet(key.encode("ascii"))
            _cipher_scope = scope
            _cipher_key_cache = key
            return _cipher
        except (ValueError, TypeError):
            pass

    key = db.get_setting(_SETTINGS_KEY) or ""
    if not key:
        key = Fernet.generate_key().decode("ascii")
        db.set_settings({_SETTINGS_KEY: key})
    _cipher = Fernet(key.encode("ascii"))
    _cipher_scope = scope
    _cipher_key_cache = key
    return _cipher


def _encrypt(data: dict[str, Any]) -> bytes:
    return _get_cipher().encrypt(json.dumps(data).encode("utf-8"))


def _decrypt(token: bytes) -> dict[str, Any]:
    try:
        return json.loads(_get_cipher().decrypt(token).decode("utf-8"))
    except (InvalidToken, ValueError):
        return {}


# ---- CRUD ----

def list_connectors(enabled_only: bool = False, include_credentials: bool = False) -> list[dict]:
    with db.connect() as conn:
        q = "SELECT * FROM connectors"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY id"
        rows = conn.execute(q).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(d["enabled"])
        creds = _decrypt(d["credentials"])
        d["credentials"] = creds if include_credentials else _mask(creds)
        out.append(d)
    return out


def get_connector(cid: int, include_credentials: bool = False) -> dict | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM connectors WHERE id = ?", (cid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    creds = _decrypt(d["credentials"])
    d["credentials"] = creds if include_credentials else _mask(creds)
    return d


def get_credentials(cid: int) -> dict:
    """Decrypted credentials for runtime use (never returned via API)."""
    with db.connect() as conn:
        row = conn.execute("SELECT credentials FROM connectors WHERE id = ?", (cid,)).fetchone()
    return _decrypt(row["credentials"]) if row else {}


def create_connector(ctype: str, name: str, credentials: dict, enabled: bool = True) -> int:
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO connectors (type, name, credentials, enabled)
               VALUES (?, ?, ?, ?)""",
            (ctype, name, _encrypt(credentials), 1 if enabled else 0),
        )
        return cur.lastrowid


def update_connector(cid: int, name: str | None = None,
                     credentials: dict | None = None,
                     enabled: bool | None = None) -> bool:
    sets, params = ["updated_at = datetime('now')"], []
    if name is not None:
        sets.append("name = ?"); params.append(name)
    if credentials is not None:
        sets.append("credentials = ?"); params.append(_encrypt(credentials))
    if enabled is not None:
        sets.append("enabled = ?"); params.append(1 if enabled else 0)
    if len(sets) == 1:
        return False
    params.append(cid)
    with db.connect() as conn:
        cur = conn.execute(f"UPDATE connectors SET {', '.join(sets)} WHERE id = ?", params)
        return cur.rowcount > 0


def delete_connector(cid: int) -> bool:
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM connectors WHERE id = ?", (cid,))
        return cur.rowcount > 0


def list_by_type(ctype: str, enabled_only: bool = True) -> list[dict]:
    """Rows of a given type with decrypted credentials — for runtime tools."""
    with db.connect() as conn:
        q = "SELECT * FROM connectors WHERE type = ?"
        params = [ctype]
        if enabled_only:
            q += " AND enabled = 1"
        q += " ORDER BY id"
        rows = conn.execute(q, params).fetchall()
    return [
        {"id": r["id"], "name": r["name"], "enabled": bool(r["enabled"]),
         "credentials": _decrypt(r["credentials"])}
        for r in rows
    ]


# ---- helpers ----

_SECRET_FIELDS = {"password", "token", "api_key", "bot_token", "webhook_url",
                  "integration_token", "personal_access_token", "app_password"}


def _mask(creds: dict) -> dict:
    out = {}
    for k, v in creds.items():
        if k in _SECRET_FIELDS and isinstance(v, str) and v:
            out[k] = "•" * max(0, len(v) - 4) + v[-4:]
        else:
            out[k] = v
    return out
