"""Unit tests for ShiftBridge FastAPI service, config/secrets, DB, Redis, and metrics."""

from __future__ import annotations

import os
import secrets
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app import config

try:
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient

    from app.db import ITEMS_TABLE_DDL, DatabaseManager, DatabaseUnavailableError
    from app.main import app, get_db, get_redis, get_settings
    from app.redis_client import COUNTER_KEY, RedisManager, RedisUnavailableError

    HAS_FULL_STACK = True
    _IMPORT_ERROR = ""
except ImportError as exc:  # pragma: no cover - stdlib-only fallback path
    HAS_FULL_STACK = False
    _IMPORT_ERROR = str(exc)


def _make_ephemeral_token() -> str:
    """Generate a non-hardcoded random test secret per test invocation."""
    return secrets.token_urlsafe(16)


class FakeDatabaseManager:
    """In-memory stand-in for DatabaseManager used in endpoint tests."""

    def __init__(self) -> None:
        self.healthy = True
        self.unavailable = False
        self.items: dict[int, dict[str, Any]] = {}
        self.next_id = 1

    def ensure_schema(self, retries: int = 1, retry_delay: float = 1.0) -> bool:
        return self.healthy and not self.unavailable

    def check_health(self) -> bool:
        return self.healthy and not self.unavailable

    def count_items(self) -> int:
        if self.unavailable:
            raise DatabaseUnavailableError("PostgreSQL unavailable")
        return len(self.items)

    def list_items(self) -> list[dict[str, Any]]:
        if self.unavailable:
            raise DatabaseUnavailableError("PostgreSQL unavailable")
        return [self.items[k] for k in sorted(self.items)]

    def create_item(self, name: str, description: str | None = None) -> dict[str, Any]:
        if self.unavailable:
            raise DatabaseUnavailableError("PostgreSQL unavailable")
        now = datetime.now(timezone.utc)
        item = {
            "id": self.next_id,
            "name": name,
            "description": description,
            "created_at": now,
            "updated_at": now,
        }
        self.items[self.next_id] = item
        self.next_id += 1
        return item

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        if self.unavailable:
            raise DatabaseUnavailableError("PostgreSQL unavailable")
        return self.items.get(item_id)

    def update_item(
        self,
        item_id: int,
        *,
        update_name: bool,
        name: str | None,
        update_description: bool,
        description: str | None,
    ) -> dict[str, Any] | None:
        if self.unavailable:
            raise DatabaseUnavailableError("PostgreSQL unavailable")
        item = self.items.get(item_id)
        if item is None:
            return None
        updated = dict(item)
        if update_name and name is not None:
            updated["name"] = name
        if update_description:
            updated["description"] = description
        updated["updated_at"] = datetime.now(timezone.utc)
        self.items[item_id] = updated
        return updated

    def delete_item(self, item_id: int) -> bool:
        if self.unavailable:
            raise DatabaseUnavailableError("PostgreSQL unavailable")
        return self.items.pop(item_id, None) is not None


class FakeRedisManager:
    """In-memory stand-in for RedisManager used in endpoint tests."""

    def __init__(self) -> None:
        self.healthy = True
        self.unavailable = False
        self.hits: int | None = None

    def check_health(self) -> bool:
        return self.healthy and not self.unavailable

    def increment_hits(self) -> int:
        if self.unavailable:
            raise RedisUnavailableError("Redis unavailable")
        self.hits = (self.hits or 0) + 1
        return self.hits

    def get_hits(self) -> int:
        if self.unavailable:
            raise RedisUnavailableError("Redis unavailable")
        return self.hits or 0


