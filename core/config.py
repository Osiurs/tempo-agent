"""App configuration loaded from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _env(key: str, default: str | None = None) -> str:
    value = os.getenv(key, default)
    if value is None:
        raise RuntimeError(f"Missing required env var: {key}")
    return value


def _env_int(key: str, default: int) -> int:
    return int(os.getenv(key, str(default)))


def _env_float(key: str, default: float) -> float:
    return float(os.getenv(key, str(default)))


@dataclass
class Config:
    # LLM
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "openai").lower())
    llm_api_base: str = field(default_factory=lambda: _env("LLM_API_BASE", "https://api.openai.com/v1").rstrip("/"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "gpt-4o-mini"))
    llm_max_tokens: int = field(default_factory=lambda: _env_int("LLM_MAX_TOKENS", 2048))
    llm_temperature: float = field(default_factory=lambda: _env_float("LLM_TEMPERATURE", 0.7))
    llm_timeout: int = field(default_factory=lambda: _env_int("LLM_TIMEOUT_SECONDS", 120))

    # DB
    database_path: str = field(default_factory=lambda: _env("DATABASE_PATH", "./storage/tempo.db"))

    # API
    api_host: str = field(default_factory=lambda: _env("API_HOST", "127.0.0.1"))
    api_port: int = field(default_factory=lambda: _env_int("API_PORT", 8000))

    # Agent
    max_iterations: int = field(default_factory=lambda: _env_int("AGENT_MAX_ITERATIONS", 10))
    default_timeout: int = field(default_factory=lambda: _env_int("AGENT_DEFAULT_TIMEOUT", 300))

    # Misc
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO").upper())
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "UTC"))

    def ensure_storage(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)

    def apply_overrides(self, overrides: dict[str, str]) -> None:
        """Apply a dict of LLM_* / TIMEZONE overrides (e.g. from the settings table)."""
        mapping = {
            "LLM_PROVIDER":    ("llm_provider",    lambda v: v.lower()),
            "LLM_API_BASE":    ("llm_api_base",    lambda v: v.rstrip("/")),
            "LLM_API_KEY":     ("llm_api_key",     str),
            "LLM_MODEL":       ("llm_model",       str),
            "LLM_MAX_TOKENS":  ("llm_max_tokens",  int),
            "LLM_TEMPERATURE": ("llm_temperature", float),
            "LLM_TIMEOUT_SECONDS": ("llm_timeout", int),
            "TIMEZONE":        ("timezone",        str),
        }
        for k, v in overrides.items():
            if k in mapping and v:
                attr, cast = mapping[k]
                try:
                    setattr(self, attr, cast(v))
                except (TypeError, ValueError):
                    continue


config = Config()


def load_db_overrides() -> None:
    """Pull LLM_* / TIMEZONE values from the settings table and apply them.

    Imported lazily so this module stays free of circular deps with core.db.
    Safe to call before the DB file exists — missing table = no-op.
    """
    try:
        from core import db  # noqa: WPS433
        overrides = db.get_settings()
    except Exception:
        return
    config.apply_overrides(overrides)
    # Invalidate cached LLM client so the next call picks up new creds.
    try:
        from agent import llm as _llm  # noqa: WPS433
        _llm._client = None
    except Exception:
        pass
