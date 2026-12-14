"""File operation tools."""
from __future__ import annotations

from pathlib import Path

from agent.tools import tool


@tool(
    name="read_file",
    description="Read the contents of a text file. Returns the file's content as a string.",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute or relative file path"},
            "max_bytes": {"type": "integer", "description": "Max bytes to read (default 100000)",
                          "default": 100000},
        },
        "required": ["path"],
    },
)
def read_file(path: str, max_bytes: int = 100_000) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        return {"ok": False, "error": f"File not found: {path}"}
    if not p.is_file():
        return {"ok": False, "error": f"Not a file: {path}"}
    data = p.read_bytes()[:max_bytes]
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        content = data.decode("utf-8", errors="replace")
    return {"ok": True, "content": content, "bytes_read": len(data), "truncated": len(data) == max_bytes}


@tool(
    name="write_file",
    description="Write text to a file. Creates parent directories if needed. Overwrites existing.",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "append": {"type": "boolean", "default": False},
        },
        "required": ["path", "content"],
    },
)
def write_file(path: str, content: str, append: bool = False) -> dict:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with p.open(mode, encoding="utf-8") as f:
        f.write(content)
    return {"ok": True, "path": str(p), "bytes_written": len(content.encode("utf-8"))}


@tool(
    name="list_directory",
    description="List files in a directory. Returns an array of entries with name, type, size.",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "pattern": {"type": "string", "description": "Optional glob pattern (e.g. '*.txt')"},
        },
        "required": ["path"],
    },
)
def list_directory(path: str, pattern: str | None = None) -> dict:
    p = Path(path).expanduser()
    if not p.exists() or not p.is_dir():
        return {"ok": False, "error": f"Not a directory: {path}"}
    entries = p.glob(pattern) if pattern else p.iterdir()
    result = []
    for e in sorted(entries):
        try:
            result.append({
                "name": e.name,
                "type": "dir" if e.is_dir() else "file",
                "size": e.stat().st_size if e.is_file() else None,
            })
        except OSError:
            continue
    return {"ok": True, "entries": result, "count": len(result)}
