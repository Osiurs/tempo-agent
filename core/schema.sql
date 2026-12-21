-- Tempo Agent database schema
-- SQLite 3.35+

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    description TEXT    DEFAULT '',
    time_window TEXT,                -- Optional JSON: {"start":"HH:MM","end":"HH:MM","days":[1..7]}. NULL = always active (24/7)
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS activities (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id      INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    name            TEXT    NOT NULL,
    description     TEXT    DEFAULT '',
    trigger_type    TEXT    NOT NULL DEFAULT 'manual',   -- 'schedule' | 'event' | 'manual'
    trigger_config  TEXT    NOT NULL DEFAULT '{}',       -- JSON
    prompt          TEXT    NOT NULL,
    tools           TEXT    NOT NULL DEFAULT '[]',       -- JSON array of tool names
    conditions      TEXT    NOT NULL DEFAULT '{}',       -- JSON
    enabled         INTEGER NOT NULL DEFAULT 1,
    max_retries     INTEGER NOT NULL DEFAULT 3,
    timeout_seconds INTEGER NOT NULL DEFAULT 300,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_activities_profile ON activities(profile_id);
CREATE INDEX IF NOT EXISTS idx_activities_enabled ON activities(enabled);

CREATE TABLE IF NOT EXISTS executions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id  INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    started_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at  TEXT,
    status       TEXT    NOT NULL DEFAULT 'running',  -- running|success|failed|timeout|skipped
    input        TEXT,
    output       TEXT,
    error        TEXT,
    tokens_used  INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_executions_activity ON executions(activity_id);
CREATE INDEX IF NOT EXISTS idx_executions_started ON executions(started_at);

CREATE TABLE IF NOT EXISTS action_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id INTEGER NOT NULL REFERENCES executions(id) ON DELETE CASCADE,
    tool_name    TEXT    NOT NULL,
    arguments    TEXT,
    result       TEXT,
    duration_ms  INTEGER,
    timestamp    TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_action_execution ON action_history(execution_id);

-- Runtime-editable settings (LLM provider, API key, model, ...).
-- Values stored as plain text; overrides .env on process start.
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Connectors: 1 row = 1 configured external service (IMAP, SMTP, Telegram, ...).
-- credentials column holds Fernet-encrypted JSON of the type's field values.
CREATE TABLE IF NOT EXISTS connectors (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    type        TEXT    NOT NULL,          -- e.g. 'imap', 'smtp', 'telegram'
    name        TEXT    NOT NULL,          -- user-chosen label
    credentials BLOB    NOT NULL,          -- Fernet-encrypted JSON
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_connectors_type ON connectors(type);
CREATE INDEX IF NOT EXISTS idx_connectors_enabled ON connectors(enabled);

-- Machines: user's own computers paired as MCP servers.
-- Each paired machine runs the `tempo-local` companion, which connects out
-- via WebSocket. Only paired-and-online machines can serve tool calls.
CREATE TABLE IF NOT EXISTS machines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL,          -- user-chosen label ("Home MacBook")
    token           TEXT    NOT NULL UNIQUE,   -- long-lived bearer token stored on the machine
    pair_code       TEXT    UNIQUE,            -- one-time code; NULL once consumed
    pair_expires_at TEXT,                      -- when pair_code stops working
    platform        TEXT    DEFAULT '',        -- 'darwin' | 'linux' | 'win32' (reported by companion)
    hostname        TEXT    DEFAULT '',        -- machine hostname (reported by companion)
    tools_json      TEXT    DEFAULT '[]',      -- cached tool list from last connection
    last_seen_at    TEXT,                      -- last time we received a message
    enabled         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_machines_token ON machines(token);
CREATE INDEX IF NOT EXISTS idx_machines_pair_code ON machines(pair_code);

-- Offline queue for paired machines: stores notifications & Server-generated files
-- while the user's PC is turned off, auto-delivering as soon as it reconnects.
CREATE TABLE IF NOT EXISTS machine_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id   INTEGER NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
    tool_name    TEXT    NOT NULL,
    arguments    TEXT    NOT NULL DEFAULT '{}',
    status       TEXT    NOT NULL DEFAULT 'queued', -- queued | delivered | failed
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    delivered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_machine_queue_pending ON machine_queue(machine_id, status, id ASC);

-- Per-activity short-term memory to avoid duplicate alerts/summaries across runs.
CREATE TABLE IF NOT EXISTS activity_memory (
    activity_id INTEGER PRIMARY KEY REFERENCES activities(id) ON DELETE CASCADE,
    content     TEXT    NOT NULL DEFAULT '',
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Human-in-the-loop draft approvals before sending external messages/emails.
CREATE TABLE IF NOT EXISTS pending_approvals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id   INTEGER REFERENCES activities(id) ON DELETE CASCADE,
    execution_id  INTEGER REFERENCES executions(id) ON DELETE SET NULL,
    tool_name     TEXT    NOT NULL,
    arguments     TEXT    NOT NULL DEFAULT '{}',
    preview_text  TEXT    NOT NULL DEFAULT '',
    status        TEXT    NOT NULL DEFAULT 'pending', -- pending | approved | rejected | failed
    result        TEXT,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    decided_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_status ON pending_approvals(status, id DESC);

-- In-app & browser notification center (bridges desktop_notify / alerts in Docker/Cloud).
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT    NOT NULL,
    body        TEXT    NOT NULL DEFAULT '',
    level       TEXT    NOT NULL DEFAULT 'info',  -- info | success | warning | error
    source      TEXT    NOT NULL DEFAULT 'agent', -- agent | alert | budget | approval
    activity_id INTEGER REFERENCES activities(id) ON DELETE SET NULL,
    is_read     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications(is_read, id DESC);

-- Conversational Assistant threads & chat history (multi-conversation support).
CREATE TABLE IF NOT EXISTS chat_threads (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT    NOT NULL DEFAULT 'Cuộc trò chuyện mới',
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id    INTEGER NOT NULL DEFAULT 1,
    role         TEXT    NOT NULL,          -- 'user' | 'assistant'
    content      TEXT    NOT NULL DEFAULT '',
    actions_json TEXT    NOT NULL DEFAULT '[]',
    tokens_used  INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_created ON chat_messages(created_at);
CREATE INDEX IF NOT EXISTS idx_chat_messages_thread ON chat_messages(thread_id, id);

-- Long-term personal memory for the Conversational Assistant (/chat & 2-way Telegram).
CREATE TABLE IF NOT EXISTS assistant_memory (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    content    TEXT    NOT NULL DEFAULT '',
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Everyday personal checklist / to-do items managed via Assistant or Web.
CREATE TABLE IF NOT EXISTS todos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT    NOT NULL,
    due_note     TEXT    DEFAULT '',
    done         INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_todos_done ON todos(done, id DESC);
