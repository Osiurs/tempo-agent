"""shell_run — runs a whitelisted shell command on the local machine."""
from __future__ import annotations

import asyncio
import shlex
from pathlib import Path

from ..config import Config, expand


def _matches_allow(command: str, allow: list[str]) -> bool:
    if "*" in allow:
        return True
    for prefix in allow:
        if command.startswith(prefix):
            return True
    return False


async def shell_run(cfg: Config, args: dict) -> dict:
    command = (args.get("command") or "").strip()
    cwd = args.get("cwd")

    if not command:
        return {"ok": False, "error": "Thiếu command"}
    if not _matches_allow(command, cfg.allow.shell_allow):
        return {"ok": False,
                "error": f"Command bị chặn bởi allowlist. Thêm prefix vào allow.shell_allow để cho phép.",
                "command": command}

    workdir: Path | None = None
    if cwd:
        workdir = expand(cwd)
        if not workdir.exists() or not workdir.is_dir():
            return {"ok": False, "error": f"cwd không tồn tại: {cwd}"}

    try:
        # Use shell=True semantics by spawning via /bin/sh -c so operators like
        # pipes work. On Windows, fall back to cmd via subprocess_exec would
        # require platform-specific code — keep it simple.
        proc = await asyncio.create_subprocess_shell(
            command,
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
            return {"ok": False, "error": f"Command quá giờ (>{cfg.allow.shell_timeout}s)"}
    except Exception as e:
        return {"ok": False, "error": f"Không chạy được: {e}"}

    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": stdout_b.decode("utf-8", errors="replace")[:16000],
        "stderr": stderr_b.decode("utf-8", errors="replace")[:4000],
    }
