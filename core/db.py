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
        # Migrate legacy chat_messages before executescript creates idx_chat_messages_thread
        existing_tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "chat_messages" in existing_tables:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_messages)").fetchall()}
            if "thread_id" not in cols:
                conn.execute("ALTER TABLE chat_messages ADD COLUMN thread_id INTEGER NOT NULL DEFAULT 1")
        conn.executescript(schema)
        _ensure_chat_threads_schema(conn)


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


def list_executions(activity_id: int | None = None, limit: int = 50,
                    status: str | None = None) -> list[dict]:
    with connect() as conn:
        q = "SELECT * FROM executions"
        where: list[str] = []
        params: list[Any] = []
        if activity_id is not None:
            where.append("activity_id = ?")
            params.append(activity_id)
        if status:
            if status == "error":
                where.append("status IN ('failed', 'timeout')")
            else:
                where.append("status = ?")
                params.append(status)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY started_at DESC, id DESC LIMIT ?"
        params.append(limit)
        return [_row_to_dict(r) for r in conn.execute(q, params).fetchall()]


def get_latest_executions_by_activity() -> dict[int, dict]:
    """Return {activity_id: latest_execution_dict} across all activities in one query."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT e.* FROM executions e
               INNER JOIN (
                   SELECT activity_id, MAX(id) AS max_id
                   FROM executions
                   GROUP BY activity_id
               ) latest ON e.id = latest.max_id"""
        ).fetchall()
        return {r["activity_id"]: _row_to_dict(r) for r in rows}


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


