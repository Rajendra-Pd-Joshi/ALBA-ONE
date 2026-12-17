"""Long-Term Memory Service & Swappable Adapters (`memory/long_term.py`).

Implements User Answer 2:
- **Policy lives above the adapters** inside `MemoryService`:
  1. Write policy: only writes when `approval_id` is supplied OR `user_confirmed=True`.
  2. Pre-storage scrubbing: blocks leaked secrets (`scan_for_secrets`) and scrubs PII
     (`PIIRedactor.redact`) BEFORE any text is passed to an adapter (`Mem0`, `LangMem`, `InMemory`).
  3. Strict scoping by `tenant_id` + `user_id` (+ optional `team_id`).
  4. TTL expiry via injectable `clock: Callable[[], float]`.
  5. Conflict resolution: newer approved/confirmed fact with the same `topic_key` supersedes
     the older active fact (marked `superseded_by`, never deleted, invisible in list/search).
  6. User-visible list and complete deletion (`delete_memory`).
  7. Provenance: every item carries `source_decision_id` / `source_outcome_id` (when it came
     from a decision/outcome) plus `provider` / `provider_memory_id` naming the backing store.
- Adapters (`InMemoryLongTermAdapter`, `Mem0OSSAdapter`, `Mem0CloudAdapter`, `LangMemAdapter`,
  and `DbMemoryAdapter` in `memory/db_adapter.py`) implement `LongTermMemoryPort` and perform
  storage/retrieval/deletion only. Mem0 adapters keep a mirror (the provenance store, normally
  `DbMemoryAdapter`) because list/search, TTL, supersede and tenant/user scoping are enforced
  against the canonical `MemoryItem` records, not provider-side search.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

import httpx

from alba_one.guardrails.prompt_layer import scan_for_secrets
from alba_one.kb.fts import score_fts_match, tokenize_for_fts
from alba_one.kb.pii import PIIRedactor

MemoryTypeLiteral = Literal[
    "user_preference",
    "glossary_clarification",
    "approved_decision_rationale",
    "approved_decision_fact",
    "outcome_learning",
]

MEMORY_TYPES: tuple[MemoryTypeLiteral, ...] = (
    "user_preference",
    "glossary_clarification",
    "approved_decision_rationale",
    "approved_decision_fact",
    "outcome_learning",
)


@dataclass(frozen=True)
class MemoryItem:
    """Canonical long-term memory record managed by `MemoryService`."""

    memory_id: str
    tenant_id: str
    user_id: str
    team_id: str | None
    memory_type: MemoryTypeLiteral
    topic_key: str
    content: str
    lang: str
    created_at_epoch: float
    expires_at_epoch: float
    approval_id: str | None = None
    user_confirmed: bool = False
    superseded_by: str | None = None
    # Step 8 provenance: originating decision/outcome and backing provider.
    source_decision_id: str | None = None
    source_outcome_id: str | None = None
    provider: str = "in_memory"
    provider_memory_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class LongTermMemoryPort(Protocol):
    """Minimal storage interface implemented by `in_memory`, `mem0`, and `langmem` adapters."""

    def put_raw(self, item: MemoryItem) -> None: ...
    def list_raw(self, *, tenant_id: str) -> list[MemoryItem]: ...
    def delete_raw(self, *, tenant_id: str, memory_id: str) -> bool: ...


class InMemoryLongTermAdapter(LongTermMemoryPort):
    """In-memory adapter implementing `LongTermMemoryPort` for unit and contract tests."""

    def __init__(self) -> None:
        self._by_tenant: dict[str, dict[str, MemoryItem]] = {}

    def put_raw(self, item: MemoryItem) -> None:
        self._by_tenant.setdefault(item.tenant_id, {})[item.memory_id] = item

    def list_raw(self, *, tenant_id: str) -> list[MemoryItem]:
        return list(self._by_tenant.get(tenant_id, {}).values())

    def delete_raw(self, *, tenant_id: str, memory_id: str) -> bool:
        return self._by_tenant.get(tenant_id, {}).pop(memory_id, None) is not None


def _provider_metadata(item: MemoryItem) -> dict[str, Any]:
    """Provenance metadata sent to a Mem0 provider (``None`` values dropped)."""
    raw: dict[str, Any] = {
        "memory_id": item.memory_id,
        "tenant_id": item.tenant_id,
        "user_id": item.user_id,
        "team_id": item.team_id,
        "memory_type": item.memory_type,
        "topic_key": item.topic_key,
        "lang": item.lang,
        "approval_id": item.approval_id,
        "source_decision_id": item.source_decision_id,
        "source_outcome_id": item.source_outcome_id,
        "created_at_epoch": item.created_at_epoch,
        "expires_at_epoch": item.expires_at_epoch,
    }
    return {k: v for k, v in raw.items() if v is not None}


def _extract_provider_id(result: Any) -> str | None:
    """Capture a provider memory id from dict / list / ``results`` response shapes."""
    if isinstance(result, str) and result.strip():
        return result.strip()
    if isinstance(result, dict):
        for key in ("id", "memory_id", "provider_memory_id"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for key in ("results", "memories", "data"):
            nested = _extract_provider_id(result.get(key))
            if nested:
                return nested
    if isinstance(result, (list, tuple)):
        for entry in result:
            nested = _extract_provider_id(entry)
            if nested:
                return nested
    return None


def _mirror_lookup(
    mirror: LongTermMemoryPort, *, tenant_id: str, memory_id: str
) -> MemoryItem | None:
    for item in mirror.list_raw(tenant_id=tenant_id):
        if item.memory_id == memory_id:
            return item
    return None


class Mem0OSSAdapter(LongTermMemoryPort):
    """Self-hosted open-source `mem0ai` adapter (`Memory.from_config`) backed by `pgvector`.

    Honest scope: writes/deletes go to the Mem0 instance when one is present
    (``live=True`` constructs it via ``Memory.from_config``; tests inject a mock
    via ``mem0_instance``). ``list_raw``/search are mirror-backed — the mirror
    (``DbMemoryAdapter`` in production wiring, in-memory by default) is the
    provenance store holding canonical items, provider ids, TTL and supersede
    state. With ``live=False`` and no instance this is mirror-only (labelled by
    the mirror's provider), which is the pre-Step-8 contract behaviour.
    """

    def __init__(
        self,
        *,
        gateway_base_url: str,
        gateway_api_key: str,
        main_model: str,
        embedding_model: str,
        embedding_dims: int = 1536,
        pg_host: str = "localhost",
        pg_port: int = 5432,
        pg_db: str = "alba_one",
        pg_user: str = "alba",
        pg_password: str = "alba_dev_password",
        mem0_instance: Any | None = None,
        live: bool = False,
        mirror: LongTermMemoryPort | None = None,
    ) -> None:
        self.config_dict = self.build_mem0_config(
            gateway_base_url=gateway_base_url,
            gateway_api_key=gateway_api_key,
            main_model=main_model,
            embedding_model=embedding_model,
            embedding_dims=embedding_dims,
            pg_host=pg_host,
            pg_port=pg_port,
            pg_db=pg_db,
            pg_user=pg_user,
            pg_password=pg_password,
        )
        self.live = live
        self._mirror: LongTermMemoryPort = mirror or InMemoryLongTermAdapter()
        self._mem0 = mem0_instance
        if self._mem0 is None and live:
            try:
                from mem0 import Memory
            except ImportError as exc:
                raise RuntimeError(
                    "MEMORY_MODE=mem0_oss (live) requires the 'mem0ai' package, "
                    "which is not installed. Install the mcp-memory extra "
                    "(mem0ai) or use MEMORY_MODE=local_db / mem0_cloud."
                ) from exc
            self._mem0 = Memory.from_config(self.config_dict)

    @staticmethod
    def build_mem0_config(
        *,
        gateway_base_url: str,
        gateway_api_key: str,
        main_model: str,
        embedding_model: str,
        embedding_dims: int,
        pg_host: str,
        pg_port: int,
        pg_db: str,
        pg_user: str,
        pg_password: str,
    ) -> dict[str, Any]:
        """Construct the verified `mem0ai` OSS `Memory.from_config(...)` dictionary."""
        return {
            "vector_store": {
                "provider": "pgvector",
                "config": {
                    "dbname": pg_db,
                    "collection_name": "alba_one_mem0_memories",
                    "embedding_model_dims": embedding_dims,
                    "user": pg_user,
                    "password": pg_password,
                    "host": pg_host,
                    "port": pg_port,
                },
            },
            "llm": {
                "provider": "openai",
                "config": {
                    "model": main_model,
                    "api_key": gateway_api_key,
                    "openai_base_url": gateway_base_url,
                    "temperature": 0.0,
                },
            },
            "embedder": {
                "provider": "openai",
                "config": {
                    "model": embedding_model,
                    "api_key": gateway_api_key,
                    "openai_base_url": gateway_base_url,
                    "embedding_dims": embedding_dims,
                },
            },
            "version": "v1.1",
        }

    def put_raw(self, item: MemoryItem) -> None:
        # Supersede bookkeeping updates the mirror only: re-adding a superseded
        # item to the provider would resurrect the stale fact provider-side.
        if self._mem0 is not None and item.superseded_by is None:
            result = self._mem0.add(
                messages=[{"role": "user", "content": item.content}],
                user_id=f"{item.tenant_id}:{item.user_id}",
                metadata=_provider_metadata(item),
            )
            item = replace(
                item,
                provider="mem0_oss",
                provider_memory_id=_extract_provider_id(result) or item.provider_memory_id,
            )
        self._mirror.put_raw(item)

    def list_raw(self, *, tenant_id: str) -> list[MemoryItem]:
        return self._mirror.list_raw(tenant_id=tenant_id)

    def delete_raw(self, *, tenant_id: str, memory_id: str) -> bool:
        if self._mem0 is not None:
            existing = _mirror_lookup(self._mirror, tenant_id=tenant_id, memory_id=memory_id)
            provider_id = (existing.provider_memory_id if existing else None) or memory_id
            self._mem0.delete(memory_id=provider_id)
        return self._mirror.delete_raw(tenant_id=tenant_id, memory_id=memory_id)


class Mem0CloudAdapter(LongTermMemoryPort):
    """Mem0 Cloud (``https://api.mem0.ai``) adapter over httpx.

    Same honest scope as `Mem0OSSAdapter`: add/delete hit the provider API;
    ``list_raw``/search are mirror-backed (provenance store). Content reaching
    this adapter has already been secret-blocked and PII-scrubbed by
    `MemoryService`. ``transport`` is injectable so tests use
    ``httpx.MockTransport`` — no live calls in tests.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.mem0.ai",
        org_id: str | None = None,
        mirror: LongTermMemoryPort | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("MEMORY_MODE=mem0_cloud requires a Mem0 API key (MEM0_API_KEY).")
        self._api_key = api_key.strip()
        self.base_url = base_url.rstrip("/") or "https://api.mem0.ai"
        self.org_id = org_id.strip() if org_id and org_id.strip() else None
        self._mirror: LongTermMemoryPort = mirror or InMemoryLongTermAdapter()
        self._client = httpx.Client(
            base_url=self.base_url, transport=transport, timeout=timeout_seconds
        )

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Token {self._api_key}"}

    def close(self) -> None:
        self._client.close()

    def put_raw(self, item: MemoryItem) -> None:
        if item.superseded_by is None:
            body: dict[str, Any] = {
                "messages": [{"role": "user", "content": item.content}],
                "user_id": f"{item.tenant_id}:{item.user_id}",
                "metadata": _provider_metadata(item),
            }
            if self.org_id:
                body["org_id"] = self.org_id
            response = self._client.post("/v1/memories/", json=body, headers=self._headers)
            response.raise_for_status()
            try:
                payload: Any = response.json()
            except ValueError:
                payload = None
            item = replace(
                item,
                provider="mem0_cloud",
                provider_memory_id=_extract_provider_id(payload) or item.provider_memory_id,
            )
        self._mirror.put_raw(item)

    def list_raw(self, *, tenant_id: str) -> list[MemoryItem]:
        return self._mirror.list_raw(tenant_id=tenant_id)

    def delete_raw(self, *, tenant_id: str, memory_id: str) -> bool:
        existing = _mirror_lookup(self._mirror, tenant_id=tenant_id, memory_id=memory_id)
        provider_id = (existing.provider_memory_id if existing else None) or memory_id
        response = self._client.delete(f"/v1/memories/{provider_id}/", headers=self._headers)
        response.raise_for_status()
        return self._mirror.delete_raw(tenant_id=tenant_id, memory_id=memory_id)


class LangMemAdapter(LongTermMemoryPort):
    """Optional `langmem` / LangGraph `BaseStore` adapter behind the same `LongTermMemoryPort`."""

    def __init__(self) -> None:
        self._mirror = InMemoryLongTermAdapter()

    def put_raw(self, item: MemoryItem) -> None:
        self._mirror.put_raw(item)

    def list_raw(self, *, tenant_id: str) -> list[MemoryItem]:
        return self._mirror.list_raw(tenant_id=tenant_id)

    def delete_raw(self, *, tenant_id: str, memory_id: str) -> bool:
        return self._mirror.delete_raw(tenant_id=tenant_id, memory_id=memory_id)


class MemoryService:
    """Policy layer enforcing write authorization, PII scrubbing, tenant/user isolation, TTL, and conflict resolution."""

    def __init__(
        self,
        adapter: LongTermMemoryPort,
        *,
        clock: Callable[[], float] = time.time,
        redactor: PIIRedactor | None = None,
        default_ttl_seconds: int = 7776000,
    ) -> None:
        self.adapter = adapter
        self.clock = clock
        self.redactor = redactor or PIIRedactor()
        self.default_ttl_seconds = default_ttl_seconds

    def propose_memory(
        self,
        *,
        tenant_id: str,
        user_id: str,
        memory_type: MemoryTypeLiteral,
        topic_key: str,
        content: str,
        lang: str = "ja",
        team_id: str | None = None,
        approval_id: str | None = None,
        user_confirmed: bool = False,
        ttl_seconds: int | None = None,
        metadata: dict[str, Any] | None = None,
        source_decision_id: str | None = None,
        source_outcome_id: str | None = None,
    ) -> MemoryItem:
        """Validate write policy, scrub PII/secrets, resolve conflicts, and store memory."""
        if memory_type not in MEMORY_TYPES:
            raise ValueError(f"Unknown memory_type: {memory_type!r}")
        t_id, u_id, t_key = tenant_id.strip(), user_id.strip(), topic_key.strip()
        if not t_id or not u_id or not t_key:
            raise ValueError("tenant_id, user_id, and topic_key are required.")
        if not (approval_id and approval_id.strip()) and not user_confirmed:
            raise PermissionError(
                "Long-term memory writes require human approval (approval_id) or explicit user confirmation (user_confirmed=True)."
            )
        leaked = scan_for_secrets(content)
        if leaked:
            raise ValueError(f"Refusing to store memory containing secret pattern(s): {leaked}")

        scrubbed = self.redactor.redact(content).redacted_text
        now = self.clock()
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds

        # Prior *active* facts on the same tenant/user/type/topic are superseded
        # (marked, never deleted) once the replacement is stored.
        prior_active = [
            existing
            for existing in self.adapter.list_raw(tenant_id=t_id)
            if existing.tenant_id == t_id
            and existing.user_id == u_id
            and existing.memory_type == memory_type
            and existing.topic_key == t_key
            and existing.superseded_by is None
            and existing.expires_at_epoch > now
        ]

        item = MemoryItem(
            memory_id=f"mem_{uuid.uuid4().hex[:12]}",
            tenant_id=t_id,
            user_id=u_id,
            team_id=team_id,
            memory_type=memory_type,
            topic_key=t_key,
            content=scrubbed,
            lang=lang,
            created_at_epoch=now,
            expires_at_epoch=now + ttl,
            approval_id=approval_id,
            user_confirmed=user_confirmed,
            source_decision_id=source_decision_id,
            source_outcome_id=source_outcome_id,
            metadata=dict(metadata or {}),
        )
        self.adapter.put_raw(item)
        for existing in prior_active:
            self.adapter.put_raw(replace(existing, superseded_by=item.memory_id))
        # Return the stored record so provider/provider_memory_id captured by
        # the adapter (Mem0 / local_db labelling) are visible to callers.
        stored = _mirror_lookup(self.adapter, tenant_id=t_id, memory_id=item.memory_id)
        return stored if stored is not None else item

    def _visible_active_items(
        self, *, tenant_id: str, user_id: str, team_id: str | None = None
    ) -> list[MemoryItem]:
        now = self.clock()
        t_id, u_id = tenant_id.strip(), user_id.strip()
        visible = [
            it
            for it in self.adapter.list_raw(tenant_id=t_id)
            if it.tenant_id == t_id
            and it.superseded_by is None
            and it.expires_at_epoch > now
            and (it.user_id == u_id or (team_id and it.team_id == team_id))
        ]
        visible.sort(key=lambda m: -m.created_at_epoch)
        return visible

    def list_my_memories(
        self, *, tenant_id: str, user_id: str, team_id: str | None = None
    ) -> list[MemoryItem]:
        return self._visible_active_items(tenant_id=tenant_id, user_id=user_id, team_id=team_id)

    def search_memories(
        self,
        *,
        tenant_id: str,
        user_id: str,
        query: str,
        team_id: str | None = None,
        top_k: int = 5,
    ) -> list[MemoryItem]:
        candidates = self._visible_active_items(
            tenant_id=tenant_id, user_id=user_id, team_id=team_id
        )
        scored: list[tuple[float, MemoryItem]] = []
        for item in candidates:
            tok_str = " ".join(tokenize_for_fts(f"{item.topic_key} {item.content}"))
            score = score_fts_match(query, tok_str)
            if (
                score > 0.0
                or query.lower() in item.content.lower()
                or query.lower() in item.topic_key.lower()
            ):
                scored.append((max(score, 0.1), item))
        scored.sort(key=lambda x: (-x[0], -x[1].created_at_epoch))
        return [m for _, m in scored[: max(1, top_k)]]

    def delete_memory(self, *, tenant_id: str, user_id: str, memory_id: str) -> bool:
        t_id, u_id = tenant_id.strip(), user_id.strip()
        for item in self.adapter.list_raw(tenant_id=t_id):
            if item.memory_id == memory_id:
                if item.tenant_id != t_id or item.user_id != u_id:
                    raise PermissionError(
                        "Cannot delete another tenant's or another user's memory."
                    )
                return self.adapter.delete_raw(tenant_id=t_id, memory_id=memory_id)
        return False
