"""File ops — read_file, write_file, list_dir. All gated by config allowlists."""
from __future__ import annotations

import base64
from pathlib import Path

from ..config import Config, expand, path_allowed

_BINARY_DOC_EXTS = {".docx", ".xlsx", ".pptx", ".pdf"}
_MAX_TEXT_BYTES = 262_144
_MAX_BINARY_DOC_BYTES = 4 * 1024 * 1024


def _is_secret_filename(p: Path) -> bool:
    low = p.name.lower()
    return low.startswith(".env") or low.endswith(".key")


async def read_file(cfg: Config, args: dict) -> dict:
    raw_path = args.get("path") or ""
    if not raw_path:
        return {"ok": False, "error": "Thiếu path"}
    target = expand(raw_path)
    if _is_secret_filename(target):
        return {"ok": False, "error": "Không được phép thao tác với tệp khoá bảo mật (.env / .key)."}
    if not path_allowed(target, cfg.allow.read_paths):
        return {"ok": False, "error": "Path không nằm trong allow.read_paths"}
    if not target.exists():
        return {"ok": False, "error": "File không tồn tại"}
    if not target.is_file():
        return {"ok": False, "error": "Path không phải file"}
    try:
        st_size = target.stat().st_size
        ext = target.suffix.lower()
        if ext in _BINARY_DOC_EXTS:
            if st_size > _MAX_BINARY_DOC_BYTES:
                return {"ok": False, "error": f"Tệp tài liệu quá lớn ({st_size // 1024} KB, tối đa 4 MB)."}
            raw = target.read_bytes()
            return {
                "ok": True,
                "path": str(target),
                "size": st_size,
                "encoding": "base64",
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }
        max_bytes = max(1, min(int(args.get("max_bytes") or 65536), _MAX_TEXT_BYTES))
        with target.open("rb") as fp:
            data = fp.read(max_bytes)
        text = data.decode("utf-8", errors="replace")
    except Exception as e:
        return {"ok": False, "error": f"Không đọc được: {e}"}
    return {"ok": True, "path": str(target), "size": st_size, "content": text}


async def write_file(cfg: Config, args: dict) -> dict:
    raw_path = args.get("path") or ""
    content = args.get("content")
    overwrite = bool(args.get("overwrite"))
    if not raw_path:
        return {"ok": False, "error": "Thiếu path"}
    if content is None:
        return {"ok": False, "error": "Thiếu content"}
    target = expand(raw_path)
    if _is_secret_filename(target):
        return {"ok": False, "error": "Không được phép thao tác với tệp khoá bảo mật (.env / .key)."}
    if not path_allowed(target, cfg.allow.write_paths):
        return {"ok": False, "error": "Path không nằm trong allow.write_paths"}
    if target.exists() and not overwrite:
        return {"ok": False, "error": "File đã tồn tại. Gửi overwrite=true nếu muốn ghi đè."}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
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
            if _is_secret_filename(p):
                continue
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
