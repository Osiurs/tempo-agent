"""File & everyday desktop ops — backed by the unified companion primitives and config allowlists."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path

from .. import companion
from ..config import Config, expand, path_allowed

_BINARY_DOC_EXTS = companion.BINARY_DOC_EXTS
_IMAGE_EXTS = companion.IMAGE_EXTS
_MAX_TEXT_BYTES = 262_144
_MAX_BINARY_DOC_BYTES = companion.MAX_BINARY_DOC_BYTES


def _is_secret_filename(p: Path) -> bool:
    return companion._is_secret_name(p.name)


def _read_roots(cfg: Config) -> list[Path]:
    return [expand(p) for p in (cfg.allow.read_paths or []) if str(p).strip()]


def _write_roots(cfg: Config) -> list[Path]:
    return [expand(p) for p in (cfg.allow.write_paths or []) if str(p).strip()]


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
        if ext in _BINARY_DOC_EXTS or ext in _IMAGE_EXTS:
            if st_size > _MAX_BINARY_DOC_BYTES:
                return {"ok": False, "error": f"Tệp tài liệu quá lớn ({st_size // 1024} KB, tối đa 8 MB)."}
            raw = target.read_bytes()
            out = {
                "ok": True,
                "path": str(target),
                "size": st_size,
                "encoding": "base64",
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }
            if ext in _IMAGE_EXTS:
                out["mime_type"] = companion._image_mime(ext)
            return out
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
    is_b64 = args.get("encoding") == "base64" and isinstance(args.get("content_b64"), str)
    if not raw_path:
        return {"ok": False, "error": "Thiếu path"}
    if content is None and not is_b64:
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
        if is_b64:
            raw = base64.b64decode(args["content_b64"], validate=False)
            if len(raw) > _MAX_BINARY_DOC_BYTES:
                return {"ok": False, "error": "Dữ liệu tệp vượt ngưỡng 8 MB."}
            target.write_bytes(raw)
            return {"ok": True, "path": str(target), "bytes": target.stat().st_size, "binary": True}
        target.write_text(str(content), encoding="utf-8")
    except Exception as e:
        return {"ok": False, "error": f"Không ghi được: {e}"}
    return {"ok": True, "path": str(target), "bytes": target.stat().st_size}


async def list_dir(cfg: Config, args: dict) -> dict:
    raw_path = args.get("path") or (cfg.allow.read_paths[0] if cfg.allow.read_paths else "")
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


async def search_files(cfg: Config, args: dict) -> dict:
    roots = _read_roots(cfg)
    if not roots:
        return {"ok": False, "error": "Chưa cấu hình allow.read_paths"}
    return companion._search_files(args, roots)


async def move_file(cfg: Config, args: dict) -> dict:
    src_raw = args.get("src") or ""
    dst_raw = args.get("dst") or ""
    if not src_raw or not dst_raw:
        return {"ok": False, "error": "Thiếu src hoặc dst"}
    src_p, dst_p = expand(src_raw), expand(dst_raw)
    if not path_allowed(src_p, cfg.allow.write_paths) or not path_allowed(dst_p, cfg.allow.write_paths):
        return {"ok": False, "error": "Cả src và dst phải nằm trong allow.write_paths"}
    return companion._move_file(args, _write_roots(cfg))


async def clipboard_read(cfg: Config, args: dict) -> dict:
    return await asyncio.to_thread(companion._clipboard_read)


async def clipboard_write(cfg: Config, args: dict) -> dict:
    return await asyncio.to_thread(companion._clipboard_write, args)


async def open_url(cfg: Config, args: dict) -> dict:
    return await asyncio.to_thread(companion._open_url, args)


async def open_file(cfg: Config, args: dict) -> dict:
    # open_file may target a file or a folder; allow both read and write roots.
    roots = _read_roots(cfg) + _write_roots(cfg)
    return await asyncio.to_thread(companion._open_file, args, roots)

