"""Idempotent demo seed loader (Step 6: through real ingestion).

Loads the synthetic demo company (labelled synthetic) through
``RetrievalService.ingest_document`` — PII redaction, chunking, embedding
(fake labelled locally), DB + vector-store sync — and persists the demo
ontology. Re-running is idempotent (content-hash skip).
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.db import repositories as repo
from alba_one.kb.extractors import extract_documents_from_seed_snapshot
from alba_one.kb.indexer import KnowledgeBaseIndexer, find_repo_root
from alba_one.kb.ontology_logic import load_ontology_catalog


def indexer_snapshot(
    indexer: KnowledgeBaseIndexer, *, tenant_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[float]]]:
    """Plain-dict snapshot of an indexer's on-prem store (back-compat helper)."""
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
    """Seed synthetic demo KB + ontology via real ingestion; returns counts."""
    from alba_one.core.config import get_settings
    from alba_one.kb.service import RetrievalService

    root = Path(repo_root) if repo_root else find_repo_root()
    ontology = load_ontology_catalog(root / "config" / "ontology_demo.yaml")
    docs = extract_documents_from_seed_snapshot(
        root / "infra" / "seed" / "synthetic_demo_data.json", ontology
    )
    tenant_id = ontology.tenant_id
    await repo.ensure_tenant_user(
        session, tenant_id=tenant_id, user_id="system_kb_indexer", role="admin", lang="ja"
    )
    svc = RetrievalService(session, get_settings())
    indexed = skipped = chunks_upserted = 0
    for doc in docs:
        result = await svc.ingest_document(
            tenant_id=tenant_id,
            title=doc.title,
            text=doc.text,
            lang=doc.lang,
            entity_type=doc.entity_type,
            acl_tags=list(doc.acl_tags),
            entity_ids=list(doc.entity_ids),
            valid_from=doc.valid_from,
            valid_to=doc.valid_to,
            source_table=doc.source_table,
            source_pk=doc.source_pk,
            document_id=doc.doc_id,
            is_synthetic=True,
            structured_metadata=dict(doc.structured_metadata),
        )
        if result["status"] == "skipped_unchanged":
            skipped += 1
        else:
            indexed += 1
            chunks_upserted += int(result["chunks_upserted"])
    ontology_result = await svc.seed_demo_ontology(repo_root=root)
    # Step 7: labelled synthetic MCP domain records + demo decision.
    from alba_one.mcp_servers.domain_data import seed_synthetic_domain_data

    def _seed_domain(sync_session: Any) -> int:
        return seed_synthetic_domain_data(sync_session, tenant_id, include_demo_decision=False)

    domain_seeded = await session.run_sync(lambda sync_session: _seed_domain(sync_session))
    counts = await repo.kb_status_counts(session, tenant_id=tenant_id)
    return {
        "tenant_id": tenant_id,
        "is_synthetic": True,
        "documents_indexed": indexed,
        "documents_skipped_unchanged": skipped,
        "chunks_upserted": chunks_upserted,
        "ontology": ontology_result,
        "mcp_domain_records_seeded": domain_seeded,
        "provenance": svc.provenance(tenant_id),
        **counts,
    }
