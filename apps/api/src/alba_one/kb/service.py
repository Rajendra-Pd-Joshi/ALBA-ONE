"""DB-backed retrieval/KB service (`kb/service.py`, Step 6).

Real path: ingest (PII-redact -> chunk -> embed -> DB + vector store) and
hybrid search (dense + Sudachi FTS -> RRF -> rerank) over persisted
``kb_documents``/``kb_chunks``, tenant/ACL/validity filtered BEFORE rerank
or any LLM prompt. Modes are labelled in every provenance payload:
embedding fake|live, vector local|pinecone|pgvector, rerank fake|live.
Fake/local are forbidden in staging/production (startup checks).
"""

from __future__ import annotations

import hashlib
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.db.models import (
    KBChunkORM,
    KBDocumentORM,
    OntologyEntityORM,
    OntologyRelationORM,
)
from alba_one.kb.chunkers import SUPPORTED_CHUNKING_STRATEGIES, chunk_document
from alba_one.kb.embedder import (
    EmbeddingProvider,
    assert_dimensions,
    build_embedder,
)
from alba_one.kb.extractors import KnowledgeDocumentRecord
from alba_one.kb.fts import (
    HAS_SUDACHI,
    build_tokenized_tsvector_string,
    score_fts_match,
    tokenize_for_fts,
)
from alba_one.kb.indexer import build_pinecone_metadata, find_repo_root
from alba_one.kb.ontology_logic import load_ontology_catalog
from alba_one.kb.pii import PIIRedactor
from alba_one.kb.vector_store import (
    VectorStore,
    build_fts_query,
    build_pgvector_cosine_query,
    build_vector_store,
)
from alba_one.retrieval.hybrid import reciprocal_rank_fusion
from alba_one.retrieval.reranker import RerankerPort, build_reranker


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return max(0.0, min(1.0, (dot / (na * nb) + 1.0) / 2.0))


def _within_validity(valid_from: str, valid_to: str | None, reference: str) -> bool:
    if valid_from and valid_from > reference:
        return False
    return not (valid_to and valid_to.strip() and valid_to < reference)


