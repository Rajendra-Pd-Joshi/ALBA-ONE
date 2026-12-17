"""Step 6 tests: real ingestion/retrieval/KB (labelled fake/local modes).

No live paid calls: gateway embeddings + Pinecone + Cohere are exercised
through httpx mock transports; pgvector/FTS SQL is asserted as generated
Postgres SQL (live Postgres unverified in this VM).
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import _bootstrap  # noqa: F401
import httpx
import pytest

from alba_one.core.config import Settings, get_settings
from alba_one.core.startup_checks import evaluate_startup_environment
from alba_one.db.session import reset_engine_for_tests
from alba_one.kb.embedder import EmbeddingDimensionError, GatewayEmbedder
from alba_one.kb.service import RetrievalService
from alba_one.kb.vector_store import (
    PineconeVectorStore,
    build_fts_query,
    build_pgvector_cosine_query,
)
from alba_one.retrieval.reranker import HttpReranker

BASE_ENV = {
    "APP_ENV": "test",
    "AUTH_STUB_ENABLED": "true",
    "MAIN_MODEL": "gpt-4o-2024-08-06",
    "JUDGE_MODEL": "gpt-4o-2024-08-06",
    "EVAL_JUDGE_MODEL": "claude-3-5-sonnet-20241022",
    "EMBEDDING_MODEL": "text-embedding-3-large",
    "EMBEDDING_DIMENSIONS": "64",
    "EMBEDDING_MODE": "fake",
    "VECTOR_STORE_MODE": "local",
    "RERANK_MODE": "fake",
    "GATEWAY_BASE_URL": "https://api.portkey.ai/v1",
    "GATEWAY_API_KEY": "test",
    "OPENAI_API_KEY": "test",
    "PINECONE_API_KEY": "test",
    "PINECONE_INDEX_NAME": "alba-one-kb",
    "COHERE_API_KEY": "test",
    "REDIS_URL": "memory://",
    "AWS_REGION": "ap-northeast-1",
    "BEDROCK_GUARDRAIL_ID": "gr-test",
    "BEDROCK_GUARDRAIL_VERSION": "1",
    "MEM0_API_KEY": "test",
    "LANGSMITH_API_KEY": "test",
    "SEED_DEMO_DATA_ON_STARTUP": "true",
}


def _headers(user: str, role: str, tenant: str = "tenant_alba_demo") -> dict[str, str]:
    payload = {"sub": user, "tenant_id": tenant, "role": role, "lang": "en"}
    token = (
        "x." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".sig"
    )
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra: str) -> Iterator[Any]:
    env = {**BASE_ENV, "DATABASE_URL": f"sqlite:///{tmp_path}/alba.db", **extra}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    reset_engine_for_tests()
    from alba_one.cache.rate_limit import _LIMITER_CACHE

    _LIMITER_CACHE.clear()
    from fastapi.testclient import TestClient

    from alba_one.api.main import create_app

    try:
        with TestClient(create_app()) as client:
            yield client
    finally:
        get_settings.cache_clear()
        reset_engine_for_tests()
        _LIMITER_CACHE.clear()


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "main_model": "m",
        "judge_model": "j",
        "eval_judge_model": "e",
        "embedding_model": "text-embedding-3-large",
        "embedding_dimensions": 64,
        "gateway_base_url": "https://api.portkey.ai/v1",
        "gateway_api_key": "test",
        "openai_api_key": "test",
        "pinecone_api_key": "test",
        "pinecone_index_name": "alba-one-kb",
        "cohere_api_key": "test",
        "database_url": "sqlite:///:memory:",
        "redis_url": "memory://",
        "aws_region": "ap-northeast-1",
        "bedrock_guardrail_id": "gr-test",
        "bedrock_guardrail_version": "1",
        "mem0_api_key": "test",
        "langsmith_api_key": "test",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def test_ingest_search_en_jp_acl_pii_delete_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        steward = _headers("steward1", "knowledge_steward")
        analyst = _headers("analyst1", "analyst")
        viewer = _headers("viewer1", "viewer")

        # Seeded demo KB searchable EN + JP with provenance labels.
        status = client.get("/api/v1/kb/status", headers=analyst).json()
        assert status["total_documents"] == 26
        assert status["provenance"]["embedding_mode"] == "fake"
        assert status["provenance"]["vector_store_mode"] == "local"
        assert status["provenance"]["rerank_mode"] == "fake"

        en = client.post(
            "/api/v1/kb/search",
            json={"query": "cold chain delivery SLA berth", "lang": "en", "top_k": 5},
            headers=analyst,
        )
        assert en.status_code == 200, en.text
        assert en.json()["hits"], en.json()
        assert en.json()["provenance"]["pinecone_stores_chunk_text"] is False

        jp = client.post(
            "/api/v1/kb/search",
            json={"query": "東京港 バース 定温 配送 SLA", "lang": "ja", "top_k": 5},
            headers=analyst,
        )
        assert jp.status_code == 200, jp.text
        assert jp.json()["hits"], jp.json()

        # Ingest with PII: redacted before indexing, analyst-only ACL.
        doc = {
            "title": "Secret route memo",
            "text": (
                "Route TYO-OI-B3 cold chain SLA is 4 hours. "
                "Contact tanaka@example.com or 090-1234-5678 for escalation."
            ),
            "lang": "en",
            "entity_type": "route",
            "acl_tags": ["role:analyst"],
            "source_pk": "memo-1",
        }
        created = client.post("/api/v1/kb/documents", json=doc, headers=steward)
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["status"] == "indexed"
        assert body["pii_redactions"] >= 2
        doc_id = body["document_id"]

        # Idempotent re-ingest.
        again = client.post("/api/v1/kb/documents", json=doc, headers=steward).json()
        assert again["status"] == "skipped_unchanged"

        hits = client.post(
            "/api/v1/kb/search",
            json={"query": "TYO-OI-B3 cold chain SLA escalation", "lang": "en"},
            headers=analyst,
        ).json()["hits"]
        memo = [h for h in hits if h["document_id"] == doc_id]
        assert memo, hits
        assert "tanaka@example.com" not in memo[0]["text"]
        assert "090-1234-5678" not in memo[0]["text"]

        # ACL: viewer cannot see analyst-only doc; cross-tenant sees nothing.
        viewer_hits = client.post(
            "/api/v1/kb/search",
            json={"query": "TYO-OI-B3 cold chain SLA escalation", "lang": "en"},
            headers=viewer,
        ).json()["hits"]
        assert all(h["document_id"] != doc_id for h in viewer_hits)
        other = _headers("analyst2", "analyst", tenant="tenant_other")
        other_hits = client.post(
            "/api/v1/kb/search",
            json={"query": "cold chain SLA", "lang": "en"},
            headers=other,
        ).json()["hits"]
        assert other_hits == []

        # Analyst cannot ingest (kb:write is steward/admin).
        denied = client.post("/api/v1/kb/documents", json=doc, headers=analyst)
        assert denied.status_code == 403

        # Entities persisted from seed ontology + upsert.
        entities = client.get("/api/v1/kb/entities", headers=analyst).json()
        types = {e["entity_type"] for e in entities["entities"]}
        assert {"company", "product", "equipment", "vessel"} <= types
        assert entities["relations"]
        upsert = client.post(
            "/api/v1/kb/entities",
            json={
                "entity_type": "warehouse",
                "label_en": "Warehouse",
                "label_ja": "倉庫",
                "acl_tags": ["role:analyst"],
                "authority_role": "approver",
            },
            headers=steward,
        )
        assert upsert.status_code == 200, upsert.text

        # Delete propagation: gone from search + list.
        deleted = client.delete(f"/api/v1/kb/documents/{doc_id}", headers=steward)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["chunks_deleted"] >= 1
        after = client.post(
            "/api/v1/kb/search",
            json={"query": "TYO-OI-B3 cold chain SLA escalation", "lang": "en"},
            headers=analyst,
        ).json()["hits"]
        assert all(h["document_id"] != doc_id for h in after)


def test_knowledge_steward_sees_tenant_documents_and_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: steward got 0 search hits + empty document list while
    status counted the seeded docs (seed ACL tags omit the steward role).
    Steward must see the same tenant KB the analyst sees; cross-tenant
    steward still sees nothing."""
    with _client(tmp_path, monkeypatch) as client:
        steward = _headers("steward1", "knowledge_steward")
        analyst = _headers("analyst1", "analyst")

        status = client.get("/api/v1/kb/status", headers=steward).json()
        assert status["total_documents"] > 0, status

        steward_docs = client.get("/api/v1/kb/documents", headers=steward).json()["documents"]
        analyst_docs = client.get("/api/v1/kb/documents", headers=analyst).json()["documents"]
        assert steward_docs, "steward document list must not be empty"
        assert {d["document_id"] for d in analyst_docs} <= {d["document_id"] for d in steward_docs}

        hits = client.post(
            "/api/v1/kb/search",
            json={"query": "cold chain delivery SLA berth", "lang": "en", "top_k": 5},
            headers=steward,
        )
        assert hits.status_code == 200, hits.text
        assert hits.json()["hits"], hits.json()

        entities = client.get("/api/v1/kb/entities", headers=steward).json()
        assert entities["entities"], entities

        other_steward = _headers("steward2", "knowledge_steward", tenant="tenant_other")
        other_docs = client.get("/api/v1/kb/documents", headers=other_steward).json()["documents"]
        assert other_docs == []
        other_hits = client.post(
            "/api/v1/kb/search",
            json={"query": "cold chain SLA", "lang": "en"},
            headers=other_steward,
        ).json()["hits"]
        assert other_hits == []


