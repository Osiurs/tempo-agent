"""Tools exposed to Tempo via MCP.

Each tool is a plain function taking (config, arguments_dict) → result_dict.
The MCP server (`tempo_local.server`) discovers them from TOOLS below.
"""
from __future__ import annotations

from typing import Any, Callable

from .. import companion
from . import fs, shell, notify

_COMPANION_SPECS = {t["name"]: t for t in companion.TOOLS_SPEC}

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
    {**_COMPANION_SPECS["read_file"], "handler": fs.read_file},
    {**_COMPANION_SPECS["write_file"], "handler": fs.write_file},
    {**_COMPANION_SPECS["list_dir"], "handler": fs.list_dir},
    {**_COMPANION_SPECS["search_files"], "handler": fs.search_files},
    {**_COMPANION_SPECS["move_file"], "handler": fs.move_file},
    {**_COMPANION_SPECS["clipboard_read"], "handler": fs.clipboard_read},
    {**_COMPANION_SPECS["clipboard_write"], "handler": fs.clipboard_write},
    {**_COMPANION_SPECS["open_url"], "handler": fs.open_url},
    {**_COMPANION_SPECS["open_file"], "handler": fs.open_file},
    {**_COMPANION_SPECS["desktop_notify"], "handler": notify.desktop_notify},
]


def by_name() -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in TOOLS}


def public_specs() -> list[dict[str, Any]]:
    """Trim the handler reference before sending to Tempo."""
    return [
        {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
        for t in TOOLS
    ]
