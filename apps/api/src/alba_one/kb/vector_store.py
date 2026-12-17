"""Vector stores (`kb/vector_store.py`, Step 6).

One interface, three modes:
- ``pinecone``: real Pinecone data-plane REST client. Metadata-only
  (allowlisted keys, NEVER chunk text), ``namespace=tenant_id``.
- ``pgvector``: vectors live in Postgres ``kb_chunks.embedding`` (native
  ``vector`` column); dense search is SQL cosine (``<=>``). This class is
  the sync no-op + SQL builder; the DB row written at ingest IS the index.
- ``local``: in-memory labelled fallback for local/test (SQLite scan in
  the retrieval service reads JSON embeddings from the DB).

Live Pinecone is a user gate (key/index/spend); tests use a mock transport.
"""

from __future__ import annotations

import math
from typing import Any, Protocol

import httpx
from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause

from alba_one.kb.indexer import assert_pinecone_metadata_safe


class VectorStore(Protocol):
    mode: str

    def upsert_vectors(
        self, *, namespace: str, vectors: list[tuple[str, list[float], dict[str, Any]]]
    ) -> int: ...
    def delete_vectors(self, *, namespace: str, ids: list[str]) -> int: ...
    def query(
        self, *, namespace: str, vector: list[float], top_k: int
    ) -> list[tuple[str, float]]: ...


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return max(0.0, min(1.0, (dot / (na * nb) + 1.0) / 2.0))


class LocalVectorStore:
    """Labelled local in-memory vector store (local/test only)."""

    mode = "local"

    def __init__(self) -> None:
        self.namespaces: dict[str, dict[str, tuple[list[float], dict[str, Any]]]] = {}

    def upsert_vectors(
        self, *, namespace: str, vectors: list[tuple[str, list[float], dict[str, Any]]]
    ) -> int:
        if not namespace.strip():
            raise ValueError("namespace (tenant_id) is required.")
        bucket = self.namespaces.setdefault(namespace, {})
        for vec_id, values, meta in vectors:
            assert_pinecone_metadata_safe(meta)
            if meta.get("tenant_id") != namespace:
                raise PermissionError("Vector tenant_id must match namespace.")
            bucket[vec_id] = (values, dict(meta))
        return len(vectors)

    def delete_vectors(self, *, namespace: str, ids: list[str]) -> int:
        bucket = self.namespaces.get(namespace, {})
        return sum(1 for vid in ids if bucket.pop(vid, None) is not None)

    def query(self, *, namespace: str, vector: list[float], top_k: int) -> list[tuple[str, float]]:
        scored = [
            (vid, _cosine(vector, values))
            for vid, (values, _meta) in self.namespaces.get(namespace, {}).items()
        ]
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:top_k]


