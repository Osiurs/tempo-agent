"""Lightweight SQLite data access layer. No ORM — reduce memory footprint."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from core.config import config

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    # Auto-parse JSON columns
    for key in ("time_window", "trigger_config", "tools", "conditions", "input", "output"):
        if key in d and isinstance(d[key], str) and d[key]:
            try:
                d[key] = json.loads(d[key])
            except json.JSONDecodeError:
                pass
    if "enabled" in d:
        d["enabled"] = bool(d["enabled"])
    return d


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    config.ensure_storage()
    conn = sqlite3.connect(config.database_path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -2000")  # Cap page cache ~2MB per connection
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    config.ensure_storage()
    schema = _SCHEMA_PATH.read_text(encoding="utf-8")
    with connect() as conn:
        conn.executescript(schema)


# ---- Profile queries ----

def list_profiles(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        q = "SELECT * FROM profiles"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY id ASC"
        return [_row_to_dict(r) for r in conn.execute(q).fetchall()]


def get_profile(profile_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return _row_to_dict(row) if row else None


def get_profile_by_name(name: str) -> dict | None:
    """Return the oldest profile whose name matches, or None. Used by idempotent seeding."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM profiles WHERE name = ? ORDER BY id ASC LIMIT 1", (name,)
        ).fetchone()
        return _row_to_dict(row) if row else None


def create_profile(name: str, time_window: dict | None = None,
                   description: str = "", enabled: bool = True) -> int:
    """Create a profile. time_window is optional — None means active 24/7 when enabled."""
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO profiles (name, description, time_window, enabled)
               VALUES (?, ?, ?, ?)""",
            (name, description,
             json.dumps(time_window) if time_window else None,
             int(enabled)),
        )
        return cur.lastrowid


def update_profile(profile_id: int, **fields: Any) -> bool:
    if not fields:
        return False
    allowed = {"name", "description", "time_window", "enabled"}
    sets, values = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "time_window":
            # Allow setting to None to clear
            v = json.dumps(v) if v else None
        if k == "enabled":
            v = int(bool(v))
        sets.append(f"{k} = ?")
        values.append(v)
    if not sets:
        return False
    sets.append("updated_at = datetime('now')")
    values.append(profile_id)
    with connect() as conn:
        cur = conn.execute(f"UPDATE profiles SET {', '.join(sets)} WHERE id = ?", values)
        return cur.rowcount > 0


def delete_profile(profile_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        return cur.rowcount > 0


# ---- Activity queries ----

def list_activities(profile_id: int | None = None, enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        q = "SELECT * FROM activities"
        where, params = [], []
        if profile_id is not None:
            where.append("profile_id = ?")
            params.append(profile_id)
        if enabled_only:
            where.append("enabled = 1")
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id ASC"
        return [_row_to_dict(r) for r in conn.execute(q, params).fetchall()]


def get_activity(activity_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
        return _row_to_dict(row) if row else None


def get_activity_by_name(profile_id: int, name: str) -> dict | None:
    """Return the oldest activity with this name under this profile, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM activities WHERE profile_id = ? AND name = ? ORDER BY id ASC LIMIT 1",
            (profile_id, name),
        ).fetchone()
        return _row_to_dict(row) if row else None


def create_activity(profile_id: int, name: str, prompt: str,
                    trigger_type: str = "manual", trigger_config: dict | None = None,
                    tools: list | None = None, conditions: dict | None = None,
                    description: str = "", enabled: bool = True,
                    max_retries: int = 3, timeout_seconds: int = 300) -> int:
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO activities
               (profile_id, name, description, trigger_type, trigger_config,
                prompt, tools, conditions, enabled, max_retries, timeout_seconds)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (profile_id, name, description, trigger_type,
             json.dumps(trigger_config or {}), prompt,
             json.dumps(tools or []), json.dumps(conditions or {}),
             int(enabled), max_retries, timeout_seconds),
        )
        return cur.lastrowid


def update_activity(activity_id: int, **fields: Any) -> bool:
    if not fields:
        return False
    allowed = {"profile_id", "name", "description", "trigger_type", "trigger_config", "prompt",
               "tools", "conditions", "enabled", "max_retries", "timeout_seconds"}
    sets, values = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k in ("trigger_config", "tools", "conditions") and not isinstance(v, str):
            v = json.dumps(v)
        if k == "enabled":
            v = int(bool(v))
        sets.append(f"{k} = ?")
        values.append(v)
    if not sets:
        return False
    sets.append("updated_at = datetime('now')")
    values.append(activity_id)
    with connect() as conn:
        cur = conn.execute(f"UPDATE activities SET {', '.join(sets)} WHERE id = ?", values)
        return cur.rowcount > 0


def delete_activity(activity_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM activities WHERE id = ?", (activity_id,))
        return cur.rowcount > 0


# ---- Execution queries ----

def create_execution(activity_id: int, input_data: dict | None = None) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO executions (activity_id, input, status) VALUES (?, ?, 'running')",
            (activity_id, json.dumps(input_data) if input_data else None),
        )
        return cur.lastrowid


def finish_execution(execution_id: int, status: str, output: Any = None,
                     error: str | None = None, tokens_used: int = 0) -> None:
    with connect() as conn:
        conn.execute(
            """UPDATE executions
               SET finished_at = datetime('now'),
                   status = ?, output = ?, error = ?, tokens_used = ?
               WHERE id = ?""",
            (status, json.dumps(output) if output is not None else None,
             error, tokens_used, execution_id),
        )


