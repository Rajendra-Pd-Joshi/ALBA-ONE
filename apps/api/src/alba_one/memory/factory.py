"""Memory service factory (`memory/factory.py`, Step 8).

Builds a policy-enforcing `MemoryService` for `settings.memory_mode`:

- ``local_db`` (default): `DbMemoryAdapter` over `memory_items`; requires a
  `session_factory` (a `sessionmaker`, or `domain_data.sync_session`).
- ``mem0_oss``: live self-hosted Mem0 (`Memory.from_config`, pgvector) with a
  DB mirror when a `session_factory` is supplied, in-memory mirror otherwise.
  LLM/embedder route through the gateway settings; pg params are parsed from
  `settings.database_url` when it is a Postgres URL.
- ``mem0_cloud``: Mem0 Cloud API adapter, same mirror rule.
- ``in_memory``: labelled in-process store (tests / local only).

Settings are read via `getattr` with defaults so tests can pass a
`SimpleNamespace`. No live calls happen at build time except Mem0 OSS
construction (`live=True`), which requires the `mem0ai` package.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from alba_one.memory.db_adapter import DbMemoryAdapter, SessionFactory
from alba_one.memory.long_term import (
    InMemoryLongTermAdapter,
    LongTermMemoryPort,
    Mem0CloudAdapter,
    Mem0OSSAdapter,
    MemoryService,
)

MEMORY_MODES: tuple[str, ...] = ("local_db", "mem0_oss", "mem0_cloud", "in_memory")

_DEFAULT_TTL_SECONDS = 7776000


def _pg_params(database_url: str) -> dict[str, Any]:
    """Parse pgvector connection params from a Postgres URL, else defaults."""
    params: dict[str, Any] = {
        "pg_host": "localhost",
        "pg_port": 5432,
        "pg_db": "alba_one",
        "pg_user": "alba",
        "pg_password": "alba_dev_password",
    }
    if not database_url or "postgres" not in database_url.split("://", 1)[0]:
        return params
    parsed = urlparse(database_url)
    if parsed.hostname:
        params["pg_host"] = parsed.hostname
    if parsed.port:
        params["pg_port"] = parsed.port
    if parsed.path and parsed.path.strip("/"):
        params["pg_db"] = unquote(parsed.path.strip("/"))
    if parsed.username:
        params["pg_user"] = unquote(parsed.username)
    if parsed.password:
        params["pg_password"] = unquote(parsed.password)
    return params


def build_memory_service(
    settings: Any,
    *,
    session_factory: SessionFactory | None = None,
    transport: httpx.BaseTransport | None = None,
    mem0_instance: Any | None = None,
) -> MemoryService:
    """Build the `MemoryService` selected by ``settings.memory_mode``."""
    mode = str(getattr(settings, "memory_mode", "local_db") or "local_db").strip().lower()
    if mode not in MEMORY_MODES:
        raise ValueError(
            f"Unknown MEMORY_MODE: {mode!r}. Expected one of {', '.join(MEMORY_MODES)}."
        )
    ttl = int(getattr(settings, "memory_default_ttl_seconds", _DEFAULT_TTL_SECONDS))

    def _mirror() -> LongTermMemoryPort:
        if session_factory is not None:
            return DbMemoryAdapter(session_factory)
        return InMemoryLongTermAdapter()

    adapter: LongTermMemoryPort
    if mode == "local_db":
        if session_factory is None:
            raise ValueError(
                "MEMORY_MODE=local_db requires a session_factory "
                "(e.g. domain_data.sync_session); none was supplied."
            )
        adapter = DbMemoryAdapter(session_factory)
    elif mode == "in_memory":
        adapter = InMemoryLongTermAdapter()
    elif mode == "mem0_cloud":
        adapter = Mem0CloudAdapter(
            api_key=str(getattr(settings, "mem0_api_key", "") or ""),
            base_url=str(getattr(settings, "mem0_base_url", "") or "https://api.mem0.ai"),
            org_id=getattr(settings, "mem0_org_id", None),
            mirror=_mirror(),
            transport=transport,
        )
    else:  # mem0_oss
        adapter = Mem0OSSAdapter(
            gateway_base_url=str(getattr(settings, "gateway_base_url", "") or ""),
            gateway_api_key=str(getattr(settings, "gateway_api_key", "") or ""),
            main_model=str(getattr(settings, "main_model", "") or ""),
            embedding_model=str(getattr(settings, "embedding_model", "") or ""),
            embedding_dims=int(
                getattr(
                    settings,
                    "embedding_dimensions",
                    getattr(settings, "embedding_dims", 1536),
                )
            ),
            mem0_instance=mem0_instance,
            live=True,
            mirror=_mirror(),
            **_pg_params(str(getattr(settings, "database_url", "") or "")),
        )
    return MemoryService(adapter=adapter, default_ttl_seconds=ttl)
