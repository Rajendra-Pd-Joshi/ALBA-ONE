"""DB-backed long-term memory adapter (`memory/db_adapter.py`, Step 8).

`DbMemoryAdapter` is the default (`MEMORY_MODE=local_db`) store and the
provenance mirror for the Mem0 adapters: canonical `MemoryItem` records live
in the tenant-scoped `memory_items` table (`MemoryItemORM`), with provenance /
provider columns (`source_decision_id`, `source_outcome_id`, `provider`,
`provider_memory_id`, `created_at_epoch`) written alongside the full
`record_json` snapshot. Policy (write gate, PII/secret scrubbing, TTL,
supersede, tenant/user scoping) stays in `MemoryService` above this adapter.

`session_factory` may return either a SQLAlchemy `Session` (e.g. a
`sessionmaker`) or a context manager yielding one (e.g.
`alba_one.mcp_servers.domain_data.sync_session`, a `@contextmanager`
generator). Both shapes are entered/exited properly; writes commit.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from alba_one.db.models import MemoryItemORM
from alba_one.memory.long_term import (
    MEMORY_TYPES,
    LongTermMemoryPort,
    MemoryItem,
    MemoryTypeLiteral,
)

# A factory returning a Session, or a context manager yielding a Session.
SessionFactory = Callable[[], "Session | AbstractContextManager[Session]"]

# Step 8 columns added to MemoryItemORM by the parent integration; written
# when present so this adapter also works against a pre-Step-8 schema.
_PROVENANCE_COLUMNS = (
    "source_decision_id",
    "source_outcome_id",
    "provider",
    "provider_memory_id",
    "created_at_epoch",
)


class DbMemoryAdapter(LongTermMemoryPort):
    """Sync SQLAlchemy adapter over `memory_items`, tenant-filtered on every op."""

    provider_label = "local_db"

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    @contextmanager
    def _session(self) -> Iterator[Session]:
        produced = self._session_factory()
        if isinstance(produced, Session):
            with produced as session:
                yield session
        else:
            # Context manager yielding a Session (e.g. sync_session()).
            with produced as session:
                yield session

    def put_raw(self, item: MemoryItem) -> None:
        stored = (
            replace(item, provider=self.provider_label) if item.provider == "in_memory" else item
        )
        columns: dict[str, Any] = {
            "user_id": stored.user_id,
            "team_id": stored.team_id,
            "memory_type": stored.memory_type,
            "topic_key": stored.topic_key,
            "content": stored.content,
            "approval_id": stored.approval_id,
            "user_confirmed": stored.user_confirmed,
            "superseded_by": stored.superseded_by,
            "expires_at_epoch": stored.expires_at_epoch,
            "lang": stored.lang,
            "record_json": asdict(stored),
        }
        for name in _PROVENANCE_COLUMNS:
            if hasattr(MemoryItemORM, name):
                columns[name] = getattr(stored, name)
        with self._session() as session:
            existing = session.get(MemoryItemORM, stored.memory_id)
            if existing is None:
                session.add(
                    MemoryItemORM(id=stored.memory_id, tenant_id=stored.tenant_id, **columns)
                )
            elif existing.tenant_id != stored.tenant_id:
                raise PermissionError("Cannot overwrite another tenant's memory item.")
            else:
                for key, value in columns.items():
                    setattr(existing, key, value)
            session.commit()

    def list_raw(self, *, tenant_id: str) -> list[MemoryItem]:
        with self._session() as session:
            rows = session.scalars(
                select(MemoryItemORM).where(MemoryItemORM.tenant_id == tenant_id)
            ).all()
            return [self._row_to_item(row) for row in rows]

    def delete_raw(self, *, tenant_id: str, memory_id: str) -> bool:
        with self._session() as session:
            row = session.get(MemoryItemORM, memory_id)
            if row is None or row.tenant_id != tenant_id:
                return False
            session.delete(row)
            session.commit()
            return True

    @staticmethod
    def _row_to_item(row: MemoryItemORM) -> MemoryItem:
        record = row.record_json if isinstance(row.record_json, dict) else {}
        if record.get("memory_id"):
            # record_json is the full canonical snapshot (preferred); the
            # superseded_by column overlays it in case another writer marked
            # supersession column-only.
            item = _item_from_record(record, fallback_tenant=row.tenant_id)
            if row.superseded_by and item.superseded_by is None:
                item = replace(item, superseded_by=row.superseded_by)
            return item
        # Column fallback for rows written without a record snapshot.
        memory_type: MemoryTypeLiteral = (
            row.memory_type if row.memory_type in MEMORY_TYPES else "approved_decision_fact"
        )
        created = float(getattr(row, "created_at_epoch", 0.0) or 0.0)
        if not created and row.created_at is not None:
            created = row.created_at.timestamp()
        return MemoryItem(
            memory_id=row.id,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            team_id=row.team_id,
            memory_type=memory_type,
            topic_key=row.topic_key,
            content=row.content,
            lang=row.lang or "ja",
            created_at_epoch=created,
            expires_at_epoch=float(row.expires_at_epoch or 0.0),
            approval_id=row.approval_id,
            user_confirmed=bool(row.user_confirmed),
            superseded_by=row.superseded_by,
            source_decision_id=getattr(row, "source_decision_id", None),
            source_outcome_id=getattr(row, "source_outcome_id", None),
            provider=str(getattr(row, "provider", None) or "local_db"),
            provider_memory_id=getattr(row, "provider_memory_id", None),
            metadata={},
        )


def _item_from_record(record: dict[str, Any], *, fallback_tenant: str) -> MemoryItem:
    memory_type_raw = str(record.get("memory_type") or "approved_decision_fact")
    memory_type: MemoryTypeLiteral = (
        memory_type_raw if memory_type_raw in MEMORY_TYPES else "approved_decision_fact"
    )
    metadata = record.get("metadata")
    return MemoryItem(
        memory_id=str(record["memory_id"]),
        tenant_id=str(record.get("tenant_id") or fallback_tenant),
        user_id=str(record.get("user_id") or ""),
        team_id=record.get("team_id"),
        memory_type=memory_type,
        topic_key=str(record.get("topic_key") or ""),
        content=str(record.get("content") or ""),
        lang=str(record.get("lang") or "ja"),
        created_at_epoch=float(record.get("created_at_epoch") or 0.0),
        expires_at_epoch=float(record.get("expires_at_epoch") or 0.0),
        approval_id=record.get("approval_id"),
        user_confirmed=bool(record.get("user_confirmed", False)),
        superseded_by=record.get("superseded_by"),
        source_decision_id=record.get("source_decision_id"),
        source_outcome_id=record.get("source_outcome_id"),
        provider=str(record.get("provider") or "local_db"),
        provider_memory_id=record.get("provider_memory_id"),
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
    )
