"""ShiftBridge FastAPI service entrypoint, routes, and Prometheus instrumentation."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, model_validator

from app import __version__
from app.config import Settings, configure_debugpy, load_settings
from app.db import DatabaseManager, DatabaseUnavailableError
from app.metrics import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
    ITEMS_TOTAL,
    REDIS_COUNTER_VALUE,
    set_dependency_status,
)
from app.redis_client import COUNTER_KEY, RedisManager, RedisUnavailableError

logger = logging.getLogger(__name__)


class ItemCreate(BaseModel):
    """Payload for creating an item."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = None


class ItemUpdate(BaseModel):
    """Payload for updating an item's name and/or description."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None

    @model_validator(mode="after")
    def validate_fields(self) -> ItemUpdate:
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null")
        if not ({"name", "description"} & self.model_fields_set):
            raise ValueError("at least one of name or description must be provided")
        return self


class ItemResponse(BaseModel):
    """Serialized representation of an item stored in PostgreSQL."""

    id: int
    name: str
    description: str | None = None
    created_at: datetime
    updated_at: datetime


class CounterResponse(BaseModel):
    """Serialized representation of the Redis hit counter."""

    key: str
    hits: int


def get_settings(request: Request) -> Settings:
    """Resolve runtime settings from app state (or load on demand)."""
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        settings = load_settings()
        request.app.state.settings = settings
    return settings


def get_db(request: Request) -> DatabaseManager:
    """Resolve the PostgreSQL DatabaseManager from app state."""
    db = getattr(request.app.state, "db", None)
    if db is None:
        db = DatabaseManager(get_settings(request))
        request.app.state.db = db
    return db


def get_redis(request: Request) -> RedisManager:
    """Resolve the RedisManager from app state."""
    redis_mgr = getattr(request.app.state, "redis", None)
    if redis_mgr is None:
        redis_mgr = RedisManager(get_settings(request))
        request.app.state.redis = redis_mgr
    return redis_mgr


def _resolve_override(app: FastAPI, dep: Callable[..., Any]) -> Any | None:
    """Invoke a zero-arg dependency override during lifespan if configured."""
    override = app.dependency_overrides.get(dep)
    if override is None:
        return None
    params = inspect.signature(override).parameters
    required = [
        p
        for p in params.values()
        if p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not required:
        return override()
    return None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Load secrets/config, activate optional debugpy, and probe dependencies."""
    settings = _resolve_override(app, get_settings) or getattr(app.state, "settings", None) or load_settings()
    app.state.settings = settings

    configure_debugpy(settings)

    db = _resolve_override(app, get_db) or getattr(app.state, "db", None)
    if db is None and get_db not in app.dependency_overrides:
        db = DatabaseManager(settings)
    if db is not None:
        app.state.db = db
        pg_ready = db.ensure_schema(retries=3, retry_delay=1.0)
        set_dependency_status("postgres", pg_ready)
        if pg_ready:
            try:
                ITEMS_TOTAL.set(db.count_items())
            except DatabaseUnavailableError:
                set_dependency_status("postgres", False)
        else:
            logger.warning("PostgreSQL not ready at startup; items table will be initialized lazily.")

    redis_mgr = _resolve_override(app, get_redis) or getattr(app.state, "redis", None)
    if redis_mgr is None and get_redis not in app.dependency_overrides:
        redis_mgr = RedisManager(settings)
    if redis_mgr is not None:
        app.state.redis = redis_mgr
        redis_ready = redis_mgr.check_health()
        set_dependency_status("redis", redis_ready)
        if redis_ready:
            try:
                REDIS_COUNTER_VALUE.set(redis_mgr.get_hits())
            except RedisUnavailableError:
                set_dependency_status("redis", False)
        else:
            logger.warning("Redis not ready at startup; counter operations will retry on request.")

    try:
        yield
    finally:
        for attr in ("settings", "db", "redis"):
            if hasattr(app.state, attr):
                delattr(app.state, attr)


app = FastAPI(
    title="ShiftBridge API",
    version=__version__,
    lifespan=lifespan,
)


@app.middleware("http")
async def prometheus_http_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Record bounded-cardinality Prometheus request count and latency metrics."""
    start = time.perf_counter()
    status_code = "500"
    try:
        response = await call_next(request)
        status_code = str(response.status_code)
        return response
    finally:
        duration = time.perf_counter() - start
        route = request.scope.get("route")
        route_path = getattr(route, "path", None) or "unmatched"
        HTTP_REQUESTS_TOTAL.labels(
            method=request.method,
            path=route_path,
            status_code=status_code,
        ).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(
            method=request.method,
            path=route_path,
        ).observe(duration)


def _handle_db_error(exc: DatabaseUnavailableError) -> HTTPException:
    set_dependency_status("postgres", False)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=str(exc),
    )


def _handle_redis_error(exc: RedisUnavailableError) -> HTTPException:
    set_dependency_status("redis", False)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=str(exc),
    )


@app.get("/")
def root(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Return service metadata and primary endpoints."""
    return {
        "service": settings.service_name,
        "version": settings.service_version,
        "endpoints": {
            "health": "/health",
            "items": "/items",
            "counter": "/counter",
            "counter_hit": "/counter/hit",
            "metrics": "/metrics",
            "docs": "/docs",
        },
    }


