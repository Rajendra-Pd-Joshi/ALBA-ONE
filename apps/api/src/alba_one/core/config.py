"""Application settings powered by `pydantic-settings` (Principle 2 & Principle 6)."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from alba_one.core.env_validator import (
    MissingConfigurationError,
    check_eval_judge_distinct,
    parse_model_prices,
    require_valid_env_map,
)


class Settings(BaseSettings):
    """Centralized, strictly typed configuration for ALBA ONE."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 1. Runtime & App
    app_env: str = Field(default="development")
    default_language: str = Field(default="ja")
    log_level: str = Field(default="INFO")
    model_config_path: str = Field(default="config/models.yaml")
    startup_ping_enabled: bool = Field(default=False)
    openapi_docs_enabled: bool = Field(default=False)
    cors_allowed_origins: str = Field(default="http://localhost:3000")
    cors_allow_credentials: bool = Field(default=True)
    trace_capture_content: bool = Field(default=False)

    # 2. Models & Pricing (`RERANK_MODEL` is a free string, never validated against a fixed list)
    main_model: str = Field(..., min_length=1)
    judge_model: str = Field(..., min_length=1)
    eval_judge_model: str = Field(..., min_length=1)
    fallback_models: str = Field(default="")
    embedding_model: str = Field(..., min_length=1)
    embedding_dimensions: int = Field(..., ge=64, le=4096)
    rerank_provider: str = Field(default="cohere_direct", min_length=1)
    rerank_model: str = Field(default="rerank-v4.0-pro", min_length=1)
    rerank_fallback_model: str = Field(default="")
    rerank_top_k: int = Field(default=5, ge=1, le=50)
    model_prices_json: str = Field(default="{}")
    # Step 6 retrieval modes. fake/local = deterministic labelled offline
    # paths (hash embedder, in-memory/SQLite vector scan, FakeReranker);
    # live/pinecone/pgvector = real providers. Fake/local forbidden in
    # staging/production (startup checks), same pattern as LLM_MODE.
    embedding_mode: str = Field(default="fake")
    vector_store_mode: str = Field(default="local")
    rerank_mode: str = Field(default="fake")
    # Explicit rerank failure policy: fail_closed raises; fallback_unreranked
    # returns hybrid order labelled rerank_fallback=true in provenance.
    rerank_failure_policy: str = Field(default="fail_closed")
    retrieval_top_k: int = Field(default=8, ge=1, le=50)
    pinecone_api_version: str = Field(default="2025-10")

    # 3. Retrieval Pipeline Settings (Phase 3)
    default_chunking_strategy: str = Field(default="parent_child")
    query_rewrite_count: int = Field(default=4, ge=1, le=10)
    relevance_threshold: float = Field(default=0.35, ge=0.0, le=1.0)
    allow_external_fallback: bool = Field(default=True)
    enable_multimodal_rag: bool = Field(default=False)

    # 4. LLM Gateway
    # Step 5: fake = deterministic local/test provider, clearly labelled in
    # every decision record; live = real gateway calls (keys + spend cap are
    # a user gate). Fake is forbidden in staging/production (startup checks).
    llm_mode: str = Field(default="fake")
    gateway_provider: str = Field(default="portkey")
    gateway_base_url: str = Field(..., min_length=1)
    gateway_api_key: str = Field(..., min_length=1)
    gateway_extra_headers_json: str = Field(default="{}")
    llm_timeout_seconds: float = Field(default=30.0, gt=0.0)
    llm_max_retries: int = Field(default=2, ge=0, le=10)

    # 5. Upstream Model & Vector Providers
    openai_api_key: str = Field(..., min_length=1)
    pinecone_api_key: str = Field(..., min_length=1)
    pinecone_index_name: str = Field(..., min_length=1)
    pinecone_host: str = Field(default="")
    cohere_api_key: str = Field(..., min_length=1)

    # 6. Stores, Cache & Rate Limiting
    database_url: str = Field(..., min_length=1)
    # None = auto-create schema only for SQLite local/test; Postgres uses Alembic.
    database_auto_create: bool | None = Field(default=None)
    seed_demo_data_on_startup: bool = Field(default=False)
    redis_url: str = Field(..., min_length=1)
    # Redis rate limiting; when Redis is unreachable (or URL is memory://),
    # an in-process token bucket is used and labelled as such (Step 3).
    rate_limit_enabled: bool = Field(default=True)
    llm_cache_ttl_seconds: int = Field(default=86400, ge=1)
    rate_limit_tenant_rpm: int = Field(default=300, ge=1)
    rate_limit_tenant_burst: int = Field(default=60, ge=1)
    rate_limit_user_rpm: int = Field(default=60, ge=1)
    rate_limit_user_burst: int = Field(default=15, ge=1)
    rate_limit_tool_rpm: int = Field(default=120, ge=1)
    rate_limit_tool_burst: int = Field(default=30, ge=1)

    # 7. Guardrails, Memory & Operational Controls (Phase 4)
    aws_region: str = Field(..., min_length=1)
    bedrock_guardrail_id: str = Field(..., min_length=1)
    bedrock_guardrail_version: str = Field(..., min_length=1)
    bedrock_guardrail_tier: str = Field(default="STANDARD")
    bedrock_guardrail_cross_region_profile: str = Field(default="apac.guardrail.v1:0")
    # Step 5: fake = FakeBedrockClient (local/test, labelled in events);
    # live = boto3 bedrock-runtime ApplyGuardrail. Fake forbidden in prod.
    bedrock_mode: str = Field(default="fake")
    guardrail_mode: str = Field(default="enforce")
    allow_guardrail_monitor_in_prod: bool = Field(default=False)
    fetch_domain_policy: str = Field(default="denylist")
    outbound_query_policy: str = Field(default="block")

    memory_provider: str = Field(default="mem0")
    mem0_api_key: str = Field(..., min_length=1)
    mem0_org_id: str = Field(default="alba-connect")
    mem0_base_url: str = Field(default="https://api.mem0.ai")
    # Step 8: local_db = DB memory_items (labelled local); mem0_oss =
    # self-hosted Mem0 + pgvector; mem0_cloud = Mem0 cloud API;
    # in_memory = test double, forbidden in staging/production.
    memory_mode: str = Field(default="local_db")
    memory_default_ttl_seconds: int = Field(default=7776000, ge=1)

    ops_max_tokens_per_request: int = Field(default=32000, ge=100)
    ops_max_cost_usd_per_request: float = Field(default=1.50, gt=0.0)
    ops_max_cost_usd_per_tenant_daily: float = Field(default=250.0, gt=0.0)
    ops_max_graph_steps: int = Field(default=50, ge=1)
    ops_max_tool_calls_per_run: int = Field(
        default=14, ge=1
    )  # per-option calculators (see planner budgets)
    ops_kill_switch: bool = Field(default=False)

    # 8. Hypothesis Generator & Tool-Gathering Budgets (Phase 6 — TODO(owner): tune from measured ops evals)
    max_options: int = Field(default=4, ge=2, le=8)
    max_tool_calls_per_run: int = Field(default=14, ge=1, le=50)
    round1_max_calls: int = Field(default=10, ge=1, le=30)
    round2_max_calls: int = Field(default=4, ge=1, le=20)
    tool_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    max_run_cost: float = Field(default=0.50, gt=0.0)

    langsmith_tracing: bool = Field(default=True)
    langsmith_api_key: str = Field(..., min_length=1)
    langsmith_project: str = Field(default="alba-one-dev")
    langsmith_endpoint: str = Field(default="https://api.smith.langchain.com")
    # Step 8 observability export (empty endpoint = exporter disabled).
    otel_exporter_otlp_endpoint: str = Field(default="")
    otel_service_name: str = Field(default="alba-one")
    trace_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)

    # 9. OIDC / JWKS Authentication & S2S Dual-Secret Rotation (Phase 10)
    auth_stub_enabled: bool = Field(default=False)
    default_tenant_id: str = Field(default="tenant_alba_demo")
    default_user_id: str = Field(default="user_analyst_01")
    default_user_role: str = Field(default="analyst")
    oidc_issuer: str = Field(default="")
    oidc_audience: str = Field(default="")
    oidc_jwks_url: str = Field(default="")
    oidc_allowed_algorithms: str = Field(default="RS256,ES256")
    oidc_leeway_seconds: int = Field(default=30, ge=0, le=300)
    oidc_max_token_age_seconds: int = Field(default=3600, ge=60, le=86400)
    oidc_claim_tenant: str = Field(default="tenant_id")
    oidc_claim_roles: str = Field(default="roles")
    oidc_claim_lang: str = Field(default="lang")
    oidc_step_up_claim: str = Field(default="amr")
    oidc_step_up_values: str = Field(default="mfa,hwk,otp,webauthn")
    oidc_require_step_up_for_approvals: bool = Field(default=False)
    jwks_ttl_seconds: int = Field(default=300, ge=30)
    jwks_max_stale_seconds: int = Field(default=3600, ge=60)
    jwks_min_refresh_interval_seconds: int = Field(default=30, ge=5)
    internal_s2s_current_secret: str = Field(default="")
    internal_s2s_previous_secret: str = Field(default="")
    internal_s2s_previous_secret_expires_at: float = Field(default=0.0)

    # 10. MCP transport & external providers (Step 7)
    # stdio = local subprocess servers; streamable_http/sse = deployed
    # servers on registry ports 8101-8122; in_process_test = labelled
    # test double only, forbidden in staging/production.
    mcp_transport_mode: str = Field(default="stdio")
    mcp_bearer_token: str = Field(default="dev-mcp-token")
    mcp_host: str = Field(default="127.0.0.1")
    mcp_timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    mcp_external_mode: str = Field(default="fake")
    web_search_provider: str = Field(default="fake")
    deployment_status_mode: str = Field(default="fake")
    mlflow_tracking_uri: str = Field(default="")
    document_extraction_root: str = Field(default="")

    @field_validator("default_language")
    @classmethod
    def validate_language(cls, v: str) -> str:
        if v not in ("ja", "en"):
            raise ValueError("DEFAULT_LANGUAGE must be 'ja' or 'en'.")
        return v

    @field_validator("rerank_provider")
    @classmethod
    def validate_rerank_provider(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("cohere_direct", "gateway"):
            raise ValueError("RERANK_PROVIDER must be 'cohere_direct' or 'gateway'.")
        return cleaned

    @field_validator("llm_mode", "bedrock_mode", "embedding_mode", "rerank_mode")
    @classmethod
    def validate_fake_live_mode(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("fake", "live"):
            raise ValueError(
                "LLM_MODE / BEDROCK_MODE / EMBEDDING_MODE / RERANK_MODE must be 'fake' or 'live'."
            )
        return cleaned

    @field_validator("vector_store_mode")
    @classmethod
    def validate_vector_store_mode(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("local", "pinecone", "pgvector"):
            raise ValueError("VECTOR_STORE_MODE must be 'local', 'pinecone' or 'pgvector'.")
        return cleaned

    @field_validator("rerank_failure_policy")
    @classmethod
    def validate_rerank_failure_policy(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("fail_closed", "fallback_unreranked"):
            raise ValueError(
                "RERANK_FAILURE_POLICY must be 'fail_closed' or 'fallback_unreranked'."
            )
        return cleaned

    @field_validator("mcp_transport_mode")
    @classmethod
    def validate_mcp_transport_mode(cls, v: str) -> str:
        cleaned = v.strip().lower().replace("-", "_")
        if cleaned not in ("stdio", "streamable_http", "sse", "in_process_test"):
            raise ValueError(
                "MCP_TRANSPORT_MODE must be stdio, streamable_http, sse or in_process_test."
            )
        return cleaned

    @field_validator("mcp_external_mode", "deployment_status_mode")
    @classmethod
    def validate_mcp_fake_live(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("fake", "live"):
            raise ValueError("MCP_EXTERNAL_MODE / DEPLOYMENT_STATUS_MODE must be fake or live.")
        return cleaned

    @field_validator("guardrail_mode")
    @classmethod
    def validate_guardrail_mode(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("enforce", "monitor"):
            raise ValueError("GUARDRAIL_MODE must be 'enforce' or 'monitor'.")
        return cleaned

    @field_validator("memory_provider")
    @classmethod
    def validate_memory_provider(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("mem0", "langmem", "in_memory"):
            raise ValueError("MEMORY_PROVIDER must be 'mem0', 'langmem', or 'in_memory'.")
        return cleaned

    @field_validator("memory_mode")
    @classmethod
    def validate_memory_mode(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if cleaned not in ("local_db", "mem0_oss", "mem0_cloud", "in_memory"):
            raise ValueError(
                "MEMORY_MODE must be 'local_db', 'mem0_oss', 'mem0_cloud' or 'in_memory'."
            )
        return cleaned

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def fallback_model_list(self) -> list[str]:
        return [m.strip() for m in self.fallback_models.split(",") if m.strip()]

    @property
    def gateway_extra_headers(self) -> dict[str, str]:
        raw = json.loads(self.gateway_extra_headers_json or "{}")
        return {str(k): str(v) for k, v in raw.items()}

    def get_model_prices(
        self, catalog: dict[str, Any] | None = None
    ) -> dict[str, dict[str, float]]:
        return parse_model_prices(self.model_prices_json, catalog=catalog)

    def eval_judge_warning(self) -> str | None:
        return check_eval_judge_distinct(self.main_model, self.eval_judge_model)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load settings from environment/.env, raising a clear error naming any missing variable."""
    try:
        return Settings()
    except ValidationError as exc:
        missing_fields = [str(err["loc"][0]).upper() for err in exc.errors() if err.get("loc")]
        if missing_fields:
            raise MissingConfigurationError(missing_fields) from exc
        require_valid_env_map(dict(os.environ))
        raise
