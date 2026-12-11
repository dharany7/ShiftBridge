"""Configuration, secret loading, and optional debugpy setup for ShiftBridge API."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

from app import __version__

logger = logging.getLogger(__name__)

DEFAULT_SERVICE_NAME = "shiftbridge-api"

DEFAULT_POSTGRES_HOST = "shiftbridge-postgres"
DEFAULT_POSTGRES_PORT = 5432
DEFAULT_POSTGRES_DB = "shiftbridge"
DEFAULT_POSTGRES_USER = "shiftbridge"
DEFAULT_POSTGRES_PASSWORD_FILE = "/run/secrets/postgres_password"

DEFAULT_REDIS_HOST = "shiftbridge-redis"
DEFAULT_REDIS_PORT = 6379
DEFAULT_REDIS_PASSWORD_FILE = "/run/secrets/redis_password"

DEFAULT_DEBUGPY_HOST = "0.0.0.0"
DEFAULT_DEBUGPY_PORT = 5678

_TRUTHY_VALUES = {"1", "true", "yes", "on"}
_debugpy_lock = threading.Lock()
_debugpy_started = False


def parse_bool(value: str | None, default: bool = False) -> bool:
    """Parse an environment variable string into a boolean."""
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY_VALUES


def parse_int(env_var: str, default: int) -> int:
    """Parse an integer environment variable with a clear error message."""
    raw = os.getenv(env_var)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {env_var} must be an integer, got {raw!r}.") from exc


def read_secret(file_env_var: str, default_file_path: str, env_var: str) -> str:
    """Load a required secret from a mounted secret file or env var fallback.

    Never returns hardcoded default passwords; raises RuntimeError if neither source
    provides a non-empty secret.
    """
    file_override = os.getenv(file_env_var)
    secret_file = file_override.strip() if file_override is not None else default_file_path

    if secret_file:
        path = Path(secret_file)
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise RuntimeError(
                    f"Unable to read secret file '{secret_file}' ({file_env_var}) for {env_var}: {exc}"
                ) from exc
            cleaned = content.rstrip("\r\n")
            if cleaned.strip():
                return cleaned

    env_secret = os.getenv(env_var, "")
    cleaned_env = env_secret.rstrip("\r\n")
    if cleaned_env.strip():
        return cleaned_env

    raise RuntimeError(
        f"Missing required secret for {env_var}: neither non-empty file '{secret_file}' "
        f"({file_env_var}) nor non-empty environment variable '{env_var}' was provided."
    )


@dataclass(frozen=True)
class Settings:
    """Runtime settings for ShiftBridge API."""

    service_name: str = DEFAULT_SERVICE_NAME
    service_version: str = __version__
    postgres_host: str = DEFAULT_POSTGRES_HOST
    postgres_port: int = DEFAULT_POSTGRES_PORT
    postgres_db: str = DEFAULT_POSTGRES_DB
    postgres_user: str = DEFAULT_POSTGRES_USER
    postgres_password: str = field(default="", repr=False)
    redis_host: str = DEFAULT_REDIS_HOST
    redis_port: int = DEFAULT_REDIS_PORT
    redis_password: str = field(default="", repr=False)
    enable_debugpy: bool = False
    debugpy_host: str = DEFAULT_DEBUGPY_HOST
    debugpy_port: int = DEFAULT_DEBUGPY_PORT
    debugpy_wait_for_client: bool = False


def load_settings() -> Settings:
    """Read configuration and required secrets from environment and secret files."""
    postgres_password = read_secret(
        "POSTGRES_PASSWORD_FILE",
        DEFAULT_POSTGRES_PASSWORD_FILE,
        "POSTGRES_PASSWORD",
    )
    redis_password = read_secret(
        "REDIS_PASSWORD_FILE",
        DEFAULT_REDIS_PASSWORD_FILE,
        "REDIS_PASSWORD",
    )

    return Settings(
        service_name=os.getenv("SERVICE_NAME", DEFAULT_SERVICE_NAME).strip() or DEFAULT_SERVICE_NAME,
        postgres_host=os.getenv("POSTGRES_HOST", DEFAULT_POSTGRES_HOST).strip() or DEFAULT_POSTGRES_HOST,
        postgres_port=parse_int("POSTGRES_PORT", DEFAULT_POSTGRES_PORT),
        postgres_db=os.getenv("POSTGRES_DB", DEFAULT_POSTGRES_DB).strip() or DEFAULT_POSTGRES_DB,
        postgres_user=os.getenv("POSTGRES_USER", DEFAULT_POSTGRES_USER).strip() or DEFAULT_POSTGRES_USER,
        postgres_password=postgres_password,
        redis_host=os.getenv("REDIS_HOST", DEFAULT_REDIS_HOST).strip() or DEFAULT_REDIS_HOST,
        redis_port=parse_int("REDIS_PORT", DEFAULT_REDIS_PORT),
        redis_password=redis_password,
        enable_debugpy=parse_bool(os.getenv("ENABLE_DEBUGPY"), default=False),
        debugpy_host=os.getenv("DEBUGPY_HOST", DEFAULT_DEBUGPY_HOST).strip() or DEFAULT_DEBUGPY_HOST,
        debugpy_port=parse_int("DEBUGPY_PORT", DEFAULT_DEBUGPY_PORT),
        debugpy_wait_for_client=parse_bool(os.getenv("DEBUGPY_WAIT_FOR_CLIENT"), default=False),
    )


def configure_debugpy(settings: Settings) -> bool:
    """Start debugpy listener once when ENABLE_DEBUGPY is truthy."""
    global _debugpy_started

    if not settings.enable_debugpy:
        return False

    with _debugpy_lock:
        if _debugpy_started:
            return True

        import debugpy

        debugpy.listen((settings.debugpy_host, settings.debugpy_port))
        _debugpy_started = True
        logger.info("debugpy listening on %s:%s", settings.debugpy_host, settings.debugpy_port)

        if settings.debugpy_wait_for_client:
            logger.info(
                "debugpy waiting for client on %s:%s",
                settings.debugpy_host,
                settings.debugpy_port,
            )
            debugpy.wait_for_client()

        return True
