"""Tool registry — decorator-based, lazy-loaded.

Tools register themselves via @tool decorator. Discovery happens on import.
"""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


FRIENDLY_TOOL_LABELS: dict[str, tuple[str, str]] = {
    # Built-in system & web tools
    "read_file":              ("Đọc file dữ liệu", "Tủ ghi chú Tempo (Web)"),
    "write_file":             ("Lưu vào Tủ ghi chú Tempo (trên Web)", "Tủ ghi chú Tempo (Web)"),
    "list_directory":         ("Xem danh sách Tủ tệp Tempo (Web)", "Tủ ghi chú Tempo (Web)"),
    "search_files":           ("Tìm tệp trong Tủ tệp Tempo (Web)", "Tủ ghi chú Tempo (Web)"),
    "create_office_document": ("Tạo tệp Word / Excel trên Server", "Tài liệu Văn phòng"),
    "http_get":               ("Truy cập trang web / API", "Web & Tin tức"),
    "http_post_json":         ("Gửi dữ liệu Web (POST)", "Web & Tin tức"),
    "rss_fetch":              ("Đọc tin tức RSS", "Web & Tin tức"),
    "web_read_page":          ("Đọc nội dung trang web", "Web & Tin tức"),
    "web_search":             ("Tìm kiếm thông tin trên mạng", "Web & Tin tức"),
    "weather_forecast":       ("Xem dự báo thời tiết", "Đời sống"),
    "calculate":              ("Tính toán số liệu chính xác", "Đời sống"),
    "todo_manage":            ("Quản lý danh sách việc cần làm", "Đời sống"),
    "schedule_task":          ("Đặt lịch nhắc & hẹn giờ tự động", "Đời sống"),
    "list_scheduled_tasks":   ("Xem các lịch nhắc đang có", "Đời sống"),
    "toggle_scheduled_task":  ("Bật / Tắt lịch nhắc tự động", "Đời sống"),
    "remember_info":          ("Ghi nhớ thông tin cho lần sau", "Trí nhớ"),
    "recall_info":            ("Xem lại thông tin đã nhớ", "Trí nhớ"),
    "log_message":            ("Ghi chú vào nhật ký", "Hệ thống"),
    "desktop_notify":         ("Hiện thông báo màn hình", "Thông báo"),
    # Email (IMAP / SMTP)
    "imap_list_inbox":        ("Xem hộp thư đến Email", "Email"),
    "imap_search":            ("Tìm kiếm Email", "Email"),
    "imap_read_message":      ("Đọc nội dung Email", "Email"),
    "smtp_send_mail":         ("Gửi Email", "Email"),
    # Messaging connectors
    "telegram_send_message":  ("Gửi tin nhắn Telegram", "Nhắn tin"),
    "discord_send":           ("Gửi tin nhắn Discord", "Nhắn tin"),
    "slack_send":             ("Gửi tin nhắn Slack", "Nhắn tin"),
    # Notion & GitHub connectors
    "notion_create_page":     ("Tạo trang Notion", "Notion & GitHub"),
    "notion_query_database":  ("Đọc bảng dữ liệu Notion", "Notion & GitHub"),
    "notion_append_text":     ("Ghi thêm vào trang Notion", "Notion & GitHub"),
    "github_list_issues":     ("Xem danh sách Issue GitHub", "Notion & GitHub"),
    "github_create_issue":    ("Tạo Issue trên GitHub", "Notion & GitHub"),
    "github_read_file":       ("Đọc file trên GitHub", "Notion & GitHub"),
    # Paired local computer (tempo-local MCP)
    "local_shell_run":        ("Chạy lệnh trên máy cá nhân", "Máy cá nhân"),
    "local_read_file":        ("Đọc tệp trên Máy tính của bạn", "Máy cá nhân"),
    "local_write_file":       ("Lưu thành tệp trên Máy tính của bạn", "Máy cá nhân"),
    "local_list_dir":         ("Xem thư mục trên Máy tính của bạn", "Máy cá nhân"),
    "local_search_files":     ("Tìm kiếm tệp trên Máy tính của bạn", "Máy cá nhân"),
    "local_move_file":        ("Sắp xếp / Di chuyển tệp trên Máy tính", "Máy cá nhân"),
    "local_clipboard_read":   ("Đọc văn bản vừa copy (Clipboard)", "Máy cá nhân"),
    "local_clipboard_write":  ("Chép kết quả vào Clipboard máy bạn", "Máy cá nhân"),
    "local_open_url":         ("Mở trang web trên Máy tính của bạn", "Máy cá nhân"),
    "local_open_file":        ("Mở tệp / thư mục trên Máy tính của bạn", "Máy cá nhân"),
    "local_desktop_notify":   ("Hiện thông báo trên Máy tính của bạn", "Máy cá nhân"),
    "local_notify":           ("Báo thông báo máy cá nhân", "Máy cá nhân"),
}