class TestConfigAndSecrets(unittest.TestCase):
    """Verify ShiftBridge secret loading, defaults, error paths, and debugpy activation."""

    def test_load_settings_from_secret_files_and_openshift_defaults(self) -> None:
        pg_secret = _make_ephemeral_token()
        redis_secret = _make_ephemeral_token()
        with tempfile.TemporaryDirectory() as tmpdir:
            pg_file = Path(tmpdir) / "postgres_password"
            redis_file = Path(tmpdir) / "redis_password"
            pg_file.write_text(f"{pg_secret}\n", encoding="utf-8")
            redis_file.write_text(f"{redis_secret}\r\n", encoding="utf-8")

            env = {
                "POSTGRES_PASSWORD_FILE": str(pg_file),
                "REDIS_PASSWORD_FILE": str(redis_file),
            }
            with patch.dict(os.environ, env, clear=True):
                settings = config.load_settings()

        self.assertEqual(settings.service_name, "shiftbridge-api")
        self.assertEqual(settings.postgres_host, "shiftbridge-postgres")
        self.assertEqual(settings.postgres_port, 5432)
        self.assertEqual(settings.postgres_db, "shiftbridge")
        self.assertEqual(settings.postgres_user, "shiftbridge")
        self.assertEqual(settings.postgres_password, pg_secret)
        self.assertEqual(settings.redis_host, "shiftbridge-redis")
        self.assertEqual(settings.redis_port, 6379)
        self.assertEqual(settings.redis_password, redis_secret)
        self.assertFalse(settings.enable_debugpy)
        self.assertEqual(settings.debugpy_host, "0.0.0.0")
        self.assertEqual(settings.debugpy_port, 5678)
        self.assertFalse(settings.debugpy_wait_for_client)

    def test_load_settings_falls_back_to_env_vars(self) -> None:
        pg_secret = _make_ephemeral_token()
        redis_secret = _make_ephemeral_token()
        env = {
            "POSTGRES_PASSWORD_FILE": "/nonexistent/postgres_password",
            "POSTGRES_PASSWORD": pg_secret,
            "REDIS_PASSWORD_FILE": "/nonexistent/redis_password",
            "REDIS_PASSWORD": redis_secret,
            "POSTGRES_HOST": "custom-pg",
            "POSTGRES_PORT": "5433",
            "REDIS_HOST": "custom-redis",
            "REDIS_PORT": "6380",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = config.load_settings()

        self.assertEqual(settings.postgres_host, "custom-pg")
        self.assertEqual(settings.postgres_port, 5433)
        self.assertEqual(settings.postgres_password, pg_secret)
        self.assertEqual(settings.redis_host, "custom-redis")
        self.assertEqual(settings.redis_port, 6380)
        self.assertEqual(settings.redis_password, redis_secret)

    def test_load_settings_raises_when_postgres_secret_missing(self) -> None:
        redis_secret = _make_ephemeral_token()
        env = {
            "POSTGRES_PASSWORD_FILE": "/nonexistent/postgres_password",
            "REDIS_PASSWORD_FILE": "/nonexistent/redis_password",
            "REDIS_PASSWORD": redis_secret,
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                config.load_settings()
        self.assertIn("POSTGRES_PASSWORD", str(ctx.exception))

    def test_load_settings_raises_when_redis_secret_empty(self) -> None:
        pg_secret = _make_ephemeral_token()
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_redis_file = Path(tmpdir) / "empty_redis_password"
            empty_redis_file.write_text("   \n", encoding="utf-8")
            env = {
                "POSTGRES_PASSWORD_FILE": "/nonexistent/postgres_password",
                "POSTGRES_PASSWORD": pg_secret,
                "REDIS_PASSWORD_FILE": str(empty_redis_file),
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(RuntimeError) as ctx:
                    config.load_settings()
        self.assertIn("REDIS_PASSWORD", str(ctx.exception))

    def test_parse_helpers(self) -> None:
        self.assertTrue(config.parse_bool("true"))
        self.assertTrue(config.parse_bool("YES"))
        self.assertFalse(config.parse_bool("false", default=True))
        self.assertTrue(config.parse_bool(None, default=True))

        with patch.dict(os.environ, {"POSTGRES_PORT": "not-an-int"}, clear=True):
            with self.assertRaises(RuntimeError):
                config.parse_int("POSTGRES_PORT", 5432)

    def test_configure_debugpy_disabled_and_enabled(self) -> None:
        pg_secret = _make_ephemeral_token()
        redis_secret = _make_ephemeral_token()

        disabled_settings = config.Settings(
            postgres_password=pg_secret,
            redis_password=redis_secret,
            enable_debugpy=False,
        )
        self.assertFalse(config.configure_debugpy(disabled_settings))

        fake_debugpy = types.SimpleNamespace(
            listen=MagicMock(),
            wait_for_client=MagicMock(),
        )
        enabled_settings = config.Settings(
            postgres_password=pg_secret,
            redis_password=redis_secret,
            enable_debugpy=True,
            debugpy_host="0.0.0.0",
            debugpy_port=5678,
            debugpy_wait_for_client=True,
        )
        with (
            patch.dict(sys.modules, {"debugpy": fake_debugpy}),
            patch.object(config, "_debugpy_started", False),
        ):
            started = config.configure_debugpy(enabled_settings)

        self.assertTrue(started)
        fake_debugpy.listen.assert_called_once_with(("0.0.0.0", 5678))
        fake_debugpy.wait_for_client.assert_called_once()


@unittest.skipUnless(HAS_FULL_STACK, f"Full-stack dependencies missing: {_IMPORT_ERROR}")
class TestManagers(unittest.TestCase):
    """Verify DatabaseManager and RedisManager interactions with mocked drivers."""

    def setUp(self) -> None:
        self.settings = config.Settings(
            postgres_password=_make_ephemeral_token(),
            redis_password=_make_ephemeral_token(),
        )

    def test_database_manager_retry_and_lazy_schema_init(self) -> None:
        cursor = MagicMock()
        cursor.__enter__ = MagicMock(return_value=cursor)
        cursor.__exit__ = MagicMock(return_value=False)

        conn = MagicMock()
        conn.__enter__ = MagicMock(return_value=conn)
        conn.__exit__ = MagicMock(return_value=False)
        conn.cursor.return_value = cursor

        attempts = {"count": 0}

        def flaky_connect(**_kwargs: Any) -> Any:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("temporary startup error")
            return conn

        mgr = DatabaseManager(self.settings, connect_fn=flaky_connect)
        with patch("app.db.time.sleep") as mock_sleep:
            ok = mgr.ensure_schema(retries=2, retry_delay=0.1)

        self.assertTrue(ok)
        self.assertEqual(attempts["count"], 2)
        mock_sleep.assert_called_once_with(0.1)
        cursor.execute.assert_called_once_with(ITEMS_TABLE_DDL)
        conn.commit.assert_called_once()

    def test_redis_manager_operations(self) -> None:
        fake_client = MagicMock()
        fake_client.ping.return_value = True
        fake_client.get.return_value = None
        fake_client.incr.return_value = 4

        mgr = RedisManager(self.settings, client=fake_client)
        self.assertTrue(mgr.check_health())
        self.assertEqual(mgr.get_hits(), 0)
        self.assertEqual(mgr.increment_hits(), 4)
        fake_client.get.assert_called_once_with(COUNTER_KEY)
        fake_client.incr.assert_called_once_with(COUNTER_KEY)


@unittest.skipUnless(HAS_FULL_STACK, f"Full-stack dependencies missing: {_IMPORT_ERROR}")
class TestApiEndpoints(unittest.TestCase):
    """Verify HTTP routes, status codes, CRUD behavior, and Prometheus metrics."""

    def setUp(self) -> None:
        self.settings = config.Settings(
            postgres_password=_make_ephemeral_token(),
            redis_password=_make_ephemeral_token(),
        )
        self.fake_db = FakeDatabaseManager()
        self.fake_redis = FakeRedisManager()

        app.dependency_overrides[get_settings] = lambda: self.settings
        app.dependency_overrides[get_db] = lambda: self.fake_db
        app.dependency_overrides[get_redis] = lambda: self.fake_redis

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_root_endpoint(self) -> None:
        with TestClient(app) as client:
            resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["service"], "shiftbridge-api")
        self.assertEqual(data["version"], "1.0.0")
        self.assertIn("endpoints", data)
        self.assertEqual(data["endpoints"]["health"], "/health")

    def test_health_endpoint_ok_and_degraded(self) -> None:
        with TestClient(app) as client:
            ok_resp = client.get("/health")
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(
                ok_resp.json(),
                {"status": "ok", "postgres": "ok", "redis": "ok"},
            )

            self.fake_db.healthy = False
            pg_down_resp = client.get("/health")
            self.assertEqual(pg_down_resp.status_code, 503)
            self.assertEqual(pg_down_resp.json()["postgres"], "error")
            self.assertEqual(pg_down_resp.json()["redis"], "ok")

            self.fake_db.healthy = True
            self.fake_redis.healthy = False
            redis_down_resp = client.get("/health")
            self.assertEqual(redis_down_resp.status_code, 503)
            self.assertEqual(redis_down_resp.json()["postgres"], "ok")
            self.assertEqual(redis_down_resp.json()["redis"], "error")

    def test_items_crud_lifecycle(self) -> None:
        with TestClient(app) as client:
            list_empty = client.get("/items")
            self.assertEqual(list_empty.status_code, 200)
            self.assertEqual(list_empty.json(), [])

            created = client.post(
                "/items",
                json={"name": "widget", "description": "initial description"},
            )
            self.assertEqual(created.status_code, 201)
            item = created.json()
            item_id = item["id"]
            self.assertEqual(item["name"], "widget")
            self.assertEqual(item["description"], "initial description")

            fetched = client.get(f"/items/{item_id}")
            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.json()["name"], "widget")

            updated = client.put(f"/items/{item_id}", json={"name": "widget-v2"})
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()["name"], "widget-v2")
            self.assertEqual(updated.json()["description"], "initial description")

            cleared = client.put(f"/items/{item_id}", json={"description": None})
            self.assertEqual(cleared.status_code, 200)
            self.assertIsNone(cleared.json()["description"])

            invalid_put = client.put(f"/items/{item_id}", json={})
            self.assertEqual(invalid_put.status_code, 422)

            listed = client.get("/items")
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(len(listed.json()), 1)

            deleted = client.delete(f"/items/{item_id}")
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(deleted.json()["id"], item_id)

            missing = client.get(f"/items/{item_id}")
            self.assertEqual(missing.status_code, 404)
            missing_put = client.put(f"/items/{item_id}", json={"name": "nope"})
            self.assertEqual(missing_put.status_code, 404)
            missing_del = client.delete(f"/items/{item_id}")
            self.assertEqual(missing_del.status_code, 404)

    def test_counter_and_metrics_exposition(self) -> None:
        with TestClient(app) as client:
            initial = client.get("/counter")
            self.assertEqual(initial.status_code, 200)
            self.assertEqual(initial.json(), {"key": "shiftbridge:hits", "hits": 0})

            hit1 = client.post("/counter/hit")
            self.assertEqual(hit1.status_code, 200)
            self.assertEqual(hit1.json(), {"key": "shiftbridge:hits", "hits": 1})

            hit2 = client.post("/counter/hit")
            self.assertEqual(hit2.status_code, 200)
            self.assertEqual(hit2.json(), {"key": "shiftbridge:hits", "hits": 2})

            created = client.post("/items", json={"name": "metric-item"})
            self.assertEqual(created.status_code, 201)
            item_id = created.json()["id"]
            client.get(f"/items/{item_id}")
            client.get("/does-not-exist")

            metrics_resp = client.get("/metrics")
            self.assertEqual(metrics_resp.status_code, 200)
            body = metrics_resp.text

            self.assertIn("shiftbridge_http_requests_total{", body)
            self.assertIn('path="/items/{item_id}"', body)
            self.assertIn('path="unmatched"', body)
            self.assertIn("shiftbridge_http_request_duration_seconds_bucket{", body)
            self.assertIn("shiftbridge_redis_counter_value 2.0", body)
            self.assertIn("shiftbridge_items_total 1.0", body)
            self.assertIn('shiftbridge_dependency_up{dependency="postgres"} 1.0', body)
            self.assertIn('shiftbridge_dependency_up{dependency="redis"} 1.0', body)

    def test_backend_unavailable_returns_503(self) -> None:
        with TestClient(app) as client:
            self.fake_db.unavailable = True
            self.fake_redis.unavailable = True

            db_resp = client.get("/items")
            self.assertEqual(db_resp.status_code, 503)

            redis_resp = client.post("/counter/hit")
            self.assertEqual(redis_resp.status_code, 503)


if __name__ == "__main__":
    unittest.main()
