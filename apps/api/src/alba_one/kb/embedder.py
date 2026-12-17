"""Embedding providers (`kb/embedder.py`, Step 6).

Live: OpenAI-compatible ``POST {GATEWAY_BASE_URL}/embeddings`` through the
configured gateway (Portkey/Bifrost/TensorZero/Mesh/OpenAI/OpenRouter) with
tenant/task/prompt-version metadata headers. Dimension mismatch fails
closed — a wrong-size vector is never indexed or queried.

Fake: deterministic hash embedder, labelled ``mode=fake`` everywhere it is
reported; forbidden in staging/production by startup checks.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Protocol

import httpx

from alba_one.gateway.routing import GatewayCallMetadata, build_gateway_headers


class EmbeddingDimensionError(ValueError):
    """Raised when a provider returns vectors of unexpected dimension."""


class EmbeddingProvider(Protocol):
    mode: str
    provider: str
    model: str
    dimensions: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


def assert_dimensions(vectors: list[list[float]], expected: int, *, source: str) -> None:
    for vec in vectors:
        if len(vec) != expected:
            raise EmbeddingDimensionError(
                f"Embedding dimension mismatch from {source}: got {len(vec)}, "
                f"configured EMBEDDING_DIMENSIONS={expected}. Refusing to index/query."
            )


class DeterministicHashEmbedder:
    """Labelled fake embedder for local/test (never a live model)."""

    mode = "fake"
    provider = "deterministic_hash"

    def __init__(self, dimensions: int = 1536, model: str = "deterministic-hash") -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be positive.")
        self.dimensions = dimensions
        self.model = model

    def _vec(self, text: str) -> list[float]:
        tokens = text.lower().split() or [text]
        vec = [0.0] * self.dimensions
        for tok in tokens:
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            for i in range(0, len(digest), 2):
                idx = ((digest[i] << 8) | digest[i + 1]) % self.dimensions
                sign = 1.0 if (digest[i] & 1) == 0 else -1.0
                vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [round(v / norm, 6) for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


class GatewayEmbedder:
    """Live OpenAI-compatible embeddings client routed through the gateway."""

    mode = "live"

    def __init__(
        self,
        *,
        tenant_id: str,
        embedding_model: str,
        embedding_dimensions: int,
        gateway_provider: str,
        gateway_base_url: str,
        gateway_api_key: str,
        openai_api_key: str = "",
        extra_headers: dict[str, str] | None = None,
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.provider = gateway_provider.strip().lower()
        self.model = embedding_model
        self.dimensions = embedding_dimensions
        self.base_url = gateway_base_url.rstrip("/")
        metadata = GatewayCallMetadata(
            tenant_id=tenant_id, task="kb_embedding", prompt_version="embed_v1.0"
        )
        self._headers = build_gateway_headers(
            provider=self.provider,
            gateway_api_key=gateway_api_key,
            metadata=metadata,
            extra_headers=extra_headers,
        )
        # Portkey pass-through uses the upstream key as bearer (existing convention).
        if self.provider == "portkey" and openai_api_key:
            self._headers["Authorization"] = f"Bearer {openai_api_key}"
        self._timeout = timeout_seconds
        self._client = http_client

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        body: dict[str, Any] = {
            "model": self.model,
            "input": texts,
            "dimensions": self.dimensions,
        }
        client = self._client or httpx.Client(timeout=self._timeout)
        close_after = self._client is None
        try:
            resp = client.post(f"{self.base_url}/embeddings", headers=self._headers, json=body)
            resp.raise_for_status()
            data = resp.json()
        finally:
            if close_after:
                client.close()
        rows = sorted(data.get("data", []), key=lambda r: int(r.get("index", 0)))
        vectors = [[float(v) for v in row["embedding"]] for row in rows]
        if len(vectors) != len(texts):
            raise EmbeddingDimensionError(
                f"Embedding count mismatch: sent {len(texts)}, got {len(vectors)}."
            )
        assert_dimensions(vectors, self.dimensions, source=f"gateway:{self.provider}")
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def create_gateway_embeddings(**kwargs: Any) -> GatewayEmbedder:
    """Back-compat factory (previously returned langchain OpenAIEmbeddings)."""
    return GatewayEmbedder(**kwargs)


def build_embedder(settings: Any, *, tenant_id: str) -> EmbeddingProvider:
    """Settings-driven embedder; fake is labelled, live fails closed on config."""
    if settings.embedding_mode == "fake":
        return DeterministicHashEmbedder(
            dimensions=settings.embedding_dimensions, model=settings.embedding_model
        )
    return GatewayEmbedder(
        tenant_id=tenant_id,
        embedding_model=settings.embedding_model,
        embedding_dimensions=settings.embedding_dimensions,
        gateway_provider=settings.gateway_provider,
        gateway_base_url=settings.gateway_base_url,
        gateway_api_key=settings.gateway_api_key,
        openai_api_key=settings.openai_api_key,
        extra_headers=settings.gateway_extra_headers,
        timeout_seconds=settings.llm_timeout_seconds,
    )
