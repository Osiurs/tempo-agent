"""CRUD + credential encryption for external-service connectors.

Credentials are encrypted at rest with Fernet (symmetric AES).
Key loading priority (#3.4 hardening — key is NEVER stored inside tempo.db):
1. `FERNET_KEY` environment variable (recommended for production / Docker).
   Set `REQUIRE_ENV_FERNET_KEY=true` to refuse starting without an env key.
2. Separate `0600`-permissioned keyfile (`FERNET_KEY_FILE` env var, or
   `<db_dir>/.fernet.key` by default). Any legacy `FERNET_KEY` row found in
   the `settings` table of `tempo.db` is migrated once to the keyfile and
   immediately deleted from SQLite so a leaked `.db` backup never exposes the key.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from core import db
from core.config import config


_SETTINGS_KEY = "FERNET_KEY"
_cipher: Fernet | None = None
_cipher_scope: tuple[str, str, str] | None = None
_cipher_key_cache: str = ""
_cipher_source: str = "keyfile"


def fernet_key_file_path() -> Path:
    """Return the resolved path of the external 0600 Fernet key file."""
    override = (os.getenv("FERNET_KEY_FILE") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    db_file = Path(config.database_path).expanduser().resolve()
    return db_file.parent / ".fernet.key"


def fernet_key_source() -> str:
    """Return 'env' if FERNET_KEY comes from environment, else 'keyfile'."""
    _get_cipher()
    return _cipher_source


def _write_key_file_0600(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, (key.strip() + "\n").encode("ascii"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _purge_legacy_db_key() -> None:
    try:
        with db.connect() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (_SETTINGS_KEY,))
    except Exception:
        pass


def get_secret_key_bytes() -> bytes:
    """Return a stable secret key (for Fernet & session cookie signing)."""
    _get_cipher()
    return (_cipher_key_cache or "tempo-default").encode("utf-8")


def _get_cipher() -> Fernet:
    global _cipher, _cipher_scope, _cipher_key_cache, _cipher_source
    env_key = (os.getenv(_SETTINGS_KEY) or config.fernet_key or "").strip()
    key_file = fernet_key_file_path()
    require_env = (os.getenv("REQUIRE_ENV_FERNET_KEY") or "").strip().lower() in ("1", "true", "yes")
    scope = (str(config.database_path), env_key, str(key_file))
    if _cipher is not None and _cipher_scope == scope and (env_key or key_file.exists()):
        return _cipher

    if env_key:
        try:
            _cipher = Fernet(env_key.encode("ascii"))
            _cipher_scope = scope
            _cipher_key_cache = env_key
            _cipher_source = "env"
            _purge_legacy_db_key()
            return _cipher
        except (ValueError, TypeError) as exc:
            if require_env:
                raise RuntimeError("Biến môi trường FERNET_KEY không đúng định dạng Fernet base64 32-byte.") from exc

    if require_env:
        raise RuntimeError(
            "REQUIRE_ENV_FERNET_KEY đang bật nhưng chưa đặt biến môi trường FERNET_KEY."
        )

    key = ""
    if key_file.exists():
        try:
            key = key_file.read_text(encoding="ascii").strip()
            Fernet(key.encode("ascii"))  # validate
        except Exception:
            key = ""

    legacy_key = (db.get_setting(_SETTINGS_KEY) or "").strip()
    if not key and legacy_key:
        try:
            Fernet(legacy_key.encode("ascii"))
            key = legacy_key
            _write_key_file_0600(key_file, key)
        except Exception:
            key = ""

    if legacy_key:
        _purge_legacy_db_key()

    if not key:
        key = Fernet.generate_key().decode("ascii")
        _write_key_file_0600(key_file, key)

    _cipher = Fernet(key.encode("ascii"))
    _cipher_scope = scope
    _cipher_key_cache = key
    _cipher_source = "keyfile"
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