def test_decision_uses_db_retrieval_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        analyst = _headers("analyst1", "analyst")
        resp = client.post(
            "/api/v1/decisions",
            json={
                "query": "Should we prioritize route TYO-OI-B3 delivery tomorrow?",
                "workflow_domain": "delivery_planning",
                "language": "en",
            },
            headers=analyst,
        )
        assert resp.status_code in (200, 201, 202), resp.text
        record = resp.json()
        provenance = record.get("retrieval_provenance") or {}
        assert provenance.get("embedding_mode") == "fake", record.keys()
        assert provenance.get("vector_store_mode") == "local"


def test_gateway_embedder_dimension_fail_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    embedder = GatewayEmbedder(
        tenant_id="t1",
        embedding_model="text-embedding-3-large",
        embedding_dimensions=64,
        gateway_provider="openai",
        gateway_base_url="https://gateway.example/v1",
        gateway_api_key="test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(EmbeddingDimensionError):
        embedder.embed_query("hello")


def test_pinecone_metadata_only_payload() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"matches": [{"id": "chk_1", "score": 0.9}]})
        return httpx.Response(200, json={"upsertedCount": 1})

    store = PineconeVectorStore(
        api_key="test",
        index_name="alba-one-kb",
        index_host="https://idx.example.pinecone.io",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    meta = {
        "chunk_id": "chk_1",
        "tenant_id": "tenant_a",
        "acl_tags": ["role:analyst"],
        "entity_type": "route",
        "lang": "en",
        "valid_from": "2026-01-01",
        "valid_to": "",
    }
    assert store.upsert_vectors(namespace="tenant_a", vectors=[("chk_1", [0.1] * 4, meta)]) == 1
    assert seen["body"]["namespace"] == "tenant_a"
    sent_meta = seen["body"]["vectors"][0]["metadata"]
    assert "text" not in sent_meta and set(sent_meta) == set(meta)
    with pytest.raises(ValueError):
        store.upsert_vectors(
            namespace="tenant_a",
            vectors=[("chk_2", [0.1], {**meta, "chunk_id": "chk_2", "text": "leak"})],
        )
    assert store.query(namespace="tenant_a", vector=[0.1] * 4, top_k=1) == [("chk_1", 0.9)]
    assert seen["body"]["filter"] == {"tenant_id": {"$eq": "tenant_a"}}


def test_pgvector_and_fts_sql_generation() -> None:
    cosine = str(build_pgvector_cosine_query())
    assert "embedding <=> CAST(:query_vector AS vector)" in cosine
    assert "tenant_id = :tenant_id" in cosine
    fts = str(build_fts_query())
    assert "to_tsvector('simple', tokenized_text)" in fts
    assert "plainto_tsquery('simple', :query_tokens)" in fts


def test_cohere_rerank_order_and_failure_policy() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "rerank-v4.0-pro"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.95},
                    {"index": 0, "relevance_score": 0.10},
                ]
            },
        )

    reranker = HttpReranker(
        provider="cohere_direct",
        model="rerank-v4.0-pro",
        cohere_api_key="test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    chunks = [
        {"chunk_id": "a", "text": "unrelated", "score": 0.9},
        {"chunk_id": "b", "text": "cold chain SLA", "score": 0.1},
    ]
    ranked = reranker.rerank("cold chain SLA", chunks, top_k=2)
    assert [c["chunk_id"] for c in ranked] == ["b", "a"]
    assert reranker.mode == "live"


