"""File ops — read_file, write_file, list_dir. All gated by config allowlists."""
from __future__ import annotations

from pathlib import Path

from ..config import Config, expand, path_allowed


async def read_file(cfg: Config, args: dict) -> dict:
    raw_path = args.get("path") or ""
    max_bytes = int(args.get("max_bytes") or 65536)
    if not raw_path:
        return {"ok": False, "error": "Thiếu path"}
    target = expand(raw_path)
    if not path_allowed(target, cfg.allow.read_paths):
        return {"ok": False, "error": "Path không nằm trong allow.read_paths"}
    if not target.exists():
        return {"ok": False, "error": "File không tồn tại"}
    if not target.is_file():
        return {"ok": False, "error": "Path không phải file"}
    try:
        data = target.read_bytes()[:max_bytes]
        text = data.decode("utf-8", errors="replace")
    except Exception as e:
        return {"ok": False, "error": f"Không đọc được: {e}"}
    return {"ok": True, "path": str(target), "size": target.stat().st_size, "content": text}


async def write_file(cfg: Config, args: dict) -> dict:
    raw_path = args.get("path") or ""
    content = args.get("content")
    overwrite = bool(args.get("overwrite"))
    if not raw_path:
        return {"ok": False, "error": "Thiếu path"}
    if content is None:
        return {"ok": False, "error": "Thiếu content"}
    target = expand(raw_path)
    if not path_allowed(target, cfg.allow.write_paths):
        return {"ok": False, "error": "Path không nằm trong allow.write_paths"}
    if target.exists() and not overwrite:
        return {"ok": False, "error": "File đã tồn tại. Gửi overwrite=true nếu muốn ghi đè."}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except Exception as e:
        return {"ok": False, "error": f"Không ghi được: {e}"}
    return {"ok": True, "path": str(target), "bytes": target.stat().st_size}


async def list_dir(cfg: Config, args: dict) -> dict:
    raw_path = args.get("path") or ""
    pattern = args.get("pattern") or "*"
    if not raw_path:
        return {"ok": False, "error": "Thiếu path"}
    target = expand(raw_path)
    if not path_allowed(target, cfg.allow.read_paths):
        return {"ok": False, "error": "Path không nằm trong allow.read_paths"}
    if not target.exists() or not target.is_dir():
        return {"ok": False, "error": "Không phải directory"}
    try:
        entries = []
        for p in sorted(target.glob(pattern))[:500]:
            try:
                stat = p.stat()
                entries.append({
                    "name": p.name,
                    "type": "dir" if p.is_dir() else "file",
                    "size": stat.st_size if p.is_file() else None,
                })
            except OSError:
                continue
    except Exception as e:
        return {"ok": False, "error": f"Không liệt kê được: {e}"}
    return {"ok": True, "path": str(target), "entries": entries}
