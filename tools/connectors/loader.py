"""Build and register @tool handlers for the configured connectors.

Strategy (v2):
- One tool per (type, operation) pair — NOT per connector instance. So the
  LLM sees `telegram_send_message` once, regardless of how many Telegram
  bots are configured.
- Each tool takes an optional `connector_id` arg to pick which account to
  use. If omitted and only one connector of that type is configured, the
  bridge picks it automatically; with multiple it returns an error naming
  the available ids.
- The handler looks up credentials at call time so re-saved creds take
  effect without re-registering tools.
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
         "Tạo trang Notion mới dưới một trang gốc (chấp nhận cả URL trang Notion hoặc ID; bỏ trống parent_page_id để dùng trang mặc định đã cài).",
         {"type": "object", "properties": {
             "parent_page_id": {"type": "string", "description": "ID hoặc URL trang Notion gốc (bỏ trống nếu đã đặt trang mặc định)"},
             "title": {"type": "string"},
             "body": {"type": "string", "default": ""},
         }, "required": ["title"]}),
        ("notion_query_database", notion.notion_query_database,
         "Đọc N dòng đầu của bảng dữ liệu (database) Notion. database_id chấp nhận cả link URL hoặc ID.",
         {"type": "object", "properties": {
             "database_id": {"type": "string"},
             "page_size": {"type": "integer", "default": 20},
         }, "required": ["database_id"]}),
        ("notion_append_text", notion.notion_append_text,
         "Ghi thêm một đoạn văn vào trang hoặc block Notion (block_id chấp nhận cả URL hoặc ID; bỏ trống để dùng trang mặc định).",
         {"type": "object", "properties": {
             "block_id": {"type": "string"},
             "text": {"type": "string"},
         }, "required": ["text"]}),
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


def _inject_connector_id_prop(schema: dict) -> dict:
    out = dict(schema or {"type": "object", "properties": {}})
    props = dict(out.get("properties") or {})
    if "connector_id" not in props:
        props["connector_id"] = {
            "type": "integer",
            "description": "ID của kết nối muốn dùng (xem trong trang Connectors). "
                           "Bỏ qua nếu chỉ có 1 kết nối của loại này — hệ thống tự chọn.",
        }
    out["properties"] = props
    return out


def _make_universal_handler(ctype: str, func: Callable) -> Callable[..., Any]:
    def handler(**kwargs):
        connector_id = kwargs.pop("connector_id", None)
        if connector_id is None:
            matches = conn_db.list_by_type(ctype, enabled_only=True)
            if len(matches) == 0:
                return {"ok": False,
                        "error": f"Chưa có kết nối '{ctype}' nào. Vào trang Connectors để thêm."}
            if len(matches) == 1:
                connector_id = matches[0]["id"]
            else:
                ids = [m["id"] for m in matches]
                return {"ok": False,
                        "error": f"Có {len(matches)} kết nối '{ctype}'. "
                                 f"Thêm `connector_id` vào args để chọn (các id: {ids})."}
        creds = conn_db.get_credentials(connector_id)
        if not creds:
            return {"ok": False, "error": f"Connector #{connector_id} không có credentials"}
        return func(creds, **kwargs)
    return handler


def _clear_previous() -> None:
    """Drop every tool previously added by this loader.

    Tool names registered here are the base op names (`imap_list_inbox`,
    `telegram_send_message`, ...). MCP machine tools (`local_*`) belong to a
    different subsystem — leave them alone.
    """
    all_op_names = {base for ops in _OPS.values() for (base, *_rest) in ops}
    for name in list(_registry.keys()):
        if name in all_op_names:
            _registry.pop(name, None)
        # Legacy per-instance names from before the v2 refactor:
        elif "__" in name and not name.startswith("local_"):
            base = name.split("__", 1)[0]
            if base in all_op_names:
                _registry.pop(name, None)


def register_all() -> None:
    """Called at startup (and any time a connector is added/removed).

    Registers one tool per (type, operation) across all configured connector
    types. Even with zero configured connectors of a type, the tool is
    registered — its handler will say "chưa có kết nối" at call time, so the
    activity-form picker can offer the capability consistently.
    """
    _clear_previous()
    for ctype, ops in _OPS.items():
        for base_name, func, desc, params in ops:
            _registry[base_name] = ToolSpec(
                name=base_name,
                description=desc,
                parameters=_inject_connector_id_prop(params),
                handler=_make_universal_handler(ctype, func),
                is_async=False,
            )