def refresh_machine_pair_code(machine_id: int, pair_code: str, pair_expires_at: str) -> bool:
    """Issue a fresh 6-digit one-time pairing code for an existing machine entry."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE machines SET pair_code = ?, pair_expires_at = ? WHERE id = ?",
            (pair_code, pair_expires_at, int(machine_id)),
        )
        return cur.rowcount > 0


# ---- machine_queue (Offline queue for paired machines when PC is turned off) ----

_MAX_MACHINE_QUEUE_PER_PC = 50


def _ensure_machine_queue_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS machine_queue (
               id           INTEGER PRIMARY KEY AUTOINCREMENT,
               machine_id   INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
               tool_name    TEXT    NOT NULL,
               arguments    TEXT    NOT NULL DEFAULT '{}',
               status       TEXT    NOT NULL DEFAULT 'queued',
               created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
               delivered_at TEXT
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_machine_queue_pending ON machine_queue(machine_id, status, id ASC)"
    )


def enqueue_machine_task(machine_id: int, tool_name: str, arguments: dict | None) -> int:
    mid = int(machine_id)
    args_json = json.dumps(arguments or {}, ensure_ascii=False, default=str)
    with connect() as conn:
        _ensure_machine_queue_schema(conn)
        cur = conn.execute(
            """INSERT INTO machine_queue (machine_id, tool_name, arguments, status)
               VALUES (?, ?, ?, 'queued')""",
            (mid, str(tool_name or "").strip(), args_json),
        )
        qid = int(cur.lastrowid)
        conn.execute(
            """DELETE FROM machine_queue
               WHERE machine_id = ? AND status = 'queued' AND id NOT IN (
                   SELECT id FROM machine_queue
                   WHERE machine_id = ? AND status = 'queued'
                   ORDER BY id DESC LIMIT ?
               )""",
            (mid, mid, _MAX_MACHINE_QUEUE_PER_PC),
        )
        return qid


def list_queued_machine_tasks(machine_id: int, limit: int = 50) -> list[dict[str, Any]]:
    safe_lim = max(1, min(int(limit or 50), _MAX_MACHINE_QUEUE_PER_PC))
    with connect() as conn:
        _ensure_machine_queue_schema(conn)
        rows = conn.execute(
            """SELECT * FROM machine_queue
               WHERE machine_id = ? AND status = 'queued'
               ORDER BY id ASC LIMIT ?""",
            (int(machine_id), safe_lim),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        raw_args = d.get("arguments")
        if isinstance(raw_args, str) and raw_args:
            try:
                d["arguments"] = json.loads(raw_args)
            except json.JSONDecodeError:
                d["arguments"] = {}
        out.append(d)
    return out


def resolve_queued_machine_task(task_id: int, status: str = "delivered") -> bool:
    eff_st = status if status in ("delivered", "failed") else "delivered"
    with connect() as conn:
        _ensure_machine_queue_schema(conn)
        cur = conn.execute(
            "UPDATE machine_queue SET status = ?, delivered_at = datetime('now') WHERE id = ?",
            (eff_st, int(task_id)),
        )
        return cur.rowcount > 0


def count_queued_machine_tasks(machine_id: int | None = None) -> int:
    with connect() as conn:
        _ensure_machine_queue_schema(conn)
        if machine_id is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM machine_queue WHERE machine_id = ? AND status = 'queued'",
                (int(machine_id),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM machine_queue WHERE status = 'queued'"
            ).fetchone()
        return int(row["c"] or 0) if row else 0


# ---- activity_memory (per-activity short-term memory) ----

_MAX_MEMORY_CHARS = 4000


def get_activity_memory(activity_id: int) -> dict | None:
    if not activity_id or activity_id <= 0:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM activity_memory WHERE activity_id = ?", (activity_id,)
        ).fetchone()
        return dict(row) if row else None


def set_activity_memory(activity_id: int, content: str, append: bool = False) -> dict:
    if not activity_id or activity_id <= 0:
        return {"activity_id": 0, "content": ""}
    clean = str(content or "").strip()
    if append:
        prev = get_activity_memory(activity_id)
        if prev and prev.get("content"):
            clean = f"{prev['content']}\n{clean}".strip()
    if len(clean) > _MAX_MEMORY_CHARS:
        clean = clean[-_MAX_MEMORY_CHARS:]
    with connect() as conn:
        conn.execute(
            """INSERT INTO activity_memory (activity_id, content, updated_at)
               VALUES (?, ?, datetime('now'))
               ON CONFLICT(activity_id) DO UPDATE SET content = excluded.content,
                                                      updated_at = excluded.updated_at""",
            (activity_id, clean),
        )
    return get_activity_memory(activity_id) or {"activity_id": activity_id, "content": clean}


def clear_activity_memory(activity_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM activity_memory WHERE activity_id = ?", (activity_id,))
        return cur.rowcount > 0


# ---- pending_approvals (Human-in-the-loop draft approvals) ----

def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for key in ("arguments", "result"):
        if key in d and isinstance(d[key], str) and d[key]:
            try:
                d[key] = json.loads(d[key])
            except json.JSONDecodeError:
                pass
    return d


def _ensure_assistant_placeholder_activity() -> int:
    """Fallback for pre-v0.9.0 SQLite DBs where pending_approvals.activity_id had NOT NULL."""
    for a in list_activities():
        if a.get("name") == "Trò chuyện Trợ lý":
            return int(a["id"])
    profiles = list_profiles()
    pid = profiles[0]["id"] if profiles else create_profile("Mặc định", description="Nhóm công việc tự động 24/7")
    return create_activity(
        profile_id=pid,
        name="Trò chuyện Trợ lý",
        description="Bản nháp tạo từ khung Trò chuyện Trợ lý",
        prompt="Trò chuyện trực tiếp với Trợ lý Tempo",
        trigger_type="manual",
        enabled=False,
    )


def create_pending_approval(
    activity_id: int | None,
    tool_name: str,
    arguments: dict | None,
    preview_text: str,
    execution_id: int | None = None,
) -> int:
    eff_aid = activity_id if (activity_id and activity_id > 0) else None
    args_json = json.dumps(arguments or {}, ensure_ascii=False)
    preview_trim = (preview_text or "")[:4000]
    try:
        with connect() as conn:
            cur = conn.execute(
                """INSERT INTO pending_approvals
                   (activity_id, execution_id, tool_name, arguments, preview_text, status)
                   VALUES (?, ?, ?, ?, ?, 'pending')""",
                (eff_aid, execution_id, tool_name, args_json, preview_trim),
            )
            return cur.lastrowid
    except sqlite3.IntegrityError:
        if eff_aid is not None:
            raise
        fallback_aid = _ensure_assistant_placeholder_activity()
        with connect() as conn:
            cur = conn.execute(
                """INSERT INTO pending_approvals
                   (activity_id, execution_id, tool_name, arguments, preview_text, status)
                   VALUES (?, ?, ?, ?, ?, 'pending')""",
                (fallback_aid, execution_id, tool_name, args_json, preview_trim),
            )
            return cur.lastrowid


def get_pending_approval(approval_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        return _row_to_approval(row) if row else None


def list_pending_approvals(status: str | None = "pending", limit: int = 50) -> list[dict]:
    with connect() as conn:
        q = """SELECT pa.*, COALESCE(a.name, 'Trò chuyện Trợ lý') AS activity_name
               FROM pending_approvals pa
               LEFT JOIN activities a ON a.id = pa.activity_id"""
        params: list[Any] = []
        if status:
            q += " WHERE pa.status = ?"
            params.append(status)
        q += " ORDER BY pa.id DESC LIMIT ?"
        params.append(limit)
        return [_row_to_approval(r) for r in conn.execute(q, params).fetchall()]


def resolve_pending_approval(
    approval_id: int,
    status: str,
    result: Any = None,
    arguments: dict | None = None,
) -> bool:
    with connect() as conn:
        if arguments is not None:
            cur = conn.execute(
                """UPDATE pending_approvals
                   SET status = ?, result = ?, arguments = ?, decided_at = datetime('now')
                   WHERE id = ?""",
                (
                    status,
                    json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                    json.dumps(arguments, ensure_ascii=False, default=str),
                    approval_id,
                ),
            )
        else:
            cur = conn.execute(
                """UPDATE pending_approvals
                   SET status = ?, result = ?, decided_at = datetime('now')
                   WHERE id = ?""",
                (
                    status,
                    json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                    approval_id,
                ),
            )
        return cur.rowcount > 0


# ---- notifications (Web / PWA notification center) ----

def create_notification(
    title: str,
    body: str = "",
    level: str = "info",
    source: str = "agent",
    activity_id: int | None = None,
) -> int:
    with connect() as conn:
        safe_aid: int | None = None
        if activity_id and activity_id > 0:
            exists = conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone()
            if exists:
                safe_aid = activity_id
        cur = conn.execute(
            """INSERT INTO notifications (title, body, level, source, activity_id, is_read)
               VALUES (?, ?, ?, ?, ?, 0)""",
            (
                str(title or "Thông báo")[:200],
                str(body or "")[:1000],
                level if level in ("info", "success", "warning", "error") else "info",
                source[:40],
                safe_aid,
            ),
        )
        nid = cur.lastrowid
        # Auto-prune older notifications beyond 200 rows so DB stays tiny
        conn.execute(
            """DELETE FROM notifications
               WHERE id NOT IN (SELECT id FROM notifications ORDER BY id DESC LIMIT 200)"""
        )
        return nid


def list_notifications(unread_only: bool = False, since_id: int = 0, limit: int = 30) -> list[dict]:
    with connect() as conn:
        q = "SELECT * FROM notifications"
        where: list[str] = []
        params: list[Any] = []
        if unread_only:
            where.append("is_read = 0")
        if since_id > 0:
            where.append("id > ?")
            params.append(since_id)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(q, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_read"] = bool(d.get("is_read"))
            out.append(d)
        return out


def count_unread_notifications() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM notifications WHERE is_read = 0").fetchone()
        return int(row["c"] or 0) if row else 0


def mark_notifications_read(notification_id: int | None = None) -> int:
    with connect() as conn:
        if notification_id is not None:
            cur = conn.execute(
                "UPDATE notifications SET is_read = 1 WHERE id = ?", (notification_id,)
            )
        else:
            cur = conn.execute("UPDATE notifications SET is_read = 1 WHERE is_read = 0")
        return cur.rowcount


# ---- Convenience: duplicate activity & backup/restore ----

def duplicate_activity(activity_id: int) -> int | None:
    orig = get_activity(activity_id)
    if not orig:
        return None
    copy_name = f"{orig['name']} (Bản sao)"
    return create_activity(
        profile_id=orig["profile_id"],
        name=copy_name[:80],
        description=orig.get("description") or "",
        trigger_type=orig["trigger_type"],
        trigger_config=orig.get("trigger_config") or {},
        prompt=orig["prompt"],
        tools=orig.get("tools") or [],
        conditions=orig.get("conditions") or {},
        enabled=False,  # Start paused so user can tweak before enabling
        max_retries=orig.get("max_retries", 3),
        timeout_seconds=orig.get("timeout_seconds", 300),
    )


def export_backup_data() -> dict:
    """Export user profiles, activities, and non-secret settings as portable JSON."""
    profiles = list_profiles()
    activities = list_activities()
    raw_settings = get_settings()
    safe_keys = {
        "LLM_PROVIDER", "LLM_API_BASE", "LLM_MODEL", "LLM_MAX_TOKENS",
        "LLM_TEMPERATURE", "TIMEZONE", "FAILURE_ALERT_CHANNEL", "FAILURE_ALERT_TO",
        "TOKEN_BUDGET_LIMIT", "TOKEN_BUDGET_PERIOD", "TOKEN_BUDGET_ACTION",
    }
    safe_settings = {k: v for k, v in raw_settings.items() if k in safe_keys}
    return {
        "tempo_backup_version": 1,
        "profiles": profiles,
        "activities": activities,
        "settings": safe_settings,
    }


_MAX_IMPORT_PROFILES = 50
_MAX_IMPORT_ACTIVITIES = 200
_MAX_IMPORT_SETTINGS = 30


def import_backup_data(data: dict) -> dict:
    """Import profiles & activities from a backup dict without wiping existing data.
    Bounded to prevent DoS via oversized JSON payloads."""
    if not isinstance(data, dict):
        raise ValueError("Dữ liệu sao lưu không hợp lệ.")
    if isinstance(data.get("backup"), dict) and "activities" not in data:
        data = data["backup"]
    profiles_in = data.get("profiles") or []
    activities_in = data.get("activities") or []
    settings_in = data.get("settings") or {}

    if not isinstance(profiles_in, list) or not isinstance(activities_in, list):
        raise ValueError("Cấu trúc danh sách nhóm/công việc trong tệp sao lưu không hợp lệ.")
    if len(profiles_in) > _MAX_IMPORT_PROFILES:
        raise ValueError(f"Tệp sao lưu vượt quá giới hạn tối đa {_MAX_IMPORT_PROFILES} nhóm công việc.")
    if len(activities_in) > _MAX_IMPORT_ACTIVITIES:
        raise ValueError(f"Tệp sao lưu vượt quá giới hạn tối đa {_MAX_IMPORT_ACTIVITIES} công việc.")
    if isinstance(settings_in, dict) and len(settings_in) > _MAX_IMPORT_SETTINGS:
        raise ValueError(f"Tệp sao lưu chứa quá nhiều mục cài đặt (tối đa {_MAX_IMPORT_SETTINGS}).")

    def _safe_int(val, default: int) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    old_to_new_profile: dict[int, int] = {}
    created_profiles = 0
    for p in profiles_in:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        pname = str(p["name"]).strip()[:120]
        if not pname:
            continue
        old_pid = _safe_int(p.get("id"), 0)
        existing = get_profile_by_name(pname)
        if existing:
            old_to_new_profile[old_pid] = existing["id"]
        else:
            new_pid = create_profile(
                name=pname,
                time_window=p.get("time_window") if isinstance(p.get("time_window"), dict) else None,
                description=str(p.get("description") or "")[:500],
                enabled=bool(p.get("enabled", True)),
            )
            old_to_new_profile[old_pid] = new_pid
            created_profiles += 1

    # Ensure at least one fallback profile exists
    fallback_profiles = list_profiles()
    fallback_pid = fallback_profiles[0]["id"] if fallback_profiles else create_profile("Mặc định")

    created_activities = 0
    for a in activities_in:
        if not isinstance(a, dict) or not a.get("name") or not a.get("prompt"):
            continue
        aname = str(a["name"]).strip()[:120]
        aprompt = str(a["prompt"]).strip()[:8000]
        if not aname or not aprompt:
            continue
        ttype = str(a.get("trigger_type") or "manual").strip().lower()
        if ttype not in ("manual", "schedule", "event"):
            ttype = "manual"
        raw_tools = a.get("tools") if isinstance(a.get("tools"), list) else []
        safe_tools = [str(x).strip()[:80] for x in raw_tools[:30] if isinstance(x, str) and x.strip()]
        target_pid = old_to_new_profile.get(_safe_int(a.get("profile_id"), 0), fallback_pid)
        raw_conds = a.get("conditions") if isinstance(a.get("conditions"), dict) else {}
        safe_conds = {"require_approval": True} if raw_conds.get("require_approval") else {}
        create_activity(
            profile_id=target_pid,
            name=aname,
            description=str(a.get("description") or "")[:500],
            trigger_type=ttype,
            trigger_config=a.get("trigger_config") if isinstance(a.get("trigger_config"), dict) else {},
            prompt=aprompt,
            tools=safe_tools,
            conditions=safe_conds,  # Reset chain IDs to avoid dangling ID references
            enabled=bool(a.get("enabled", False)),
            max_retries=max(0, min(_safe_int(a.get("max_retries"), 3), 10)),
            timeout_seconds=max(10, min(_safe_int(a.get("timeout_seconds"), 300), 3600)),
        )
        created_activities += 1

    safe_keys = {
        "LLM_PROVIDER", "LLM_API_BASE", "LLM_MODEL", "LLM_MAX_TOKENS",
        "LLM_TEMPERATURE", "TIMEZONE", "FAILURE_ALERT_CHANNEL", "FAILURE_ALERT_TO",
        "TOKEN_BUDGET_LIMIT", "TOKEN_BUDGET_PERIOD", "TOKEN_BUDGET_ACTION",
    }
    filtered_settings = {
        str(k): str(v)[:500] for k, v in settings_in.items()
        if k in safe_keys and v is not None
    } if isinstance(settings_in, dict) else {}
    if filtered_settings.get("LLM_API_BASE"):
        from tools.net_guard import validate_public_url
        base_err = validate_public_url(filtered_settings["LLM_API_BASE"], allow_local=True)
        if base_err and "Không phân giải được tên miền" not in base_err:
            raise ValueError(f"LLM_API_BASE trong tệp sao lưu không hợp lệ: {base_err}")
    if filtered_settings:
        set_settings(filtered_settings)

    return {
        "ok": True,
        "profiles_created": created_profiles,
        "activities_created": created_activities,
        "settings_restored": len(filtered_settings),
    }


# ---- chat_threads & chat_messages (Conversational Assistant history) ----

_MAX_CHAT_MESSAGES = 200
_MAX_CHAT_THREADS = 40
_DEFAULT_THREAD_TITLES = ("Cuộc trò chuyện mới", "Hội thoại mặc định")


def _ensure_chat_threads_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS chat_threads (
               id         INTEGER PRIMARY KEY AUTOINCREMENT,
               title      TEXT    NOT NULL DEFAULT 'Cuộc trò chuyện mới',
               created_at TEXT    NOT NULL DEFAULT (datetime('now')),
               updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
           )"""
    )
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_messages)").fetchall()}
    if "thread_id" not in cols:
        conn.execute("ALTER TABLE chat_messages ADD COLUMN thread_id INTEGER NOT NULL DEFAULT 1")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_thread ON chat_messages(thread_id, id)")
    conn.execute(
        """INSERT OR IGNORE INTO chat_threads (id, title)
           VALUES (1, 'Cuộc trò chuyện mới')"""
    )