class PineconeVectorStore:
    """Real Pinecone client (data-plane REST, metadata-only, tenant namespace)."""

    mode = "pinecone"

    def __init__(
        self,
        *,
        api_key: str,
        index_name: str,
        index_host: str = "",
        api_version: str = "2025-10",
        timeout_seconds: float = 15.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("PINECONE_API_KEY is required for VECTOR_STORE_MODE=pinecone.")
        if not index_name.strip():
            raise ValueError("PINECONE_INDEX_NAME is required for VECTOR_STORE_MODE=pinecone.")
        self.api_key = api_key
        self.index_name = index_name
        self._host = index_host.rstrip("/")
        if self._host and not self._host.startswith("https://"):
            self._host = f"https://{self._host}"
        self.api_version = api_version
        self._timeout = timeout_seconds
        self._client = http_client

    def _headers(self) -> dict[str, str]:
        return {
            "Api-Key": self.api_key,
            "Content-Type": "application/json",
            "X-Pinecone-Api-Version": self.api_version,
        }

    def _request(self, method: str, url: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        client = self._client or httpx.Client(timeout=self._timeout)
        close_after = self._client is None
        try:
            resp = client.request(method, url, headers=self._headers(), json=payload)
            resp.raise_for_status()
            return dict(resp.json()) if resp.content else {}
        finally:
            if close_after:
                client.close()

    def _index_host(self) -> str:
        if not self._host:
            data = self._request("GET", f"https://api.pinecone.io/indexes/{self.index_name}", None)
            host = str(data.get("host", "")).strip()
            if not host:
                raise RuntimeError(
                    f"Pinecone index '{self.index_name}' describe returned no host; "
                    "set PINECONE_HOST explicitly."
                )
            self._host = host if host.startswith("https://") else f"https://{host}"
        return self._host

    def upsert_vectors(
        self, *, namespace: str, vectors: list[tuple[str, list[float], dict[str, Any]]]
    ) -> int:
        if not vectors:
            return 0
        payload_vectors = []
        for vec_id, values, meta in vectors:
            assert_pinecone_metadata_safe(meta)
            if meta.get("tenant_id") != namespace:
                raise PermissionError("Vector tenant_id must match Pinecone namespace.")
            payload_vectors.append({"id": vec_id, "values": values, "metadata": meta})
        self._request(
            "POST",
            f"{self._index_host()}/vectors/upsert",
            {"namespace": namespace, "vectors": payload_vectors},
        )
        return len(payload_vectors)

    def delete_vectors(self, *, namespace: str, ids: list[str]) -> int:
        if not ids:
            return 0
        self._request(
            "POST",
            f"{self._index_host()}/vectors/delete",
            {"namespace": namespace, "ids": ids},
        )
        return len(ids)

    def query(self, *, namespace: str, vector: list[float], top_k: int) -> list[tuple[str, float]]:
        data = self._request(
            "POST",
            f"{self._index_host()}/query",
            {
                "namespace": namespace,
                "vector": vector,
                "topK": top_k,
                "includeMetadata": True,
                "includeValues": False,
                "filter": {"tenant_id": {"$eq": namespace}},
            },
        )
        return [
            (str(m["id"]), float(m.get("score", 0.0)))
            for m in data.get("matches", [])
            if isinstance(m, dict) and m.get("id")
        ]


class PgVectorStore:
    """Postgres pgvector mode: DB embedding column is the index (no external sync)."""

    mode = "pgvector"

    def upsert_vectors(
        self, *, namespace: str, vectors: list[tuple[str, list[float], dict[str, Any]]]
    ) -> int:
        for _vid, _values, meta in vectors:
            assert_pinecone_metadata_safe(meta)
            if meta.get("tenant_id") != namespace:
                raise PermissionError("Vector tenant_id must match tenant namespace.")
        return len(vectors)

    def delete_vectors(self, *, namespace: str, ids: list[str]) -> int:
        return len(ids)  # DB row deletion (service) removes the vector.

    def query(self, *, namespace: str, vector: list[float], top_k: int) -> list[tuple[str, float]]:
        raise NotImplementedError(
            "pgvector dense search runs as SQL in RetrievalService "
            "(build_pgvector_cosine_query), not via this sync interface."
        )


def build_pgvector_cosine_query() -> TextClause:
    """Postgres pgvector cosine-similarity query over ``kb_chunks``.

    Bind params: ``tenant_id``, ``query_vector`` (``[f,f,...]`` literal),
    ``top_k``. Tenant filter is in SQL; ACL/validity filtering happens in
    the service before rerank/LLM (defence in depth).
    """
    return text(
        "SELECT id, 1 - (embedding <=> CAST(:query_vector AS vector)) AS cosine_score "
        "FROM kb_chunks "
        "WHERE tenant_id = :tenant_id AND embedding IS NOT NULL "
        "ORDER BY embedding <=> CAST(:query_vector AS vector) "
        "LIMIT :top_k"
    )


def build_fts_query() -> TextClause:
    """Postgres FTS query over Sudachi-tokenized ``kb_chunks.tokenized_text``."""
    return text(
        "SELECT id, ts_rank(to_tsvector('simple', tokenized_text), "
        "plainto_tsquery('simple', :query_tokens)) AS fts_score "
        "FROM kb_chunks "
        "WHERE tenant_id = :tenant_id "
        "AND to_tsvector('simple', tokenized_text) @@ plainto_tsquery('simple', :query_tokens) "
        "ORDER BY fts_score DESC LIMIT :top_k"
    )


def build_vector_store(settings: Any) -> VectorStore:
    mode = settings.vector_store_mode
    if mode == "pinecone":
        return PineconeVectorStore(
            api_key=settings.pinecone_api_key,
            index_name=settings.pinecone_index_name,
            index_host=settings.pinecone_host,
            api_version=settings.pinecone_api_version,
        )
    if mode == "pgvector":
        return PgVectorStore()
    return LocalVectorStore()