@app.get("/health")
def health(
    db: DatabaseManager = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> JSONResponse:
    """Check PostgreSQL and Redis connectivity and report dependency health."""
    pg_ok = db.check_health()
    redis_ok = redis_mgr.check_health()
    set_dependency_status("postgres", pg_ok)
    set_dependency_status("redis", redis_ok)

    all_ok = pg_ok and redis_ok
    payload = {
        "status": "ok" if all_ok else "degraded",
        "postgres": "ok" if pg_ok else "error",
        "redis": "ok" if redis_ok else "error",
    }
    return JSONResponse(
        status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload,
    )


@app.get("/items", response_model=list[ItemResponse])
def list_items(db: DatabaseManager = Depends(get_db)) -> list[dict[str, Any]]:
    """List all items stored in PostgreSQL."""
    try:
        items = db.list_items()
        set_dependency_status("postgres", True)
        ITEMS_TOTAL.set(len(items))
        return items
    except DatabaseUnavailableError as exc:
        raise _handle_db_error(exc) from exc


@app.post("/items", response_model=ItemResponse, status_code=status.HTTP_201_CREATED)
def create_item(
    payload: ItemCreate,
    db: DatabaseManager = Depends(get_db),
) -> dict[str, Any]:
    """Create a new item in PostgreSQL."""
    try:
        item = db.create_item(name=payload.name, description=payload.description)
        set_dependency_status("postgres", True)
        ITEMS_TOTAL.set(db.count_items())
        return item
    except DatabaseUnavailableError as exc:
        raise _handle_db_error(exc) from exc


@app.get("/items/{item_id}", response_model=ItemResponse)
def get_item(item_id: int, db: DatabaseManager = Depends(get_db)) -> dict[str, Any]:
    """Fetch a single item by ID."""
    try:
        item = db.get_item(item_id)
        set_dependency_status("postgres", True)
    except DatabaseUnavailableError as exc:
        raise _handle_db_error(exc) from exc

    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return item


@app.put("/items/{item_id}", response_model=ItemResponse)
def update_item(
    item_id: int,
    payload: ItemUpdate,
    db: DatabaseManager = Depends(get_db),
) -> dict[str, Any]:
    """Update an existing item by ID."""
    try:
        item = db.update_item(
            item_id,
            update_name="name" in payload.model_fields_set,
            name=payload.name,
            update_description="description" in payload.model_fields_set,
            description=payload.description,
        )
        set_dependency_status("postgres", True)
    except DatabaseUnavailableError as exc:
        raise _handle_db_error(exc) from exc

    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return item


@app.delete("/items/{item_id}")
def delete_item(item_id: int, db: DatabaseManager = Depends(get_db)) -> dict[str, Any]:
    """Delete an item by ID."""
    try:
        deleted = db.delete_item(item_id)
        set_dependency_status("postgres", True)
        if deleted:
            ITEMS_TOTAL.set(db.count_items())
    except DatabaseUnavailableError as exc:
        raise _handle_db_error(exc) from exc

    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return {"status": "deleted", "id": item_id}


@app.post("/counter/hit", response_model=CounterResponse)
def hit_counter(redis_mgr: RedisManager = Depends(get_redis)) -> dict[str, Any]:
    """Increment the shiftbridge:hits counter in Redis and update Prometheus gauge."""
    try:
        hits = redis_mgr.increment_hits()
        set_dependency_status("redis", True)
        REDIS_COUNTER_VALUE.set(hits)
        return {"key": COUNTER_KEY, "hits": hits}
    except RedisUnavailableError as exc:
        raise _handle_redis_error(exc) from exc


@app.get("/counter", response_model=CounterResponse)
def read_counter(redis_mgr: RedisManager = Depends(get_redis)) -> dict[str, Any]:
    """Return the current value of the shiftbridge:hits counter from Redis."""
    try:
        hits = redis_mgr.get_hits()
        set_dependency_status("redis", True)
        REDIS_COUNTER_VALUE.set(hits)
        return {"key": COUNTER_KEY, "hits": hits}
    except RedisUnavailableError as exc:
        raise _handle_redis_error(exc) from exc


@app.get("/metrics")
def metrics() -> Response:
    """Expose Prometheus metrics in text exposition format."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
