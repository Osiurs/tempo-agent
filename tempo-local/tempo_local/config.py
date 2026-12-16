"""User-editable config for tempo-local.

Lives at ~/.config/tempo-local/config.yaml. Holds the paired-server URL,
long-lived token, and the user's allowlists (paths & commands).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


CONFIG_DIR = Path(os.environ.get("TEMPO_LOCAL_CONFIG_DIR") or
                  Path.home() / ".config" / "tempo-local")
CONFIG_FILE = CONFIG_DIR / "config.yaml"


DEFAULT_YAML = """\
# tempo-local — companion config.
# Edit this file to control what Tempo (running in the cloud) can do on this machine.

# Set once by `tempo-local pair`. Don't share these.
server: ""        # e.g. "wss://abcd.ngrok.io"
token: ""

# Allowlists. Keep narrow.
allow:
  # Directories the agent may read/write under. ~ is expanded. Writes are only
  # allowed inside write_paths; read_paths covers read_file + list_dir.
  read_paths:
    - "~/Documents"
    - "~/Downloads"
  write_paths:
    - "~/Downloads/tempo-out"

  # Commands shell_run may invoke. Matched by executable/subcommand tokens
  # (executed directly without /bin/sh, so ; && | chaining is blocked).
  # Use "*" to allow any executable (dangerous).
  shell_allow:
    - "git "
    - "ls "
    - "cat "
  shell_timeout: 60

  # Desktop notifications (toast on your machine).
  notify: true
"""


@dataclass
class Allow:
    read_paths: list[str] = field(default_factory=list)
    write_paths: list[str] = field(default_factory=list)
    shell_allow: list[str] = field(default_factory=list)
    shell_timeout: int = 60
    notify: bool = True


@dataclass
class Config:
    server: str = ""
    token: str = ""
    allow: Allow = field(default_factory=Allow)

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "server": self.server,
            "token": self.token,
            "allow": {
                "read_paths": self.allow.read_paths,
                "write_paths": self.allow.write_paths,
                "shell_allow": self.allow.shell_allow,
                "shell_timeout": self.allow.shell_timeout,
                "notify": self.allow.notify,
            },
        }
        CONFIG_FILE.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        try:
            os.chmod(CONFIG_FILE, 0o600)
        except OSError:
            pass


def ensure_config() -> None:
    """Create the config file with defaults if missing."""
    if not CONFIG_FILE.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(DEFAULT_YAML, encoding="utf-8")
        try:
            os.chmod(CONFIG_FILE, 0o600)
        except OSError:
            pass


def load() -> Config:
    ensure_config()
    raw: dict[str, Any] = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    allow_raw = raw.get("allow") or {}
    return Config(
        server=raw.get("server") or "",
        token=raw.get("token") or "",
        allow=Allow(
            read_paths=list(allow_raw.get("read_paths") or []),
            write_paths=list(allow_raw.get("write_paths") or []),
            shell_allow=list(allow_raw.get("shell_allow") or []),
            shell_timeout=int(allow_raw.get("shell_timeout") or 60),
            notify=bool(allow_raw.get("notify", True)),
        ),
    )


def expand(path: str) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(path))).resolve()


def path_allowed(target: Path, allowed_roots: list[str]) -> bool:
    """True iff `target` is inside one of `allowed_roots` (after ~ expansion)."""
    try:
        target = target.resolve()
    except (OSError, RuntimeError):
        return False
    for root in allowed_roots:
        try:
            if target == expand(root) or expand(root) in target.parents:
                return True
        except Exception:
            continue
    return False
