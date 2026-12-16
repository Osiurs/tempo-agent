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
    raw = (os.getenv(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    raw = (os.getenv(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass
class Config:
    # LLM
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "openai").strip().lower())
    llm_api_base: str = field(default_factory=lambda: _env("LLM_API_BASE", "https://api.openai.com/v1").strip().rstrip("/"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY", "").strip())
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "gpt-4o-mini").strip())
    llm_max_tokens: int = field(default_factory=lambda: _env_int("LLM_MAX_TOKENS", 2048))
    llm_temperature: float = field(default_factory=lambda: _env_float("LLM_TEMPERATURE", 0.7))
    llm_timeout: int = field(default_factory=lambda: _env_int("LLM_TIMEOUT_SECONDS", 120))

    # DB & File Sandbox
    database_path: str = field(default_factory=lambda: _env("DATABASE_PATH", "./storage/tempo.db").strip())
    file_allow_paths: str = field(default_factory=lambda: _env("FILE_ALLOW_PATHS", "").strip())

    # API & Security
    api_host: str = field(default_factory=lambda: _env("API_HOST", "127.0.0.1").strip() or "127.0.0.1")
    api_port: int = field(default_factory=lambda: _env_int("API_PORT", 8000))
    app_password: str = field(default_factory=lambda: _env("APP_PASSWORD", "").strip())
    fernet_key: str = field(default_factory=lambda: _env("FERNET_KEY", "").strip())
    cors_origins: str = field(default_factory=lambda: _env("CORS_ORIGINS", "").strip())
    trust_proxy_headers: bool = field(
        default_factory=lambda: _env("TRUST_PROXY_HEADERS", "").strip().lower() in ("1", "true", "yes", "on")
    )

    # Agent & Failure Alerts
    max_iterations: int = field(default_factory=lambda: _env_int("AGENT_MAX_ITERATIONS", 10))
    default_timeout: int = field(default_factory=lambda: _env_int("AGENT_DEFAULT_TIMEOUT", 300))
    failure_alert_channel: str = field(default_factory=lambda: _env("FAILURE_ALERT_CHANNEL", "off").strip().lower() or "off")
    failure_alert_to: str = field(default_factory=lambda: _env("FAILURE_ALERT_TO", "").strip())

    # Misc
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO").strip().upper() or "INFO")
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "UTC").strip() or "UTC")

    def ensure_storage(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)

    def apply_overrides(self, overrides: dict[str, str]) -> None:
        """Apply a dict of LLM_* / TIMEZONE / APP_PASSWORD / FAILURE_ALERT_* overrides."""
        mapping = {
            "LLM_PROVIDER":          ("llm_provider",          lambda v: v.strip().lower()),
            "LLM_API_BASE":          ("llm_api_base",          lambda v: v.strip().rstrip("/")),
            "LLM_API_KEY":           ("llm_api_key",           lambda v: v.strip()),
            "LLM_MODEL":             ("llm_model",             lambda v: v.strip()),
            "LLM_MAX_TOKENS":        ("llm_max_tokens",        int),
            "LLM_TEMPERATURE":       ("llm_temperature",       float),
            "LLM_TIMEOUT_SECONDS":   ("llm_timeout",           int),
            "TIMEZONE":              ("timezone",              lambda v: v.strip()),
            "FAILURE_ALERT_CHANNEL": ("failure_alert_channel", lambda v: v.strip().lower() or "off"),
        }
        for k, v in overrides.items():
            if k == "APP_PASSWORD":
                # Allow clearing password back to "" if user explicitly disabled it in UI
                self.app_password = (v or "").strip() if v is not None else ""
                continue
            if k == "FAILURE_ALERT_TO":
                self.failure_alert_to = (v or "").strip() if v is not None else ""
                continue
            if k in mapping and v:
                attr, cast = mapping[k]
                try:
                    setattr(self, attr, cast(v))
                except (TypeError, ValueError):
                    continue


config = Config()


def load_db_overrides() -> None:
    """Pull LLM_* / TIMEZONE / APP_PASSWORD values from settings table and apply them.

    Imported lazily so this module stays free of circular deps with core.db.
    Safe to call before the DB file exists — missing table = no-op.
    """
    try:
        from core import db  # noqa: WPS433
        overrides = db.get_settings()
    except Exception:
        return
    old_tz = config.timezone
    config.apply_overrides(overrides)
    # Invalidate cached LLM client so the next call picks up new creds.
    try:
        from agent import llm as _llm  # noqa: WPS433
        _llm.reset_client()
    except Exception:
        pass
    # If timezone changed while scheduler is running, trigger immediate sync.
    if config.timezone != old_tz:
        try:
            from scheduler.engine import notify_scheduler_reload
            notify_scheduler_reload()
        except Exception:
            pass