class RetrievalService:
    """Ingestion + hybrid search + ontology over the app database."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Any,
        *,
        embedder: EmbeddingProvider | None = None,
        vector_store: VectorStore | None = None,
        reranker: RerankerPort | None = None,
        redactor: PIIRedactor | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self._embedder = embedder
        self.vector_store = vector_store or build_vector_store(settings)
        self.reranker = reranker or build_reranker(settings)
        self.redactor = redactor or PIIRedactor()

    def embedder_for(self, tenant_id: str) -> EmbeddingProvider:
        if self._embedder is not None:
            return self._embedder
        return build_embedder(self.settings, tenant_id=tenant_id)

    def provenance(self, tenant_id: str) -> dict[str, Any]:
        embedder = self.embedder_for(tenant_id)
        return {
            "embedding_mode": embedder.mode,
            "embedding_provider": embedder.provider,
            "embedding_model": embedder.model,
            "embedding_dimensions": embedder.dimensions,
            "vector_store_mode": self.vector_store.mode,
            "rerank_mode": getattr(self.reranker, "mode", "fake"),
            "rerank_provider": getattr(self.reranker, "provider", "fake_lexical"),
            "rerank_model": getattr(
                self.reranker, "model", getattr(self.reranker, "model_name", "")
            ),
            "rerank_failure_policy": self.settings.rerank_failure_policy,
            "fts_tokenizer": "sudachipy SplitMode.C" if HAS_SUDACHI else "fallback bigram",
            "pinecone_stores_chunk_text": False,
            "storage": "database",
        }

    # ---- ingestion -----------------------------------------------------
    async def ingest_document(
        self,
        *,
        tenant_id: str,
        title: str,
        text: str,
        lang: str = "ja",
        entity_type: str = "company",
        acl_tags: list[str] | None = None,
        entity_ids: list[str] | None = None,
        valid_from: str = "",
        valid_to: str | None = None,
        source_table: str = "kb_documents",
        source_pk: str = "",
        document_id: str | None = None,
        chunking_strategy: str | None = None,
        is_synthetic: bool = False,
        structured_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        strategy = chunking_strategy or self.settings.default_chunking_strategy
        if strategy not in SUPPORTED_CHUNKING_STRATEGIES:
            raise ValueError(
                f"Unknown chunking strategy '{strategy}'. Must be one of "
                f"{SUPPORTED_CHUNKING_STRATEGIES}."
            )
        acl = list(acl_tags or ["role:analyst", "role:approver", "role:admin"])
        pk = source_pk or hashlib.sha256(f"{tenant_id}|{title}".encode()).hexdigest()[:16]
        doc_id = document_id or f"doc_{tenant_id}_{entity_type}_{pk}_{lang}"
        record = KnowledgeDocumentRecord(
            doc_id=doc_id,
            tenant_id=tenant_id,
            entity_type=entity_type,
            title=title,
            text=text,
            source_table=source_table,
            source_view="",
            source_pk=pk,
            entity_ids=list(entity_ids or []),
            acl_tags=acl,
            valid_from=valid_from or _now_iso(),
            valid_to=valid_to,
            updated_at=_now_iso(),
            lang=lang,
            is_synthetic=is_synthetic,
            structured_metadata=dict(structured_metadata or {}),
        )
        existing = await self.session.get(KBDocumentORM, doc_id)
        if existing is not None and existing.tenant_id != tenant_id:
            raise PermissionError(f"Document '{doc_id}' belongs to another tenant.")
        if existing is not None and existing.content_hash == record.content_hash:
            count = await self._chunk_count(tenant_id, doc_id)
            return {
                "document_id": doc_id,
                "tenant_id": tenant_id,
                "status": "skipped_unchanged",
                "chunks_upserted": 0,
                "chunks_total": count,
                "pii_redactions": 0,
                "chunking_strategy": strategy,
                "provenance": self.provenance(tenant_id),
            }

        # PII redaction BEFORE chunking/embedding/indexing.
        pii = self.redactor.redact(text)
        chunks = chunk_document(record, pii.redacted_text, strategy=strategy)
        embedder = self.embedder_for(tenant_id)
        vectors = embedder.embed_documents([c.text for c in chunks])
        assert_dimensions(vectors, embedder.dimensions, source=embedder.provider)

        # Delete propagation for the previous version (DB + vector store).
        old_ids = await self._delete_chunks(tenant_id, doc_id)
        if old_ids:
            self.vector_store.delete_vectors(namespace=tenant_id, ids=old_ids)

        if existing is None:
            existing = KBDocumentORM(id=doc_id, tenant_id=tenant_id)
            self.session.add(existing)
        existing.title = title
        existing.pillar = entity_type
        existing.entity_type = entity_type
        existing.source_table = source_table
        existing.source_pk = pk
        existing.entity_ids = list(entity_ids or [])
        existing.acl_tags = acl
        existing.content_hash = record.content_hash
        existing.metadata_json = dict(structured_metadata or {})
        existing.lang = lang
        existing.is_synthetic = is_synthetic
        existing.valid_from = record.valid_from
        existing.valid_to = valid_to
        existing.chunking_strategy = strategy
        existing.embedding_model = embedder.model
        existing.embedding_mode = embedder.mode
        await self.session.flush()

        batch: list[tuple[str, list[float], dict[str, Any]]] = []
        for chunk, vector in zip(chunks, vectors, strict=True):
            self.session.add(
                KBChunkORM(
                    id=chunk.chunk_id,
                    tenant_id=tenant_id,
                    lang=lang,
                    is_synthetic=is_synthetic,
                    document_id=doc_id,
                    chunk_index=chunk.chunk_index,
                    text=chunk.text,
                    tokenized_text=build_tokenized_tsvector_string(chunk.text),
                    source_table=source_table,
                    entity_ids=list(chunk.entity_ids),
                    acl_tags=list(chunk.acl_tags),
                    pinecone_vector_id=chunk.chunk_id,
                    entity_type=entity_type,
                    embedding=vector,
                    metadata_json=dict(chunk.metadata),
                    valid_from=chunk.valid_from,
                    valid_to=chunk.valid_to,
                    parent_chunk_id=chunk.parent_chunk_id,
                )
            )
            batch.append((chunk.chunk_id, vector, build_pinecone_metadata(chunk)))
        await self.session.flush()
        self.vector_store.upsert_vectors(namespace=tenant_id, vectors=batch)
        return {
            "document_id": doc_id,
            "tenant_id": tenant_id,
            "status": "indexed",
            "chunks_upserted": len(batch),
            "chunks_total": len(batch),
            "chunks_deleted": len(old_ids),
            "pii_redactions": pii.total_redactions,
            "chunking_strategy": strategy,
            "provenance": self.provenance(tenant_id),
        }

    async def _chunk_count(self, tenant_id: str, document_id: str) -> int:
        rows = (
            await self.session.execute(
                select(KBChunkORM.id).where(
                    KBChunkORM.tenant_id == tenant_id,
                    KBChunkORM.document_id == document_id,
                )
            )
        ).all()
        return len(rows)

    async def _delete_chunks(self, tenant_id: str, document_id: str) -> list[str]:
        ids = [
            str(r[0])
            for r in (
                await self.session.execute(
                    select(KBChunkORM.id).where(
                        KBChunkORM.tenant_id == tenant_id,
                        KBChunkORM.document_id == document_id,
                    )
                )
            ).all()
        ]
        if ids:
            await self.session.execute(
                delete(KBChunkORM).where(
                    KBChunkORM.tenant_id == tenant_id,
                    KBChunkORM.document_id == document_id,
                )
            )
            await self.session.flush()
        return ids

    async def delete_document(self, *, tenant_id: str, document_id: str) -> dict[str, Any]:
        doc = await self.session.get(KBDocumentORM, document_id)
        if doc is None or doc.tenant_id != tenant_id:
            raise KeyError(f"Document '{document_id}' not found for tenant '{tenant_id}'.")
        chunk_ids = await self._delete_chunks(tenant_id, document_id)
        if chunk_ids:
            self.vector_store.delete_vectors(namespace=tenant_id, ids=chunk_ids)
        await self.session.delete(doc)
        await self.session.flush()
        return {
            "document_id": document_id,
            "tenant_id": tenant_id,
            "status": "deleted",
            "chunks_deleted": len(chunk_ids),
            "provenance": self.provenance(tenant_id),
        }

    async def list_documents(
        self, *, tenant_id: str, caller_role: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        allowed = {f"role:{caller_role.strip().lower()}"}
        docs = (
            (
                await self.session.execute(
                    select(KBDocumentORM)
                    .where(KBDocumentORM.tenant_id == tenant_id)
                    .order_by(KBDocumentORM.id)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "document_id": d.id,
                "tenant_id": d.tenant_id,
                "title": d.title,
                "entity_type": d.entity_type or d.pillar,
                "lang": d.lang,
                "acl_tags": list(d.acl_tags),
                "entity_ids": list(d.entity_ids),
                "valid_from": d.valid_from,
                "valid_to": d.valid_to,
                "is_synthetic": d.is_synthetic,
                "chunking_strategy": d.chunking_strategy,
                "embedding_mode": d.embedding_mode,
            }
            for d in docs
            if not d.acl_tags or set(d.acl_tags) & allowed
        ]

    # ---- search --------------------------------------------------------
    async def search(
        self,
        *,
        tenant_id: str,
        caller_role: str,
        query: str,
        lang: str | None = None,
        entity_type: str | None = None,
        top_k: int | None = None,
        extra_acl_tags: list[str] | None = None,
        reference_iso: str | None = None,
        mode: str = "hybrid",
        _corrective: bool = True,
    ) -> dict[str, Any]:
        """Hybrid search; ACL/tenant/validity filtered before rerank."""
        limit = top_k or self.settings.retrieval_top_k
        reference = reference_iso or _now_iso()
        allowed = {f"role:{caller_role.strip().lower()}"}
        allowed.update(t.strip() for t in (extra_acl_tags or []) if t.strip())
        embedder = self.embedder_for(tenant_id)
        q_vec = embedder.embed_query(query)
        assert_dimensions([q_vec], embedder.dimensions, source=embedder.provider)

        chunks = (
            (
                await self.session.execute(
                    select(KBChunkORM).where(KBChunkORM.tenant_id == tenant_id)
                )
            )
            .scalars()
            .all()
        )
        eligible: dict[str, KBChunkORM] = {}
        for chunk in chunks:
            if lang and chunk.lang != lang:
                continue
            if entity_type and chunk.entity_type != entity_type:
                continue
            if chunk.acl_tags and not (set(chunk.acl_tags) & allowed):
                continue
            if not _within_validity(chunk.valid_from, chunk.valid_to, reference):
                continue
            eligible[chunk.id] = chunk

        dense_scores = await self._dense_scores(tenant_id, q_vec, eligible)
        lexical_scores = await self._lexical_scores(tenant_id, query, eligible)

        ranked_lists: list[list[str]] = []
        if mode in ("hybrid", "dense_only") and dense_scores:
            ranked_lists.append(
                [cid for cid, _ in sorted(dense_scores.items(), key=lambda kv: (-kv[1], kv[0]))]
            )
        if mode in ("hybrid", "keyword_only") and lexical_scores:
            ranked_lists.append(
                [
                    cid
                    for cid, _ in sorted(lexical_scores.items(), key=lambda kv: (-kv[1], kv[0]))
                    if lexical_scores[cid] > 0
                ]
            )
        fused = reciprocal_rank_fusion(ranked_lists, rrf_k=60)
        hits: list[dict[str, Any]] = []
        for chunk_id, rrf in fused[: limit * 4]:
            chunk_row = eligible.get(chunk_id)
            if chunk_row is None:
                continue
            lex = lexical_scores.get(chunk_id, 0.0)
            den = dense_scores.get(chunk_id, 0.0)
            if mode == "keyword_only":
                score = lex
            elif mode == "dense_only":
                score = den
            else:
                score = min(1.0, 0.45 * rrf + 0.40 * lex + 0.15 * den)
            hits.append(
                {
                    "chunk_id": chunk_row.id,
                    "document_id": chunk_row.document_id,
                    "tenant_id": chunk_row.tenant_id,
                    "text": chunk_row.text,
                    "score": round(score, 4),
                    "rrf_score": rrf,
                    "lexical_score": round(lex, 4),
                    "dense_score": round(den, 4),
                    "source_table": chunk_row.source_table,
                    "entity_type": chunk_row.entity_type,
                    "entity_ids": list(chunk_row.entity_ids),
                    "acl_tags": list(chunk_row.acl_tags),
                    "lang": chunk_row.lang,
                    "valid_from": chunk_row.valid_from,
                    "valid_to": chunk_row.valid_to,
                    "parent_chunk_id": chunk_row.parent_chunk_id,
                    "is_synthetic": chunk_row.is_synthetic,
                    "metadata": dict(chunk_row.metadata_json or {}),
                }
            )
        hits.sort(key=lambda h: (-float(h["score"]), str(h["chunk_id"])))

        # Corrective path: weak top score -> one expanded-query retry
        # (ontology terms), merged by chunk id keeping the better score.
        corrective = {"performed": False, "status": "grounded_kb"}
        threshold = float(self.settings.relevance_threshold)
        if _corrective and hits and float(hits[0]["score"]) < threshold:
            expanded = await self._expanded_query(tenant_id, query, lang or "ja")
            if expanded != query:
                retry = await self._search_no_corrective(
                    tenant_id=tenant_id,
                    caller_role=caller_role,
                    query=expanded,
                    lang=lang,
                    entity_type=entity_type,
                    top_k=limit,
                    extra_acl_tags=extra_acl_tags,
                    reference_iso=reference,
                    mode=mode,
                )
                by_id = {h["chunk_id"]: h for h in hits}
                for hit in retry:
                    prev = by_id.get(hit["chunk_id"])
                    if prev is None or float(hit["score"]) > float(prev["score"]):
                        by_id[hit["chunk_id"]] = hit
                hits = sorted(
                    by_id.values(), key=lambda h: (-float(h["score"]), str(h["chunk_id"]))
                )
                corrective = {"performed": True, "status": "corrective_retry", "query": expanded}
        if not hits or float(hits[0]["score"]) < threshold:
            corrective["status"] = "insufficient_evidence"

        rerank_fallback = False
        if hits:
            try:
                hits = self.reranker.rerank(query, hits[: limit * 2], top_k=limit)
            except Exception:
                if self.settings.rerank_failure_policy != "fallback_unreranked":
                    raise
                rerank_fallback = True
                hits = hits[:limit]
        provenance = self.provenance(tenant_id)
        provenance["rerank_fallback"] = rerank_fallback
        provenance["corrective"] = corrective
        provenance["entity_context"] = await self.entity_context(
            tenant_id=tenant_id, caller_role=caller_role, text=query
        )
        return {"tenant_id": tenant_id, "query": query, "hits": hits, "provenance": provenance}

    async def _search_no_corrective(self, **kwargs: Any) -> list[dict[str, Any]]:
        result = await self.search(**kwargs, _corrective=False)
        return list(result["hits"])

    async def _dense_scores(
        self, tenant_id: str, q_vec: list[float], eligible: dict[str, KBChunkORM]
    ) -> dict[str, float]:
        if self.vector_store.mode == "pinecone":
            pairs = self.vector_store.query(
                namespace=tenant_id, vector=q_vec, top_k=max(len(eligible), 1)
            )
            return {cid: float(s) for cid, s in pairs if cid in eligible}
        if self.vector_store.mode == "pgvector" and self._is_postgres():
            literal = "[" + ",".join(repr(float(v)) for v in q_vec) + "]"
            rows = (
                await self.session.execute(
                    build_pgvector_cosine_query(),
                    {
                        "tenant_id": tenant_id,
                        "query_vector": literal,
                        "top_k": max(len(eligible), 1),
                    },
                )
            ).all()
            return {
                str(r[0]): max(0.0, min(1.0, (float(r[1]) + 1.0) / 2.0))
                for r in rows
                if str(r[0]) in eligible
            }
        # local / pgvector-on-SQLite: cosine over stored JSON embeddings.
        return {
            cid: _cosine(q_vec, list(chunk.embedding))
            for cid, chunk in eligible.items()
            if chunk.embedding
        }

    async def _lexical_scores(
        self, tenant_id: str, query: str, eligible: dict[str, KBChunkORM]
    ) -> dict[str, float]:
        if self._is_postgres():
            tokens = " ".join(tokenize_for_fts(query))
            if tokens:
                rows = (
                    await self.session.execute(
                        build_fts_query(),
                        {
                            "tenant_id": tenant_id,
                            "query_tokens": tokens,
                            "top_k": max(len(eligible), 1),
                        },
                    )
                ).all()
                raw = {str(r[0]): float(r[1]) for r in rows if str(r[0]) in eligible}
                peak = max(raw.values(), default=0.0) or 1.0
                return {cid: round(score / peak, 4) for cid, score in raw.items()}
        return {
            cid: score_fts_match(query, chunk.tokenized_text) for cid, chunk in eligible.items()
        }

    def _is_postgres(self) -> bool:
        bind = self.session.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    async def _expanded_query(self, tenant_id: str, query: str, lang: str) -> str:
        entities = await self.list_entities(tenant_id=tenant_id, caller_role="admin")
        terms: list[str] = []
        for entity in entities:
            label = entity.get("label_ja" if lang == "ja" else "label_en", "")
            if label:
                terms.append(str(label))
        suffix = " ".join(terms[:4])
        return f"{query} {suffix}".strip() if suffix else query

    # ---- ontology ------------------------------------------------------
    async def upsert_entity(
        self, *, tenant_id: str, entity: dict[str, Any], is_synthetic: bool = False
    ) -> dict[str, Any]:
        entity_type = str(entity["entity_type"])
        row_id = f"{tenant_id}:{entity_type}"
        row = await self.session.get(OntologyEntityORM, row_id)
        if row is None:
            row = OntologyEntityORM(id=row_id, tenant_id=tenant_id, entity_type=entity_type)
            self.session.add(row)
        row.label_ja = str(entity.get("label_ja", ""))
        row.label_en = str(entity.get("label_en", ""))
        row.source_view = str(entity.get("source_view", ""))
        row.source_table = str(entity.get("source_table", ""))
        row.primary_key = str(entity.get("primary_key", "id"))
        row.acl_tags = list(entity.get("acl_tags", []))
        row.attributes = list(entity.get("attributes", []))
        row.decision_fields = dict(entity.get("decision_fields", {}))
        row.authority_role = str(entity.get("authority_role", ""))
        row.is_synthetic = is_synthetic
        await self.session.flush()
        return self._entity_dict(row)

    async def upsert_relation(
        self, *, tenant_id: str, relation: dict[str, Any], is_synthetic: bool = False
    ) -> dict[str, Any]:
        name = str(relation["name"])
        row_id = f"{tenant_id}:{name}"
        row = await self.session.get(OntologyRelationORM, row_id)
        if row is None:
            row = OntologyRelationORM(id=row_id, tenant_id=tenant_id, name=name)
            self.session.add(row)
        row.from_entity = str(relation.get("from_entity", ""))
        row.to_entity = str(relation.get("to_entity", ""))
        row.join_condition = str(relation.get("join_condition", ""))
        row.description_ja = str(relation.get("description_ja", ""))
        row.description_en = str(relation.get("description_en", ""))
        row.is_synthetic = is_synthetic
        await self.session.flush()
        return {
            "name": row.name,
            "from_entity": row.from_entity,
            "to_entity": row.to_entity,
            "join_condition": row.join_condition,
            "description_ja": row.description_ja,
            "description_en": row.description_en,
            "is_synthetic": row.is_synthetic,
        }

    @staticmethod
    def _entity_dict(row: OntologyEntityORM) -> dict[str, Any]:
        return {
            "entity_type": row.entity_type,
            "label_ja": row.label_ja,
            "label_en": row.label_en,
            "source_view": row.source_view,
            "source_table": row.source_table,
            "primary_key": row.primary_key,
            "acl_tags": list(row.acl_tags),
            "attributes": list(row.attributes),
            "decision_fields": dict(row.decision_fields),
            "authority_role": row.authority_role,
            "is_synthetic": row.is_synthetic,
        }

    async def list_entities(self, *, tenant_id: str, caller_role: str) -> list[dict[str, Any]]:
        allowed = {f"role:{caller_role.strip().lower()}"}
        rows = (
            (
                await self.session.execute(
                    select(OntologyEntityORM)
                    .where(OntologyEntityORM.tenant_id == tenant_id)
                    .order_by(OntologyEntityORM.entity_type)
                )
            )
            .scalars()
            .all()
        )
        return [self._entity_dict(r) for r in rows if not r.acl_tags or set(r.acl_tags) & allowed]

    async def list_relations(self, *, tenant_id: str) -> list[dict[str, Any]]:
        rows = (
            (
                await self.session.execute(
                    select(OntologyRelationORM)
                    .where(OntologyRelationORM.tenant_id == tenant_id)
                    .order_by(OntologyRelationORM.name)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "name": r.name,
                "from_entity": r.from_entity,
                "to_entity": r.to_entity,
                "join_condition": r.join_condition,
                "description_ja": r.description_ja,
                "description_en": r.description_en,
                "is_synthetic": r.is_synthetic,
            }
            for r in rows
        ]

    async def entity_context(
        self, *, tenant_id: str, caller_role: str, text: str
    ) -> list[dict[str, Any]]:
        """Ontology entities mentioned in text (decision-context lookup)."""
        entities = await self.list_entities(tenant_id=tenant_id, caller_role=caller_role)
        lowered = text.lower()
        matched = []
        for entity in entities:
            needles = [
                str(entity["entity_type"]).lower(),
                str(entity["label_en"]).lower(),
                str(entity["label_ja"]),
            ]
            if any(n and n in lowered for n in needles):
                matched.append(entity)
        return matched

    async def seed_demo_ontology(self, *, repo_root: str | Path | None = None) -> dict[str, Any]:
        """Persist demo ontology YAML (labelled synthetic) into DB."""
        root = Path(repo_root) if repo_root else find_repo_root()
        catalog = load_ontology_catalog(root / "config" / "ontology_demo.yaml")
        for spec in catalog.entities.values():
            await self.upsert_entity(
                tenant_id=catalog.tenant_id,
                entity={
                    "entity_type": spec.entity_type,
                    "label_ja": spec.label_ja,
                    "label_en": spec.label_en,
                    "source_view": spec.source_view,
                    "source_table": spec.source_table,
                    "primary_key": spec.primary_key,
                    "acl_tags": list(spec.acl_tags),
                    "attributes": list(spec.attributes),
                    "decision_fields": dict(spec.decision_fields),
                },
                is_synthetic=True,
            )
        for rel in catalog.relations:
            await self.upsert_relation(
                tenant_id=catalog.tenant_id,
                relation={
                    "name": rel.name,
                    "from_entity": rel.from_entity,
                    "to_entity": rel.to_entity,
                    "join_condition": rel.join_condition,
                    "description_ja": rel.description_ja,
                    "description_en": rel.description_en,
                },
                is_synthetic=True,
            )
        return {
            "tenant_id": catalog.tenant_id,
            "entities": len(catalog.entities),
            "relations": len(catalog.relations),
            "is_synthetic": True,
        }