def get_execution(execution_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM executions WHERE id = ?", (execution_id,)).fetchone()
        return _row_to_dict(row) if row else None


def list_executions(activity_id: int | None = None, limit: int = 50) -> list[dict]:
    with connect() as conn:
        q = "SELECT * FROM executions"
        params: list[Any] = []
        if activity_id is not None:
            q += " WHERE activity_id = ?"
            params.append(activity_id)
        q += " ORDER BY started_at DESC, id DESC LIMIT ?"
        params.append(limit)
        return [_row_to_dict(r) for r in conn.execute(q, params).fetchall()]


def cleanup_stale_executions() -> int:
    """Mark orphaned 'running' executions from a previous process crash as 'failed'."""
    err = json.dumps(
        {
            "user": "Lần chạy này bị ngắt giữa chừng do hệ thống khởi động lại.",
            "raw": "Orphaned execution in 'running' state on startup",
            "status": None,
        },
        ensure_ascii=False,
    )
    with connect() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET finished_at = datetime('now'), status = 'failed', error = ?
               WHERE status = 'running'""",
            (err,),
        )
        return cur.rowcount


def prune_executions(keep_last: int = 1000) -> int:
    """Keep only the newest `keep_last` executions so SQLite stays small on weak machines."""
    if keep_last <= 0:
        return 0
    with connect() as conn:
        cur = conn.execute(
            """DELETE FROM executions
               WHERE id NOT IN (
                   SELECT id FROM executions ORDER BY started_at DESC, id DESC LIMIT ?
               )""",
            (keep_last,),
        )
        return cur.rowcount


def log_action(execution_id: int, tool_name: str, arguments: Any,
               result: Any, duration_ms: int) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO action_history
               (execution_id, tool_name, arguments, result, duration_ms)
               VALUES (?, ?, ?, ?, ?)""",
            (execution_id, tool_name,
             json.dumps(arguments, ensure_ascii=False, default=str) if arguments is not None else None,
             json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
             duration_ms),
        )


def _row_to_action(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for key in ("arguments", "result"):
        if key in d and isinstance(d[key], str) and d[key]:
            try:
                d[key] = json.loads(d[key])
            except json.JSONDecodeError:
                pass
    return d


def list_actions(execution_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM action_history WHERE execution_id = ? ORDER BY id ASC",
            (execution_id,),
        ).fetchall()
        return [_row_to_action(r) for r in rows]


def list_actions_for_executions(execution_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-load action_history rows for multiple executions in a single SQL query."""
    if not execution_ids:
        return {}
    placeholders = ",".join("?" for _ in execution_ids)
    out: dict[int, list[dict]] = {eid: [] for eid in execution_ids}
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM action_history WHERE execution_id IN ({placeholders}) ORDER BY id ASC",
            list(execution_ids),
        ).fetchall()
        for r in rows:
            item = _row_to_action(r)
            out.setdefault(item["execution_id"], []).append(item)
    return out


# ---- settings (runtime-editable KV) ----

def get_setting(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def get_settings(prefix: str = "") -> dict[str, str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE ? ORDER BY key",
            (f"{prefix}%",),
        ).fetchall()
        return {r["key"]: r["value"] for r in rows}


def set_settings(values: dict[str, str]) -> None:
    with connect() as conn:
        for k, v in values.items():
            conn.execute(
                """INSERT INTO settings (key, value, updated_at)
                   VALUES (?, ?, datetime('now'))
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                  updated_at = excluded.updated_at""",
                (k, v),
            )


# ---- machines (paired local MCP servers) ----

def _row_to_machine(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    if d.get("tools_json"):
        try:
            d["tools"] = json.loads(d["tools_json"])
        except json.JSONDecodeError:
            d["tools"] = []
    else:
        d["tools"] = []
    d["enabled"] = bool(d.get("enabled", 0))
    return d


def list_machines() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM machines ORDER BY id ASC"
        ).fetchall()
        return [_row_to_machine(r) for r in rows]


def get_machine(machine_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM machines WHERE id = ?", (machine_id,)
        ).fetchone()
        return _row_to_machine(row) if row else None


def get_machine_by_token(token: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM machines WHERE token = ?", (token,)
        ).fetchone()
        return _row_to_machine(row) if row else None


def get_machine_by_pair_code(code: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM machines WHERE pair_code = ?", (code,)
        ).fetchone()
        return _row_to_machine(row) if row else None


def create_machine_pairing(name: str, token: str, pair_code: str,
                           pair_expires_at: str) -> int:
    """Create a machines row with a one-time pair_code. The companion will
    exchange this code for the token at first connect."""
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO machines (name, token, pair_code, pair_expires_at)
               VALUES (?, ?, ?, ?)""",
            (name, token, pair_code, pair_expires_at),
        )
        return cur.lastrowid


def consume_pair_code(machine_id: int, platform: str, hostname: str) -> None:
    """After a successful pair, wipe the one-time code and record machine info."""
    with connect() as conn:
        conn.execute(
            """UPDATE machines
               SET pair_code = NULL, pair_expires_at = NULL,
                   platform = ?, hostname = ?, last_seen_at = datetime('now')
               WHERE id = ?""",
            (platform, hostname, machine_id),
        )


def update_machine_tools(machine_id: int, tools: list[dict]) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE machines SET tools_json = ?, last_seen_at = datetime('now') WHERE id = ?",
            (json.dumps(tools), machine_id),
        )


def touch_machine(machine_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE machines SET last_seen_at = datetime('now') WHERE id = ?",
            (machine_id,),
        )


def update_machine(machine_id: int, **fields: Any) -> bool:
    allowed = {"name", "enabled"}
    sets, values = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "enabled":
            v = int(bool(v))
        sets.append(f"{k} = ?")
        values.append(v)
    if not sets:
        return False
    values.append(machine_id)
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE machines SET {', '.join(sets)} WHERE id = ?", values
        )
        return cur.rowcount > 0


def delete_machine(machine_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM machines WHERE id = ?", (machine_id,))
        return cur.rowcount > 0
