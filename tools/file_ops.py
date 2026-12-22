"""File operation tools — sandboxed to the storage directory by default."""
from __future__ import annotations

import os
from pathlib import Path

from agent.tools import tool
from core.config import config


def _storage_root() -> Path:
    config.ensure_storage()
    return Path(config.database_path).expanduser().resolve().parent


def _protected_db_files() -> set[Path]:
    db_file = Path(config.database_path).expanduser().resolve()
    files = {
        db_file,
        Path(f"{db_file}-wal"),
        Path(f"{db_file}-shm"),
        Path(f"{db_file}-journal"),
        db_file.parent / ".fernet.key",
    }
    override_kf = (os.getenv("FERNET_KEY_FILE") or "").strip()
    if override_kf:
        try:
            files.add(Path(override_kf).expanduser().resolve())
        except OSError:
            pass
    return files


def _is_protected_secret_file(candidate: Path) -> bool:
    name_low = candidate.name.lower()
    if candidate in _protected_db_files():
        return True
    if name_low.startswith(".env") or name_low == ".fernet.key" or name_low.endswith(".key"):
        return True
    return False


def _resolve_safe_path(raw_path: str) -> tuple[Path | None, str | None]:
    """Resolve `raw_path` and verify it stays inside allowed directories.

    - Relative paths that aren't already rooted at an allowed folder (e.g. "notes.txt")
      are placed neatly inside the storage folder so non-technical prompts work out of the box.
    - Direct access to tempo.db*, .fernet.key / *.key, or .env files is always blocked.
    """
    raw = (raw_path or "").strip()
    if not raw:
        return None, "Thiếu đường dẫn file (path)."

    storage_dir = _storage_root()
    extra_raw = (config.file_allow_paths or "").strip()
    unrestricted = extra_raw == "*"

    allowed_roots = [storage_dir]
    if extra_raw and not unrestricted:
        for item in extra_raw.split(","):
            item = item.strip()
            if item:
                allowed_roots.append(Path(os.path.expandvars(item)).expanduser().resolve())

    expanded = Path(os.path.expandvars(raw)).expanduser()
    try:
        candidate = expanded.resolve()
    except (OSError, RuntimeError) as exc:
        return None, f"Đường dẫn không hợp lệ: {exc}"

    def _inside_allowed(target: Path) -> bool:
        if unrestricted:
            return True
        for root in allowed_roots:
            if target == root or root in target.parents:
                return True
        return False

    # Friendly convenience: if user/LLM passed a bare relative path like "notes/today.txt"
    # (without "../" escaping), anchor it inside storage_dir automatically.
    if not _inside_allowed(candidate) and not expanded.is_absolute() and ".." not in expanded.parts:
        candidate = (storage_dir / expanded).resolve()

    if _is_protected_secret_file(candidate):
        return None, "Vì lý do bảo mật, không được đọc hoặc ghi đè lên file cơ sở dữ liệu hệ thống, khoá mã hoá (.key) và file cấu hình mật (.env)."

    if not _inside_allowed(candidate):
        return (
            None,
            f"Vì lý do an toàn, chỉ cho phép thao tác file bên trong thư mục dữ liệu ({storage_dir}).",
        )

    return candidate, None


@tool(
    name="read_file",
    description=(
        "Đọc nội dung file văn bản hoặc tài liệu (.docx, .xlsx, .pptx, .pdf, .md, .txt...) "
        "trong Tủ ghi chú & Tệp trên Web Server của Tempo (đối với tệp trên Máy tính cá nhân của người dùng, hãy dùng `local_read_file`)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Đường dẫn file (vd: './storage/notes.txt' hoặc 'bao-cao.docx')"},
            "max_bytes": {"type": "integer", "description": "Số byte tối đa đọc (mặc định 100000)",
                          "default": 100000},
        },
        "required": ["path"],
    },
)
def read_file(path: str, max_bytes: int = 100_000) -> dict:
    p, err = _resolve_safe_path(path)
    if err or p is None:
        return {"ok": False, "error": err}
    if not p.exists():
        return {"ok": False, "error": f"Không tìm thấy file: {path}"}
    if not p.is_file():
        return {"ok": False, "error": f"Đường dẫn không phải là file: {path}"}

    from tools.doc_reader import MAX_BINARY_DOC_BYTES, extract_document_bytes, is_binary_document_path
    if is_binary_document_path(p):
        st_size = p.stat().st_size
        if st_size > MAX_BINARY_DOC_BYTES:
            return {
                "ok": False,
                "error": f"Tệp tài liệu quá lớn ({st_size // 1024} KB, tối đa {MAX_BINARY_DOC_BYTES // (1024 * 1024)} MB).",
            }
        parsed = extract_document_bytes(p.read_bytes(), filename=p.name)
        if not parsed.get("ok"):
            return parsed
        return {
            "ok": True,
            "path": str(p),
            "format": parsed.get("format"),
            "content": parsed["content"],
            "bytes_read": st_size,
            "truncated": bool(parsed.get("truncated")),
        }

    limit = max(1, min(int(max_bytes or 100_000), 500_000))
    with p.open("rb") as f:
        data = f.read(limit + 1)
    truncated = len(data) > limit
    if truncated:
        data = data[:limit]
    content = data.decode("utf-8", errors="replace")
    return {"ok": True, "path": str(p), "content": content, "bytes_read": len(data), "truncated": truncated}


