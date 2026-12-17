"""SQLAlchemy 2.0 declarative base and tenant-isolation mixins."""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from sqlalchemy import JSON, Boolean, DateTime, Select, String, func, select
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator, UserDefinedType


class Base(DeclarativeBase):
    """Base class for all ALBA ONE SQLAlchemy ORM models."""


class TenantScopedMixin:
    """Mixin enforcing `tenant_id`, `lang`, `is_synthetic`, and timestamps on rows."""

    tenant_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    lang: Mapped[str] = mapped_column(String(8), default="ja", nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


def select_for_tenant[ModelT: TenantScopedMixin](
    model: type[ModelT], tenant_id: str
) -> Select[tuple[ModelT]]:
    """Build a SELECT statement strictly scoped to a single `tenant_id` (Principle 8).

    Raises ValueError if `tenant_id` is empty so callers can never accidentally
    query across tenants.
    """
    cleaned = tenant_id.strip()
    if not cleaned:
        raise ValueError("tenant_id is required for all tenant-scoped queries.")
    return cast("Select[tuple[ModelT]]", select(model).where(model.tenant_id == cleaned))


def assert_same_tenant(record: Any, expected_tenant_id: str) -> None:
    """Verify that a loaded ORM instance or dict belongs to `expected_tenant_id`."""
    actual = getattr(record, "tenant_id", None)
    if actual is None and isinstance(record, dict):
        actual = record.get("tenant_id")
    if not expected_tenant_id or actual != expected_tenant_id:
        raise PermissionError(
            f"Tenant isolation violation: expected '{expected_tenant_id}', got '{actual}'."
        )


class _PgVectorType(UserDefinedType[list[float]]):
    """pgvector ``vector`` column type (dimension set by the embedding model)."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "vector"

    def bind_processor(self, dialect: Dialect) -> Any:
        def process(value: list[float] | None) -> str | None:
            if value is None:
                return None
            return "[" + ",".join(repr(float(v)) for v in value) + "]"

        return process

    def result_processor(self, dialect: Dialect, coltype: Any) -> Any:
        def process(value: Any) -> list[float] | None:
            if value is None:
                return None
            if isinstance(value, list):
                return [float(v) for v in value]
            text = str(value).strip().strip("[]")
            return [float(v) for v in text.split(",") if v.strip()] if text else []

        return process


class EmbeddingVector(TypeDecorator[list[float]]):
    """Dialect-aware embedding column.

    PostgreSQL: native pgvector ``vector`` (extension created by migration
    0004). SQLite/local-test: JSON array. Same Python type (``list[float]``)
    on both, so repository code is dialect-blind; only storage differs and
    vector similarity search remains a Step 6 (retrieval) concern.
    """

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(_PgVectorType())
        return dialect.type_descriptor(JSON())
