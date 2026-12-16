"""shell_run — runs a whitelisted command on the local machine without a shell."""
from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path

from ..config import Config, expand, path_allowed

_SHELL_OPERATORS = {";", "&&", "||", "|", ">", ">>", "<", "<<", "`"}


def _contains_shell_chaining(command: str, argv: list[str]) -> bool:
    if "\n" in command or "\r" in command or "$(" in command or "`" in command:
        return True
    for tok in argv:
        if tok in _SHELL_OPERATORS or tok.startswith((">", "<", "|", ";", "&")):
            return True
    return False


def _matches_allow(argv: list[str], allow: list[str]) -> bool:
    if not argv:
        return False
    if "*" in allow:
        return True
    posix = not sys.platform.startswith("win")
    for rule in allow:
        raw = (rule or "").strip()
        if not raw:
            continue
        try:
            rule_tokens = shlex.split(raw, posix=posix)
        except ValueError:
            continue
        if not rule_tokens:
            continue
        if len(argv) >= len(rule_tokens) and argv[: len(rule_tokens)] == rule_tokens:
            return True
    return False


async def shell_run(cfg: Config, args: dict) -> dict:
    command = (args.get("command") or "").strip()
    cwd = args.get("cwd")

    if not command:
        return {"ok": False, "error": "Thiếu lệnh cần chạy (command)."}

    posix = not sys.platform.startswith("win")
    try:
        argv = shlex.split(command, posix=posix)
    except ValueError as e:
        return {"ok": False, "error": f"Cú pháp lệnh không hợp lệ (dấu nháy chưa đóng): {e}"}

    if not argv:
        return {"ok": False, "error": "Thiếu lệnh cần chạy (command)."}

    if _contains_shell_chaining(command, argv):
        return {
            "ok": False,
            "error": "Vì lý do an toàn, không cho phép ghép nhiều lệnh hoặc chuyển hướng bằng ký tự đặc biệt (; && | > < $ `). Hãy gọi từng lệnh đơn lẻ.",
            "command": command,
        }

    if not _matches_allow(argv, cfg.allow.shell_allow):
        return {
            "ok": False,
            "error": f"Lệnh '{argv[0]}' bị chặn bởi danh sách cho phép (allow.shell_allow). Mở cấu hình tempo-local để thêm nếu bạn tin tưởng lệnh này.",
            "command": command,
        }

    workdir: Path | None = None
    if cwd:
        workdir = expand(cwd)
        if not workdir.exists() or not workdir.is_dir():
            return {"ok": False, "error": f"Thư mục làm việc (cwd) không tồn tại: {cwd}"}
        allowed_dirs = list(cfg.allow.read_paths) + list(cfg.allow.write_paths)
        if "*" not in cfg.allow.shell_allow and allowed_dirs and not path_allowed(workdir, allowed_dirs):
            return {
                "ok": False,
                "error": "Thư mục cwd không nằm trong danh sách thư mục được phép (allow.read_paths / allow.write_paths).",
            }

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workdir) if workdir else None,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=cfg.allow.shell_timeout
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"ok": False, "error": f"Lệnh chạy quá thời gian cho phép (>{cfg.allow.shell_timeout}s)."}
    except FileNotFoundError:
        return {"ok": False, "error": f"Không tìm thấy chương trình '{argv[0]}' trên máy này."}
    except Exception as e:
        return {"ok": False, "error": f"Không chạy được lệnh: {e}"}

    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": stdout_b.decode("utf-8", errors="replace")[:16000],
        "stderr": stderr_b.decode("utf-8", errors="replace")[:4000],
    }
