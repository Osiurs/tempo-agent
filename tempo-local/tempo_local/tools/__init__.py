"""Tools exposed to Tempo via MCP.

Each tool is a plain function taking (config, arguments_dict) → result_dict.
The MCP server (`tempo_local.server`) discovers them from TOOLS below.
"""
from __future__ import annotations

from typing import Any, Callable

from . import fs, shell, notify


# One tool entry = (name, description, input schema, handler)
TOOLS: list[dict[str, Any]] = [
    {
        "name": "shell_run",
        "description": "Chạy một lệnh shell trên máy local. Chỉ các prefix trong allow.shell_allow được chấp nhận.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
            },
            "required": ["command"],
        },
        "handler": shell.shell_run,
    },
    {
        "name": "read_file",
        "description": "Đọc file text (tối đa 64KB) nếu path nằm trong allow.read_paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_bytes": {"type": "integer", "default": 65536},
            },
            "required": ["path"],
        },
        "handler": fs.read_file,
    },
    {
        "name": "write_file",
        "description": "Ghi text vào file nếu path nằm trong allow.write_paths. Tự tạo thư mục cha.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["path", "content"],
        },
        "handler": fs.write_file,
    },
    {
        "name": "list_dir",
        "description": "Liệt kê files trong một directory (giới hạn 500 entry).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "pattern": {"type": "string", "default": "*"},
            },
            "required": ["path"],
        },
        "handler": fs.list_dir,
    },
    {
        "name": "desktop_notify",
        "description": "Hiện thông báo toast trên máy local.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["title"],
        },
        "handler": notify.desktop_notify,
    },
]


def by_name() -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in TOOLS}


def public_specs() -> list[dict[str, Any]]:
    """Trim the handler reference before sending to Tempo."""
    return [
        {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
        for t in TOOLS
    ]
