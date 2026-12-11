"""PostgreSQL data access layer for ShiftBridge API."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg.rows import dict_row

from app.config import Settings

logger = logging.getLogger(__name__)

ITEMS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS items (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class DatabaseUnavailableError(Exception):
    """Raised when PostgreSQL cannot be reached or fails an operation."""


class DatabaseManager:
    """Manages PostgreSQL connections, schema initialization, and item CRUD."""

    def __init__(
        self,
        settings: Settings,
        connect_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._settings = settings
        self._connect_fn = connect_fn or psycopg.connect
        self._schema_lock = threading.Lock()
        self._schema_initialized = False

    def _connect(self) -> Any:
        try:
            return self._connect_fn(
                host=self._settings.postgres_host,
                port=self._settings.postgres_port,
                dbname=self._settings.postgres_db,
                user=self._settings.postgres_user,
                password=self._settings.postgres_password,
                connect_timeout=3,
            )
        except Exception as exc:
            raise DatabaseUnavailableError(
                f"PostgreSQL connection to {self._settings.postgres_host}:{self._settings.postgres_port} failed"
            ) from exc

    def ensure_schema(self, retries: int = 1, retry_delay: float = 1.0) -> bool:
        """Create the items table if missing, retrying cleanly on transient failures."""
        if self._schema_initialized:
            return True

        with self._schema_lock:
            if self._schema_initialized:
                return True

            attempts = max(1, retries)
            for attempt in range(1, attempts + 1):
                try:
                    with self._connect() as conn:
                        with conn.cursor() as cur:
                            cur.execute(ITEMS_TABLE_DDL)
                        conn.commit()
                    self._schema_initialized = True
                    return True
                except Exception as exc:
                    logger.warning(
                        "PostgreSQL schema init attempt %s/%s failed (%s)",
                        attempt,
                        attempts,
                        type(exc).__name__,
                    )
                    if attempt < attempts:
                        time.sleep(retry_delay)

            return False

    def _require_schema(self) -> None:
        if not self.ensure_schema(retries=1):
            raise DatabaseUnavailableError("PostgreSQL is unavailable during schema initialization")

    def check_health(self) -> bool:
        """Verify PostgreSQL connectivity with SELECT 1."""
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
                    cur.fetchone()
            return True
        except Exception:
            return False

    def count_items(self) -> int:
        """Return total number of rows in items."""
        self._require_schema()
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) FROM items;")
                    row = cur.fetchone()
                    return int(row[0]) if row else 0
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise DatabaseUnavailableError("Failed to count items in PostgreSQL") from exc

    def list_items(self) -> list[dict[str, Any]]:
        """Return all items ordered by ascending id."""
        self._require_schema()
        try:
            with self._connect() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        "SELECT id, name, description, created_at, updated_at "
                        "FROM items ORDER BY id ASC;"
                    )
                    return [dict(row) for row in cur.fetchall()]
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise DatabaseUnavailableError("Failed to list items from PostgreSQL") from exc

    def create_item(self, name: str, description: str | None = None) -> dict[str, Any]:
        """Insert a new item and return the persisted record."""
        self._require_schema()
        try:
            with self._connect() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        "INSERT INTO items (name, description) VALUES (%s, %s) "
                        "RETURNING id, name, description, created_at, updated_at;",
                        (name, description),
                    )
                    row = cur.fetchone()
                conn.commit()
            if row is None:
                raise DatabaseUnavailableError("PostgreSQL insert returned no row")
            return dict(row)
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise DatabaseUnavailableError("Failed to create item in PostgreSQL") from exc

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        """Fetch a single item by id, returning None if not found."""
        self._require_schema()
        try:
            with self._connect() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        "SELECT id, name, description, created_at, updated_at "
                        "FROM items WHERE id = %s;",
                        (item_id,),
                    )
                    row = cur.fetchone()
            return dict(row) if row is not None else None
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise DatabaseUnavailableError("Failed to read item from PostgreSQL") from exc

    def update_item(
        self,
        item_id: int,
        *,
        update_name: bool,
        name: str | None,
        update_description: bool,
        description: str | None,
    ) -> dict[str, Any] | None:
        """Update an item's name and/or description, returning None if not found."""
        self._require_schema()
        assignments: list[str] = []
        params: list[Any] = []
        if update_name:
            assignments.append("name = %s")
            params.append(name)
        if update_description:
            assignments.append("description = %s")
            params.append(description)
        assignments.append("updated_at = NOW()")
        params.append(item_id)

        query = (
            f"UPDATE items SET {', '.join(assignments)} WHERE id = %s "
            "RETURNING id, name, description, created_at, updated_at;"
        )
        try:
            with self._connect() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(query, tuple(params))
                    row = cur.fetchone()
                conn.commit()
            return dict(row) if row is not None else None
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise DatabaseUnavailableError("Failed to update item in PostgreSQL") from exc

    def delete_item(self, item_id: int) -> bool:
        """Delete an item by id, returning True if a row was removed."""
        self._require_schema()
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM items WHERE id = %s RETURNING id;", (item_id,))
                    deleted = cur.fetchone()
                conn.commit()
            return deleted is not None
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise DatabaseUnavailableError("Failed to delete item from PostgreSQL") from exc
