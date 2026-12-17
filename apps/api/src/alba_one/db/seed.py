"""Idempotent demo seed loader (Step 3).

Loads the synthetic demo company (``infra/seed/synthetic_demo_data.json``,
labelled synthetic) through the real KB indexer, then persists documents +
chunks (+ deterministic hash embeddings) to ``kb_documents``/``kb_chunks``.
Re-running is a no-op in effect: same doc/chunk ids upserted, counts stable.
Real company data ingestion is Step 6; this loader only proves the path.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.db import repositories as repo
from alba_one.kb.indexer import KnowledgeBaseIndexer, build_default_demo_kb, find_repo_root


def indexer_snapshot(
    indexer: KnowledgeBaseIndexer, *, tenant_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[float]]]:
    """Plain-dict snapshot of an indexer's on-prem store for one tenant."""
    documents: list[dict[str, Any]] = []
    for doc in indexer.onprem.documents.values():
        if doc.tenant_id != tenant_id:
            continue
        entry = asdict(doc)
        entry["content_hash"] = doc.content_hash
        documents.append(entry)
    chunks: list[dict[str, Any]] = []
    embeddings: dict[str, list[float]] = {}
    vectors = getattr(indexer.vectors, "namespaces", {}).get(tenant_id, {})
    for chunk in indexer.onprem.chunks.values():
        if chunk.tenant_id != tenant_id:
            continue
        entry = asdict(chunk)
        entry["tokenized_text"] = indexer.onprem.tokenized_by_chunk.get(chunk.chunk_id, "")
        entry["text"] = indexer.onprem.redacted_by_chunk.get(chunk.chunk_id, chunk.text)
        chunks.append(entry)
        if chunk.chunk_id in vectors:
            embeddings[chunk.chunk_id] = [float(v) for v in vectors[chunk.chunk_id][0]]
    return documents, chunks, embeddings


async def seed_demo_data(
    session: AsyncSession, *, repo_root: str | Path | None = None
) -> dict[str, Any]:
    """Seed synthetic demo KB into the DB idempotently; returns counts."""
    root = Path(repo_root) if repo_root else find_repo_root()
    indexer, ontology, report = build_default_demo_kb(repo_root=root)
    tenant_id = ontology.tenant_id
    documents, chunks, embeddings = indexer_snapshot(indexer, tenant_id=tenant_id)
    await repo.persist_kb_snapshot(
        session,
        tenant_id=tenant_id,
        documents=documents,
        chunks=chunks,
        embeddings=embeddings,
    )
    counts = await repo.kb_status_counts(session, tenant_id=tenant_id)
    return {
        "tenant_id": tenant_id,
        "is_synthetic": True,
        "documents_indexed": report.documents_indexed,
        "chunks_upserted": report.chunks_upserted,
        **counts,
    }
