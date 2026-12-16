"""Tool registry — decorator-based, lazy-loaded.

Tools register themselves via @tool decorator. Discovery happens on import.
"""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict           # JSON schema
    handler: Callable[..., Awaitable[Any] | Any]
    is_async: bool


_registry: dict[str, ToolSpec] = {}


def tool(name: str, description: str, parameters: dict):
    """Register a function as a tool."""
    def wrapper(fn):
        _registry[name] = ToolSpec(
            name=name,
            description=description,
            parameters=parameters,
            handler=fn,
            is_async=inspect.iscoroutinefunction(fn),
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
    from tools import file_ops, notification, http_tools  # noqa: F401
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