def _derive_thread_title(user_text: str) -> str:
    lines = [ln.strip() for ln in str(user_text or "").splitlines() if ln.strip()]
    picked = ""
    for ln in lines:
        if not ln.startswith("📎"):
            picked = ln
            break
    if not picked and lines:
        picked = lines[0].replace("📎 Đính kèm:", "").strip()
    picked = " ".join(picked.split())
    if not picked:
        return "Cuộc trò chuyện mới"
    return (picked[:46] + "…") if len(picked) > 48 else picked


def list_chat_threads(limit: int = 30) -> list[dict[str, Any]]:
    safe_lim = max(1, min(int(limit or 30), _MAX_CHAT_THREADS))
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        rows = conn.execute(
            """SELECT t.id, t.title, t.created_at, t.updated_at,
                      COUNT(m.id) AS message_count
               FROM chat_threads t
               LEFT JOIN chat_messages m ON m.thread_id = t.id
               GROUP BY t.id
               ORDER BY t.updated_at DESC, t.id DESC
               LIMIT ?""",
            (safe_lim,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_chat_thread(thread_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        row = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (int(thread_id),)).fetchone()
        return dict(row) if row else None


def create_chat_thread(title: str = "Cuộc trò chuyện mới") -> dict[str, Any]:
    clean_title = (str(title or "").strip() or "Cuộc trò chuyện mới")[:80]
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        cur = conn.execute(
            "INSERT INTO chat_threads (title) VALUES (?)",
            (clean_title,),
        )
        tid = int(cur.lastrowid)
        # Keep thread list bounded (never auto-delete thread 1)
        conn.execute(
            """DELETE FROM chat_threads
               WHERE id != 1 AND id NOT IN (
                   SELECT id FROM chat_threads ORDER BY updated_at DESC, id DESC LIMIT ?
               )""",
            (_MAX_CHAT_THREADS,),
        )
        conn.execute(
            "DELETE FROM chat_messages WHERE thread_id NOT IN (SELECT id FROM chat_threads)"
        )
        row = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (tid,)).fetchone()
        return {**(dict(row) if row else {"id": tid, "title": clean_title}), "message_count": 0}


def delete_chat_thread(thread_id: int) -> bool:
    tid = int(thread_id)
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        conn.execute("DELETE FROM chat_messages WHERE thread_id = ?", (tid,))
        if tid == 1:
            conn.execute(
                "UPDATE chat_threads SET title = 'Cuộc trò chuyện mới', updated_at = datetime('now') WHERE id = 1"
            )
            return True
        cur = conn.execute("DELETE FROM chat_threads WHERE id = ?", (tid,))
        return cur.rowcount > 0


def _row_to_chat_message(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    raw_actions = d.pop("actions_json", "[]")
    try:
        parsed = json.loads(raw_actions) if isinstance(raw_actions, str) and raw_actions else []
        d["actions"] = parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        d["actions"] = []
    return d


def add_chat_message(
    role: str,
    content: str,
    actions: list[dict] | None = None,
    tokens_used: int = 0,
    thread_id: int | None = None,
) -> int:
    clean_role = "assistant" if role == "assistant" else "user"
    clean_content = str(content or "")[:32000]
    actions_json = json.dumps(actions or [], ensure_ascii=False, default=str)
    eff_tid = int(thread_id) if (thread_id and int(thread_id) > 0) else 1
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        trow = conn.execute("SELECT id, title FROM chat_threads WHERE id = ?", (eff_tid,)).fetchone()
        if not trow:
            conn.execute(
                "INSERT INTO chat_threads (id, title) VALUES (?, 'Cuộc trò chuyện mới')",
                (eff_tid,),
            )
            cur_title = "Cuộc trò chuyện mới"
        else:
            cur_title = str(trow["title"] or "")

        cur = conn.execute(
            """INSERT INTO chat_messages (thread_id, role, content, actions_json, tokens_used)
               VALUES (?, ?, ?, ?, ?)""",
            (eff_tid, clean_role, clean_content, actions_json, max(0, int(tokens_used or 0))),
        )
        msg_id = cur.lastrowid

        if clean_role == "user" and (not cur_title or cur_title in _DEFAULT_THREAD_TITLES):
            new_title = _derive_thread_title(clean_content)
            conn.execute(
                "UPDATE chat_threads SET title = ?, updated_at = datetime('now') WHERE id = ?",
                (new_title, eff_tid),
            )
        else:
            conn.execute(
                "UPDATE chat_threads SET updated_at = datetime('now') WHERE id = ?",
                (eff_tid,),
            )

        conn.execute(
            """DELETE FROM chat_messages
               WHERE thread_id = ? AND id NOT IN (
                   SELECT id FROM chat_messages WHERE thread_id = ? ORDER BY id DESC LIMIT ?
               )""",
            (eff_tid, eff_tid, _MAX_CHAT_MESSAGES),
        )
        return msg_id


def list_chat_messages(limit: int = 50, thread_id: int | None = None) -> list[dict]:
    safe_limit = max(1, min(int(limit or 50), _MAX_CHAT_MESSAGES))
    eff_tid = int(thread_id) if (thread_id and int(thread_id) > 0) else 1
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
            (eff_tid, safe_limit),
        ).fetchall()
    return [_row_to_chat_message(r) for r in reversed(rows)]


def pop_last_assistant_reply(thread_id: int | None = None) -> str | None:
    """For 'Thử lại' (Regenerate): remove trailing assistant message(s) in `thread_id`
    and return the last user message content so it can be re-answered without duplicating user rows."""
    eff_tid = int(thread_id) if (thread_id and int(thread_id) > 0) else 1
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        rows = conn.execute(
            "SELECT id, role, content FROM chat_messages WHERE thread_id = ? ORDER BY id DESC LIMIT 6",
            (eff_tid,),
        ).fetchall()
        if not rows:
            return None
        to_delete: list[int] = []
        last_user_content: str | None = None
        for r in rows:
            if r["role"] == "assistant" and last_user_content is None:
                to_delete.append(int(r["id"]))
            elif r["role"] == "user":
                last_user_content = str(r["content"] or "")
                break
        for mid in to_delete:
            conn.execute("DELETE FROM chat_messages WHERE id = ?", (mid,))
        return last_user_content


def clear_chat_messages(thread_id: int | None = None) -> int:
    with connect() as conn:
        _ensure_chat_threads_schema(conn)
        if thread_id is not None and int(thread_id) > 0:
            tid = int(thread_id)
            cur = conn.execute("DELETE FROM chat_messages WHERE thread_id = ?", (tid,))
            conn.execute(
                "UPDATE chat_threads SET title = 'Cuộc trò chuyện mới', updated_at = datetime('now') WHERE id = ?",
                (tid,),
            )
            return cur.rowcount
        cur = conn.execute("DELETE FROM chat_messages")
        conn.execute("UPDATE chat_threads SET title = 'Cuộc trò chuyện mới', updated_at = datetime('now') WHERE id = 1")
        return cur.rowcount


# ---- assistant_memory (persistent personal memory for /chat & Telegram) ----

_MAX_ASSISTANT_MEMORY_CHARS = 6000


def _ensure_assistant_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS assistant_memory (
               id         INTEGER PRIMARY KEY CHECK (id = 1),
               content    TEXT    NOT NULL DEFAULT '',
               updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS todos (
               id           INTEGER PRIMARY KEY AUTOINCREMENT,
               title        TEXT    NOT NULL,
               due_note     TEXT    DEFAULT '',
               done         INTEGER NOT NULL DEFAULT 0,
               created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
               completed_at TEXT
           )"""
    )


def get_assistant_memory() -> dict | None:
    with connect() as conn:
        _ensure_assistant_tables(conn)
        row = conn.execute("SELECT * FROM assistant_memory WHERE id = 1").fetchone()
        return dict(row) if row else None


def set_assistant_memory(content: str, append: bool = True) -> dict:
    clean = str(content or "").strip()
    if append:
        prev = get_assistant_memory()
        if prev and prev.get("content"):
            clean = f"{prev['content']}\n{clean}".strip()
    if len(clean) > _MAX_ASSISTANT_MEMORY_CHARS:
        clean = clean[-_MAX_ASSISTANT_MEMORY_CHARS:]
    with connect() as conn:
        _ensure_assistant_tables(conn)
        conn.execute(
            """INSERT INTO assistant_memory (id, content, updated_at)
               VALUES (1, ?, datetime('now'))
               ON CONFLICT(id) DO UPDATE SET content = excluded.content,
                                             updated_at = excluded.updated_at""",
            (clean,),
        )
    return get_assistant_memory() or {"id": 1, "content": clean}


def clear_assistant_memory() -> bool:
    with connect() as conn:
        _ensure_assistant_tables(conn)
        cur = conn.execute("DELETE FROM assistant_memory WHERE id = 1")
        return cur.rowcount > 0


# ---- todos (everyday personal task checklist) ----

_MAX_TODOS = 300


def add_todo(title: str, due_note: str = "") -> dict:
    clean_title = str(title or "").strip()[:300]
    clean_due = str(due_note or "").strip()[:120]
    if not clean_title:
        raise ValueError("Nội dung việc cần làm không được để trống.")
    with connect() as conn:
        _ensure_assistant_tables(conn)
        cur = conn.execute(
            "INSERT INTO todos (title, due_note, done) VALUES (?, ?, 0)",
            (clean_title, clean_due),
        )
        tid = cur.lastrowid
        conn.execute(
            """DELETE FROM todos
               WHERE done = 1 AND id NOT IN (
                   SELECT id FROM todos ORDER BY done ASC, id DESC LIMIT ?
               )""",
            (_MAX_TODOS,),
        )
        row = conn.execute("SELECT * FROM todos WHERE id = ?", (tid,)).fetchone()
        d = dict(row)
        d["done"] = bool(d.get("done"))
        return d


def list_todos(include_done: bool = True, limit: int = 50) -> list[dict]:
    safe_lim = max(1, min(int(limit or 50), _MAX_TODOS))
    with connect() as conn:
        _ensure_assistant_tables(conn)
        q = "SELECT * FROM todos"
        if not include_done:
            q += " WHERE done = 0"
        q += " ORDER BY done ASC, id DESC LIMIT ?"
        rows = conn.execute(q, (safe_lim,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["done"] = bool(d.get("done"))
            out.append(d)
        return out


def set_todo_done(todo_id: int, done: bool = True) -> dict | None:
    with connect() as conn:
        _ensure_assistant_tables(conn)
        if done:
            cur = conn.execute(
                "UPDATE todos SET done = 1, completed_at = datetime('now') WHERE id = ?",
                (int(todo_id),),
            )
        else:
            cur = conn.execute(
                "UPDATE todos SET done = 0, completed_at = NULL WHERE id = ?",
                (int(todo_id),),
            )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM todos WHERE id = ?", (int(todo_id),)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["done"] = bool(d.get("done"))
        return d


def delete_todo(todo_id: int) -> bool:
    with connect() as conn:
        _ensure_assistant_tables(conn)
        cur = conn.execute("DELETE FROM todos WHERE id = ?", (int(todo_id),))
        return cur.rowcount > 0