def friendly_tool_label(name: str) -> str:
    """Return a non-technical Vietnamese label for any tool identifier."""
    clean = (name or "").strip()
    if clean in FRIENDLY_TOOL_LABELS:
        return FRIENDLY_TOOL_LABELS[clean][0]
    # Strip legacy __1 / __m2 suffix if present
    base = clean.split("__", 1)[0]
    if base in FRIENDLY_TOOL_LABELS:
        return FRIENDLY_TOOL_LABELS[base][0]
    if base.startswith("local_"):
        return "Công cụ máy cá nhân: " + base[6:].replace("_", " ")
    return clean.replace("_", " ").strip().capitalize() or clean


def friendly_tool_category(name: str) -> str:
    clean = (name or "").strip().split("__", 1)[0]
    if clean in FRIENDLY_TOOL_LABELS:
        return FRIENDLY_TOOL_LABELS[clean][1]
    if clean.startswith("local_"):
        return "Máy cá nhân"
    return "Khác"


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict           # JSON schema
    handler: Callable[..., Awaitable[Any] | Any]
    is_async: bool
    label: str = ""
    category: str = ""

    def __post_init__(self) -> None:
        if not self.label:
            self.label = friendly_tool_label(self.name)
        if not self.category:
            self.category = friendly_tool_category(self.name)


_registry: dict[str, ToolSpec] = {}


def tool(name: str, description: str, parameters: dict, label: str = "", category: str = ""):
    """Register a function as a tool."""
    def wrapper(fn):
        _registry[name] = ToolSpec(
            name=name,
            description=description,
            parameters=parameters,
            handler=fn,
            is_async=inspect.iscoroutinefunction(fn),
            label=label or friendly_tool_label(name),
            category=category or friendly_tool_category(name),
        )
        return fn
    return wrapper


def get_tool(name: str) -> ToolSpec | None:
    return _registry.get(name)


def list_tools() -> list[ToolSpec]:
    return list(_registry.values())


def get_schemas(names: list[str] | None = None) -> list[dict]:
    """Get tool schemas in OpenAI function format."""
    specs = _registry.values() if names is None else [_registry[n] for n in names if n in _registry]
    return [
        {"name": s.name, "description": s.description, "parameters": s.parameters}
        for s in specs
    ]


async def execute(name: str, arguments: dict | None = None) -> Any:
    spec = _registry.get(name)
    if spec is None:
        raise ValueError(f"Unknown tool: {name}")
    if arguments is None:
        kwargs: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        kwargs = dict(arguments)
    else:
        raise ValueError(f"Tham số gọi công cụ '{name}' phải là đối tượng JSON (object).")
    if spec.is_async:
        return await spec.handler(**kwargs)
    return await asyncio.to_thread(spec.handler, **kwargs)


def load_builtin_tools() -> None:
    """Import built-in tools to trigger @tool decoration. Call once at startup."""
    # Lazy imports keep memory low until needed
    from tools import file_ops, notification, http_tools, memory, everyday  # noqa: F401
    # Pure tools that need no connector configuration:
    from tools.connectors import rss  # noqa: F401
    # Connector-backed tools — register wrappers for every configured instance:
    from tools.connectors import loader
    loader.register_all()
    # MCP machine tools — stubs from the last known cache, so the activity-form
    # picker shows them even while a machine is offline.
    try:
        from agent import mcp_bridge
        mcp_bridge.register_cached_tools_from_db()
    except Exception:
        pass