@tool(
    name="write_file",
    description=(
        "Lưu ghi chú hoặc văn bản vào Tủ ghi chú Tempo trên Web (hiển thị trong trang Hộp thư & Tệp). "
        "Nếu người dùng muốn lưu trực tiếp thành tệp trên Máy tính cá nhân của họ, hãy dùng `local_write_file` hoặc `create_office_document`."
    ),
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
    p, err = _resolve_safe_path(path)
    if err or p is None:
        return {"ok": False, "error": err}
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    text = str(content or "")
    with p.open(mode, encoding="utf-8") as f:
        f.write(text)
    return {"ok": True, "path": str(p), "bytes_written": len(text.encode("utf-8"))}


@tool(
    name="list_directory",
    description="Liệt kê các file trong Tủ tệp Tempo trên Web Server (đối với thư mục trên Máy tính cá nhân của người dùng, hãy dùng `local_list_dir` hoặc `local_search_files`).",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "pattern": {"type": "string", "description": "Mẫu lọc tên file tùy chọn (vd: '*.txt')"},
        },
        "required": ["path"],
    },
)
def list_directory(path: str = ".", pattern: str | None = None, recursive: bool = False) -> dict:
    raw = "." if (path or "").strip() in ("", ".") else path
    p, err = _resolve_safe_path(raw)
    if err or p is None:
        return {"ok": False, "error": err}
    if not p.exists() or not p.is_dir():
        return {"ok": False, "error": f"Không tìm thấy thư mục: {path}"}
    protected = _protected_db_files()
    if recursive:
        entries = p.rglob(pattern) if pattern else p.rglob("*")
    else:
        entries = p.glob(pattern) if pattern else p.iterdir()
    result = []
    for e in sorted(entries)[:500]:
        try:
            if _is_protected_secret_file(e.resolve()) or e.name.startswith("."):
                continue
            rel = e.resolve().relative_to(p.resolve()).as_posix()
            if any(seg.startswith(".") for seg in rel.split("/")):
                continue
            result.append({
                "name": e.name,
                # path relative to the listed folder — pass this to read_file so
                # files inside subfolders (e.g. "news/report.md") are reachable
                "path": rel,
                "type": "dir" if e.is_dir() else "file",
                "size": e.stat().st_size if e.is_file() else None,
            })
        except (OSError, ValueError):
            continue
    return {"ok": True, "path": str(p), "entries": result, "count": len(result)}


@tool(
    name="search_files",
    description=(
        "Tìm tệp theo tên (hoặc một phần tên) trong Tủ tệp & Ghi chú Tempo trên Web Server, kể cả "
        "trong các thư mục con (ví dụ tệp được lưu ở 'news/...'). Dùng tool này khi `read_file` báo "
        "không tìm thấy, trước khi kết luận là tệp không tồn tại. Trả về đường dẫn đầy đủ để đưa vào "
        "`read_file`. Đối với tệp trên Máy tính cá nhân của người dùng, hãy dùng `local_search_files`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Tên hoặc một phần tên tệp (vd: 'tech-2026-12-22' hoặc mẫu '*.md').",
            },
        },
        "required": ["query"],
    },
)
def search_files(query: str) -> dict:
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Thiếu từ khoá tìm kiếm (query)."}
    root = _storage_root()
    if not root.exists():
        return {"ok": True, "query": q, "matches": [], "count": 0}
    q_low = q.lower()
    is_glob = any(ch in q for ch in "*?[")
    matches: list[dict] = []
    for p in root.rglob("*"):
        try:
            if not p.is_file():
                continue
            resolved = p.resolve()
            if _is_protected_secret_file(resolved) or p.name.startswith("."):
                continue
            rel = resolved.relative_to(root).as_posix()
            if any(seg.startswith(".") for seg in rel.split("/")):
                continue
            if is_glob:
                hit = p.match(q)
            else:
                hit = q_low in p.name.lower() or q_low in rel.lower()
            if hit:
                matches.append({"path": rel, "name": p.name, "size": p.stat().st_size})
                if len(matches) >= 200:
                    break
        except (OSError, ValueError):
            continue
    return {"ok": True, "query": q, "matches": matches, "count": len(matches)}


def list_storage_files(limit: int = 200) -> list[dict]:
    """Recursively list user files inside the storage directory for the Web UI File Viewer.
    Strictly excludes SQLite DB files, hidden dotfiles, and .env files."""
    from datetime import datetime, timezone
    root = _storage_root()
    protected = _protected_db_files()
    items: list[dict] = []
    if not root.exists():
        return items
    for p in root.rglob("*"):
        try:
            if not p.is_file():
                continue
            resolved = p.resolve()
            if _is_protected_secret_file(resolved) or p.name.startswith("."):
                continue
            rel = resolved.relative_to(root).as_posix()
            if any(seg.startswith(".") for seg in rel.split("/")):
                continue
            st = p.stat()
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            items.append({
                "path": rel,
                "name": p.name,
                "folder": str(Path(rel).parent) if "/" in rel else "Thư mục chính",
                "size": st.st_size,
                "updated_at": mtime,
                "ext": p.suffix.lower(),
            })
        except OSError:
            continue
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return items[:limit]


def delete_storage_file(rel_path: str) -> dict:
    """Safely delete a user-generated file inside storage root."""
    p, err = _resolve_safe_path(rel_path)
    if err or p is None:
        return {"ok": False, "error": err}
    root = _storage_root()
    try:
        resolved = p.resolve()
        if resolved == root or root not in resolved.parents:
            return {"ok": False, "error": "Chỉ được phép xoá file bên trong thư mục dữ liệu Tempo."}
        if not resolved.exists() or not resolved.is_file():
            return {"ok": False, "error": "Không tìm thấy file cần xoá."}
        resolved.unlink()
        return {"ok": True}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
