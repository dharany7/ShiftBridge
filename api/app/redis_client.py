"""Redis client and hit counter operations for ShiftBridge API."""

from __future__ import annotations

from typing import Any

import redis

from app.config import Settings

COUNTER_KEY = "shiftbridge:hits"


class RedisUnavailableError(Exception):
    """Raised when Redis cannot be reached or fails an operation."""


class RedisManager:
    """Manages Redis connectivity and the shiftbridge:hits counter."""

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = redis.Redis(
                host=self._settings.redis_host,
                port=self._settings.redis_port,
                password=self._settings.redis_password,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=3,
            )
        return self._client

    def check_health(self) -> bool:
        """Verify Redis connectivity with PING."""
        try:
            return bool(self.client.ping())
        except Exception:
            return False

    def increment_hits(self) -> int:
        """Atomically increment shiftbridge:hits and return the new integer value."""
        try:
            return int(self.client.incr(COUNTER_KEY))
        except Exception as exc:
            raise RedisUnavailableError("Failed to increment Redis counter") from exc

    def get_hits(self) -> int:
        """Read shiftbridge:hits from Redis, defaulting to 0 when unset."""
        try:
            value = self.client.get(COUNTER_KEY)
            return int(value) if value is not None else 0
        except Exception as exc:
            raise RedisUnavailableError("Failed to read Redis counter") from exc
