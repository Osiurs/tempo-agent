"""Build and register @tool handlers for every configured connector instance.

Strategy:
- For each connector row in DB, we register one tool spec PER operation the
  type supports, named like `telegram_send__3` (3 = connector id).
- The tool's description includes the human-readable connector name so the
  LLM can pick between e.g. "telegram_send__2" (personal bot) and
  "telegram_send__3" (team bot).
- The handler closes over the connector id and looks up credentials at
  call time (so re-saved creds take effect without re-registering).
"""
from __future__ import annotations

from typing import Any, Callable

from agent.tools import _registry, ToolSpec
from core import connectors as conn_db

from tools.connectors import mail, messaging, notion, github


# ---- operation registry: type → list of (base_name, func, description, params) ----

_OPS: dict[str, list[tuple[str, Callable, str, dict]]] = {
    "imap": [
        ("imap_list_inbox", mail.imap_list_inbox,
         "Liệt kê N mail mới nhất trong INBOX (chỉ metadata).",
         {"type": "object", "properties": {
             "limit": {"type": "integer", "default": 20},
             "unread_only": {"type": "boolean", "default": False},
         }}),
        ("imap_search", mail.imap_search,
         "Tìm mail trong INBOX. query dùng cú pháp IMAP, "
         "ví dụ: FROM \"boss@x.com\" hoặc SUBJECT \"report\".",
         {"type": "object", "properties": {
             "query": {"type": "string"},
             "limit": {"type": "integer", "default": 20},
         }, "required": ["query"]}),
        ("imap_read_message", mail.imap_read_message,
         "Đọc toàn bộ nội dung một mail (headers + body).",
         {"type": "object", "properties": {
             "message_id": {"type": "string"},
             "max_chars": {"type": "integer", "default": 4000},
         }, "required": ["message_id"]}),
    ],
    "smtp": [
        ("smtp_send_mail", mail.smtp_send_mail,
         "Gửi mail. to và cc là chuỗi địa chỉ cách nhau bởi dấu phẩy.",
         {"type": "object", "properties": {
             "to": {"type": "string"},
             "subject": {"type": "string"},
             "body": {"type": "string"},
             "cc": {"type": "string"},
             "body_html": {"type": "string"},
         }, "required": ["to", "subject", "body"]}),
    ],
    "telegram": [
        ("telegram_send_message", messaging.telegram_send,
         "Gửi text qua Telegram bot. chat_id bỏ trống để dùng default_chat_id.",
         {"type": "object", "properties": {
             "text": {"type": "string"},
             "chat_id": {"type": "string"},
             "parse_mode": {"type": "string", "enum": ["Markdown", "HTML"]},
         }, "required": ["text"]}),
    ],
    "discord_webhook": [
        ("discord_send", messaging.discord_send,
         "Gửi message vào Discord channel qua webhook (tối đa 2000 ký tự).",
         {"type": "object", "properties": {
             "content": {"type": "string"},
             "username": {"type": "string"},
         }, "required": ["content"]}),
    ],
    "slack_webhook": [
        ("slack_send", messaging.slack_send,
         "Gửi message vào Slack channel qua incoming webhook.",
         {"type": "object", "properties": {
             "text": {"type": "string"},
         }, "required": ["text"]}),
    ],
    "notion": [
        ("notion_create_page", notion.notion_create_page,
         "Tạo page Notion dưới một parent page đã share với integration.",
         {"type": "object", "properties": {
             "parent_page_id": {"type": "string"},
             "title": {"type": "string"},
             "body": {"type": "string", "default": ""},
         }, "required": ["parent_page_id", "title"]}),
        ("notion_query_database", notion.notion_query_database,
         "Query N row đầu của database. Trả về list row với property đã summarize.",
         {"type": "object", "properties": {
             "database_id": {"type": "string"},
             "page_size": {"type": "integer", "default": 20},
         }, "required": ["database_id"]}),
        ("notion_append_text", notion.notion_append_text,
         "Append một paragraph vào một page hoặc block Notion.",
         {"type": "object", "properties": {
             "block_id": {"type": "string"},
             "text": {"type": "string"},
         }, "required": ["block_id", "text"]}),
    ],
    "github": [
        ("github_list_issues", github.github_list_issues,
         "Liệt kê issue/PR của repo. repo dạng owner/name (bỏ trống để dùng default_repo).",
         {"type": "object", "properties": {
             "repo": {"type": "string"},
             "state": {"type": "string", "enum": ["open", "closed", "all"], "default": "open"},
             "limit": {"type": "integer", "default": 20},
         }}),
        ("github_create_issue", github.github_create_issue,
         "Tạo issue mới.",
         {"type": "object", "properties": {
             "title": {"type": "string"},
             "body": {"type": "string", "default": ""},
             "repo": {"type": "string"},
             "labels": {"type": "array", "items": {"type": "string"}},
         }, "required": ["title"]}),
        ("github_read_file", github.github_read_file,
         "Đọc file trong repo (hoặc liệt kê directory).",
         {"type": "object", "properties": {
             "path": {"type": "string"},
             "repo": {"type": "string"},
             "ref": {"type": "string", "default": "HEAD"},
             "max_chars": {"type": "integer", "default": 8000},
         }, "required": ["path"]}),
    ],
}


def _make_handler(func: Callable, connector_id: int) -> Callable[..., Any]:
    def handler(**kwargs):
        creds = conn_db.get_credentials(connector_id)
        if not creds:
            return {"ok": False, "error": f"Connector #{connector_id} không có credentials"}
        return func(creds, **kwargs)
    return handler


def _clear_previous() -> None:
    """Drop every tool previously added by this loader (name contains '__').

    Skip tools owned by other subsystems (MCP machine tools are `local_..__mN`;
    their lifecycle is driven by agent/mcp_bridge.py, not this loader).
    """
    for name in list(_registry.keys()):
        if "__" in name and not name.startswith("local_"):
            _registry.pop(name, None)


def register_all() -> None:
    """Called at startup (and any time a connector is added/removed)."""
    _clear_previous()
    try:
        rows = conn_db.list_connectors(enabled_only=True, include_credentials=False)
    except Exception:
        return
    for c in rows:
        ops = _OPS.get(c["type"], [])
        for base_name, func, desc, params in ops:
            name = f"{base_name}__{c['id']}"
            _registry[name] = ToolSpec(
                name=name,
                description=f"[{c['name']}] {desc}",
                parameters=params,
                handler=_make_handler(func, c["id"]),
                is_async=False,
            )
