"""Async SQLAlchemy engine and session management (Postgres prod, SQLite local/test).

``DATABASE_URL`` forms accepted:
- ``postgresql+psycopg://...`` / ``postgresql://...`` / ``postgres://...``
  (production; normalized to the psycopg3 async driver)
- ``sqlite+aiosqlite:///...`` / ``sqlite:///...`` (local dev + tests; the
  same ORM/repository code runs, with JSON instead of pgvector storage —
  see ``db.base.EmbeddingVector``)

Schema management: Alembic migrations in production. ``init_db`` create_all
is only for SQLite local/test (or explicit ``DATABASE_AUTO_CREATE=true``),
never a silent substitute for migrations on Postgres.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool

import alba_one.db.models  # noqa: F401  (register all ORM tables on Base.metadata)
from alba_one.core.config import get_settings
from alba_one.db.base import Base

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def normalize_database_url(url: str) -> str:
    """Normalize a DATABASE_URL to an async-driver SQLAlchemy URL."""
    cleaned = url.strip()
    if cleaned.startswith("postgres://"):
        cleaned = "postgresql://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        cleaned = "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    if cleaned.startswith("sqlite://"):
        cleaned = "sqlite+aiosqlite://" + cleaned[len("sqlite://") :]
    return cleaned


def is_sqlite_url(url: str) -> bool:
    return normalize_database_url(url).startswith("sqlite")


def create_engine_for_url(url: str) -> AsyncEngine:
    """Create an AsyncEngine tuned for the URL's dialect."""
    normalized = normalize_database_url(url)
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if normalized.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in normalized or normalized.endswith("sqlite+aiosqlite://"):
            kwargs["poolclass"] = StaticPool
        else:
            kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 20
    engine = create_async_engine(normalized, **kwargs)
    if normalized.startswith("sqlite"):

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def get_engine() -> AsyncEngine:
    """Create or return the singleton SQLAlchemy AsyncEngine."""
    global _engine
    if _engine is None:
        _engine = create_engine_for_url(get_settings().database_url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the async session maker bound to the configured engine."""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            expire_on_commit=False,
            class_=AsyncSession,
        )
    return _session_factory


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session maker for an explicit engine (tests / restart proof)."""
    return async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)


async def init_db(engine: AsyncEngine | None = None) -> None:
    """Create tables if missing (SQLite local/test or explicit opt-in only)."""
    target = engine or get_engine()
    async with target.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding a transactional AsyncSession."""
    factory = get_session_factory()
    async with factory() as session:
        yield session


def reset_engine_for_tests() -> None:
    """Drop cached engine/factory (tests that repoint DATABASE_URL)."""
    global _engine, _session_factory
    _engine = None
    _session_factory = None