def test_prod_fake_retrieval_modes_refused() -> None:
    env = {
        "APP_ENV": "production",
        "EMBEDDING_MODE": "fake",
        "RERANK_MODE": "fake",
        "VECTOR_STORE_MODE": "local",
        "LLM_MODE": "live",
        "BEDROCK_MODE": "live",
    }
    report = evaluate_startup_environment(env)
    joined = "\n".join(report.violations)
    assert "EMBEDDING_MODE=fake is forbidden" in joined
    assert "RERANK_MODE=fake is forbidden" in joined
    assert "VECTOR_STORE_MODE=local is forbidden" in joined


def test_service_rerank_fallback_labelled(tmp_path: Path) -> None:
    """Rerank failure: fallback_unreranked returns hybrid order, labelled."""

    class BoomReranker:
        mode = "live"
        provider = "cohere_direct"
        model = "rerank-v4.0-pro"

        def rerank(self, query: str, chunks: Any, *, top_k: int = 5) -> Any:
            raise RuntimeError("rerank down")

    async def run() -> dict[str, Any]:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from alba_one.db.session import create_engine_for_url, init_db

        engine = create_engine_for_url(f"sqlite:///{tmp_path}/svc.db")
        await init_db(engine)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        settings = _settings(rerank_failure_policy="fallback_unreranked")
        async with factory() as session:
            svc = RetrievalService(session, settings, reranker=BoomReranker())  # type: ignore[arg-type]
            await svc.ingest_document(
                tenant_id="tenant_a",
                title="SLA memo",
                text="Cold chain delivery SLA for berth TYO-OI-B3 is 4 hours.",
                lang="en",
                entity_type="route",
                acl_tags=["role:analyst"],
                source_pk="m1",
            )
            await session.commit()
            return await svc.search(
                tenant_id="tenant_a",
                caller_role="analyst",
                query="cold chain SLA berth",
                lang="en",
            )

    result = asyncio.run(run())
    assert result["hits"]
    assert result["provenance"]["rerank_fallback"] is True
