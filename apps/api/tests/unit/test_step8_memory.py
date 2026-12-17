"""Step 8 memory: provenance, supersede, Db/Mem0 adapters, factory, MCP handlers.

No live provider calls: Mem0 OSS uses an injected mock instance and Mem0
Cloud uses ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from collections.abc import Iterator
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

_BOOTSTRAP = Path(__file__).resolve().parent / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})

from alba_one.db.base import Base
from alba_one.db.models import MemoryItemORM
from alba_one.memory.db_adapter import DbMemoryAdapter
from alba_one.memory.factory import build_memory_service
from alba_one.memory.long_term import (
    InMemoryLongTermAdapter,
    Mem0CloudAdapter,
    Mem0OSSAdapter,
    MemoryItem,
    MemoryService,
)

PII_CONTENT = "渡辺 剛（090-1234-5678）ではなく残業時間の少ない要員を配置する。"


def _service(adapter: Any = None, clock: Any = lambda: 1000.0) -> MemoryService:
    return MemoryService(
        adapter=adapter or InMemoryLongTermAdapter(), clock=clock, default_ttl_seconds=600
    )


def _propose(svc: MemoryService, **overrides: Any) -> MemoryItem:
    kwargs: dict[str, Any] = {
        "tenant_id": "tenant_a",
        "user_id": "user_1",
        "memory_type": "approved_decision_fact",
        "topic_key": "berth_priority",
        "content": "B3 berth prioritises pharma reefer containers.",
        "approval_id": "app_1",
    }
    kwargs.update(overrides)
    return svc.propose_memory(**kwargs)


def _tmp_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{tmp_path / 'memory.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# Policy gate / scrubbing / TTL / supersede / delete
# ---------------------------------------------------------------------------


def test_write_gate_denied_without_approval_or_confirmation() -> None:
    svc = _service()
    with pytest.raises(PermissionError):
        _propose(svc, approval_id=None, user_confirmed=False)
    assert svc.list_my_memories(tenant_id="tenant_a", user_id="user_1") == []


def test_secret_blocked_before_adapter() -> None:
    adapter = InMemoryLongTermAdapter()
    svc = _service(adapter)
    with pytest.raises(ValueError, match="secret"):
        _propose(svc, content="token sk-abcdefghijklmnopqrstuvwx1234 must not be stored")
    assert adapter.list_raw(tenant_id="tenant_a") == []


def test_pii_scrubbed_before_adapter() -> None:
    seen: list[str] = []

    class RecordingAdapter(InMemoryLongTermAdapter):
        def put_raw(self, item: MemoryItem) -> None:
            seen.append(item.content)
            super().put_raw(item)

    svc = _service(RecordingAdapter())
    stored = _propose(svc, content=PII_CONTENT)
    assert "渡辺 剛" not in stored.content
    assert "090-1234-5678" not in stored.content
    assert seen and all("090-1234-5678" not in text for text in seen)


def test_ttl_expiry_invisible_in_list_and_search() -> None:
    now = [1000.0]
    svc = _service(clock=lambda: now[0])
    _propose(svc, ttl_seconds=60)
    assert len(svc.list_my_memories(tenant_id="tenant_a", user_id="user_1")) == 1
    now[0] += 61.0
    assert svc.list_my_memories(tenant_id="tenant_a", user_id="user_1") == []
    assert svc.search_memories(tenant_id="tenant_a", user_id="user_1", query="berth") == []


def test_supersede_marks_old_and_only_new_visible() -> None:
    adapter = InMemoryLongTermAdapter()
    svc = _service(adapter)
    old = _propose(svc, content="Old rule: halt crane at 18.0 m/s.")
    new = _propose(
        svc,
        content="Updated rule: halt crane at 15.0 m/s.",
        approval_id="app_2",
        source_decision_id="dec_1",
        source_outcome_id="out_1",
        team_id="tenant_shared",
    )
    raw = {item.memory_id: item for item in adapter.list_raw(tenant_id="tenant_a")}
    assert set(raw) == {old.memory_id, new.memory_id}  # superseded, not deleted
    assert raw[old.memory_id].superseded_by == new.memory_id
    assert raw[new.memory_id].source_decision_id == "dec_1"
    assert raw[new.memory_id].source_outcome_id == "out_1"
    assert raw[new.memory_id].team_id == "tenant_shared"

    visible = svc.list_my_memories(tenant_id="tenant_a", user_id="user_1")
    assert [item.memory_id for item in visible] == [new.memory_id]
    found = svc.search_memories(tenant_id="tenant_a", user_id="user_1", query="crane")
    assert [item.memory_id for item in found] == [new.memory_id]
    # Team-shared visibility for another user who passes the team id.
    shared = svc.list_my_memories(tenant_id="tenant_a", user_id="user_2", team_id="tenant_shared")
    assert [item.memory_id for item in shared] == [new.memory_id]


def test_delete_and_cross_tenant_user_delete_denied() -> None:
    svc = _service()
    item = _propose(svc)
    with pytest.raises(PermissionError):
        svc.delete_memory(tenant_id="tenant_a", user_id="user_2", memory_id=item.memory_id)
    assert (
        svc.delete_memory(tenant_id="tenant_b", user_id="user_1", memory_id=item.memory_id) is False
    )
    assert len(svc.list_my_memories(tenant_id="tenant_a", user_id="user_1")) == 1
    assert (
        svc.delete_memory(tenant_id="tenant_a", user_id="user_1", memory_id=item.memory_id) is True
    )
    assert svc.list_my_memories(tenant_id="tenant_a", user_id="user_1") == []


# ---------------------------------------------------------------------------
# DbMemoryAdapter
# ---------------------------------------------------------------------------


def test_db_adapter_roundtrip_and_provenance_columns(tmp_path: Path) -> None:
    factory = _tmp_session_factory(tmp_path)
    adapter = DbMemoryAdapter(factory)
    svc = _service(adapter)
    item = _propose(svc, source_decision_id="dec_9", source_outcome_id="out_9")
    assert item.provider == "local_db"

    # Fresh adapter over the same DB sees the canonical record.
    reread = DbMemoryAdapter(factory).list_raw(tenant_id="tenant_a")
    assert len(reread) == 1
    assert reread[0].memory_id == item.memory_id
    assert reread[0].source_decision_id == "dec_9"
    assert reread[0].provider == "local_db"
    assert DbMemoryAdapter(factory).list_raw(tenant_id="tenant_b") == []

    with factory() as session:
        row = session.get(MemoryItemORM, item.memory_id)
        assert row is not None
        assert row.record_json["memory_id"] == item.memory_id
        if hasattr(MemoryItemORM, "source_decision_id"):
            assert row.source_decision_id == "dec_9"
            assert row.source_outcome_id == "out_9"
            assert row.provider == "local_db"
            assert row.created_at_epoch == item.created_at_epoch

    # Supersede persists as a mark, delete is tenant-checked.
    newer = _propose(svc, content="Newer berth rule.", approval_id="app_2")
    raw = {i.memory_id: i for i in adapter.list_raw(tenant_id="tenant_a")}
    assert raw[item.memory_id].superseded_by == newer.memory_id
    assert adapter.delete_raw(tenant_id="tenant_b", memory_id=newer.memory_id) is False
    assert adapter.delete_raw(tenant_id="tenant_a", memory_id=newer.memory_id) is True


def test_db_adapter_accepts_contextmanager_session_factory(tmp_path: Path) -> None:
    factory = _tmp_session_factory(tmp_path)

    @contextmanager
    def sync_session_like() -> Iterator[Session]:
        with factory() as session:
            yield session

    svc = _service(DbMemoryAdapter(sync_session_like))
    item = _propose(svc)
    assert svc.list_my_memories(tenant_id="tenant_a", user_id="user_1")[0].memory_id == (
        item.memory_id
    )


def test_db_adapter_column_fallback_without_record_json(tmp_path: Path) -> None:
    factory = _tmp_session_factory(tmp_path)
    with factory() as session:
        session.add(
            MemoryItemORM(
                id="mem_legacy",
                tenant_id="tenant_a",
                user_id="user_1",
                team_id=None,
                memory_type="user_preference",
                topic_key="detail_level",
                content="Show confidence table.",
                approval_id="app_legacy",
                user_confirmed=True,
                superseded_by=None,
                expires_at_epoch=9999999999.0,
                lang="en",
                record_json={},
            )
        )
        session.commit()
    items = DbMemoryAdapter(factory).list_raw(tenant_id="tenant_a")
    assert len(items) == 1
    assert items[0].content == "Show confidence table."
    assert items[0].provider == "local_db"


# ---------------------------------------------------------------------------
# Mem0 OSS (mock instance) / Mem0 Cloud (MockTransport)
# ---------------------------------------------------------------------------


def test_mem0_oss_mock_add_delete_and_provider_id_captured() -> None:
    mock = MagicMock()
    mock.add.side_effect = [
        {"results": [{"id": "oss_1"}]},
        {"id": "oss_2"},
    ]
    adapter = Mem0OSSAdapter(
        gateway_base_url="https://gateway.example/v1",
        gateway_api_key="test-key",
        main_model="main-model",
        embedding_model="embed-model",
        mem0_instance=mock,
    )
    svc = _service(adapter)
    first = _propose(svc, source_decision_id="dec_1", source_outcome_id="out_1")
    assert first.provider == "mem0_oss"
    assert first.provider_memory_id == "oss_1"
    add_kwargs = mock.add.call_args.kwargs
    assert add_kwargs["user_id"] == "tenant_a:user_1"
    assert add_kwargs["metadata"]["source_decision_id"] == "dec_1"
    assert add_kwargs["metadata"]["topic_key"] == "berth_priority"
    assert add_kwargs["metadata"]["memory_type"] == "approved_decision_fact"
    assert "expires_at_epoch" in add_kwargs["metadata"]

    # Superseding adds only the new fact provider-side (no resurrection).
    second = _propose(svc, content="Updated berth rule.", approval_id="app_2")
    assert second.provider_memory_id == "oss_2"
    assert mock.add.call_count == 2

    assert (
        svc.delete_memory(tenant_id="tenant_a", user_id="user_1", memory_id=second.memory_id)
        is True
    )
    mock.delete.assert_called_once_with(memory_id="oss_2")


def test_mem0_oss_live_without_package_raises_clear_error() -> None:
    try:
        import mem0  # noqa: F401
    except ImportError:
        with pytest.raises(RuntimeError, match="mem0ai"):
            Mem0OSSAdapter(
                gateway_base_url="https://gateway.example/v1",
                gateway_api_key="test-key",
                main_model="main-model",
                embedding_model="embed-model",
                live=True,
            )
    else:  # pragma: no cover - package installed; live construction is a user gate
        pytest.skip("mem0ai installed; live construction not exercised in unit tests")


def test_mem0_cloud_mock_transport_add_delete_auth_and_no_pii() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json=[{"id": "cloud_1"}])
        return httpx.Response(200, json={"message": "deleted"})

    adapter = Mem0CloudAdapter(
        api_key="cloud-test-key",
        org_id="org_1",
        transport=httpx.MockTransport(handler),
    )
    svc = _service(adapter)
    item = _propose(svc, content=PII_CONTENT, source_decision_id="dec_7")
    assert item.provider == "mem0_cloud"
    assert item.provider_memory_id == "cloud_1"

    post = requests[0]
    assert post.method == "POST"
    assert post.url.path == "/v1/memories/"
    assert post.headers["Authorization"] == "Token cloud-test-key"
    body = json.loads(post.content)
    assert body["user_id"] == "tenant_a:user_1"
    assert body["org_id"] == "org_1"
    assert body["metadata"]["source_decision_id"] == "dec_7"
    # PII was scrubbed by MemoryService before reaching the provider.
    assert "渡辺 剛" not in post.content.decode()
    assert "090-1234-5678" not in post.content.decode()

    assert (
        svc.delete_memory(tenant_id="tenant_a", user_id="user_1", memory_id=item.memory_id) is True
    )
    delete = requests[1]
    assert delete.method == "DELETE"
    assert delete.url.path == "/v1/memories/cloud_1/"
    assert delete.headers["Authorization"] == "Token cloud-test-key"
    adapter.close()


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def test_factory_modes(tmp_path: Path) -> None:
    factory = _tmp_session_factory(tmp_path)

    with pytest.raises(ValueError, match="session_factory"):
        build_memory_service(SimpleNamespace(memory_mode="local_db"))

    local = build_memory_service(
        SimpleNamespace(memory_mode="local_db", memory_default_ttl_seconds=123),
        session_factory=factory,
    )
    assert isinstance(local.adapter, DbMemoryAdapter)
    assert local.default_ttl_seconds == 123
    assert _propose(local).provider == "local_db"

    in_memory = build_memory_service(SimpleNamespace(memory_mode="in_memory"))
    assert isinstance(in_memory.adapter, InMemoryLongTermAdapter)
    assert _propose(in_memory).provider == "in_memory"

    cloud = build_memory_service(
        SimpleNamespace(
            memory_mode="mem0_cloud",
            mem0_api_key="cloud-test-key",
            mem0_org_id="org_1",
            mem0_base_url="https://api.mem0.ai",
        ),
        session_factory=factory,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"id": "cloud_9"})),
    )
    assert isinstance(cloud.adapter, Mem0CloudAdapter)
    assert _propose(cloud, topic_key="cloud_topic").provider_memory_id == "cloud_9"

    with pytest.raises(ValueError, match="MEMORY_MODE"):
        build_memory_service(SimpleNamespace(memory_mode="bogus"))


def test_factory_mem0_oss_parses_postgres_url_and_mirrors_to_db(tmp_path: Path) -> None:
    factory = _tmp_session_factory(tmp_path)
    mock = MagicMock()
    mock.add.return_value = {"id": "oss_9"}
    svc = build_memory_service(
        SimpleNamespace(
            memory_mode="mem0_oss",
            gateway_base_url="https://gateway.example/v1",
            gateway_api_key="test-key",
            main_model="main-model",
            embedding_model="embed-model",
            embedding_dimensions=1024,
            database_url="postgresql+psycopg://alba_user:db-pass@db.internal:6543/alba_prod",
        ),
        session_factory=factory,
        mem0_instance=mock,
    )
    assert isinstance(svc.adapter, Mem0OSSAdapter)
    cfg = svc.adapter.config_dict["vector_store"]["config"]
    assert cfg["host"] == "db.internal"
    assert cfg["port"] == 6543
    assert cfg["dbname"] == "alba_prod"
    assert cfg["user"] == "alba_user"
    assert cfg["embedding_model_dims"] == 1024
    item = _propose(svc, source_outcome_id="out_9")
    assert item.provider == "mem0_oss"
    # Mirror row in DB carries the provider provenance.
    rows = DbMemoryAdapter(factory).list_raw(tenant_id="tenant_a")
    assert rows[0].provider == "mem0_oss"
    assert rows[0].provider_memory_id == "oss_9"
    assert rows[0].source_outcome_id == "out_9"


# ---------------------------------------------------------------------------
# MCP domain handlers + outcome write-back provenance
# ---------------------------------------------------------------------------


def test_mcp_memory_handlers_propose_search_list_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alba_one.mcp_servers import domain_handlers

    factory = _tmp_session_factory(tmp_path)
    monkeypatch.setattr(domain_handlers, "sync_session", factory)
    monkeypatch.setattr(
        domain_handlers,
        "_memory_service",
        lambda: build_memory_service(
            SimpleNamespace(memory_mode="local_db"),
            session_factory=domain_handlers.sync_session,
        ),
    )

    proposed = domain_handlers.handle_memory_propose(
        {
            "tenant_id": "tenant_a",
            "user_id": "user_1",
            "memory_type": "approved_decision_fact",
            "topic_key": "berth_priority",
            "content": PII_CONTENT,
            "approval_id": "app_1",
            "source_decision_id": "dec_3",
            "source_outcome_id": "out_3",
        }
    )
    assert "090-1234-5678" not in proposed["content"]  # scrubbed, not bypassed
    assert proposed["source_decision_id"] == "dec_3"
    assert proposed["source_outcome_id"] == "out_3"
    assert proposed["provider"] == "local_db"
    assert proposed["topic_key"] == "berth_priority"
    assert proposed["expires_at_epoch"] > proposed["created_at_epoch"]
    assert proposed["approval_id"] == "app_1"

    with pytest.raises(PermissionError):
        domain_handlers.handle_memory_propose(
            {
                "tenant_id": "tenant_a",
                "user_id": "user_1",
                "topic_key": "unapproved",
                "content": "must not store",
            }
        )

    found = domain_handlers.handle_memory_search(
        {"tenant_id": "tenant_a", "user_id": "user_1", "query": "配置"}
    )
    assert [i["memory_id"] for i in found["items"]] == [proposed["memory_id"]]
    listed = domain_handlers.handle_memory_list({"tenant_id": "tenant_a", "user_id": "user_1"})
    assert [i["memory_id"] for i in listed["items"]] == [proposed["memory_id"]]

    cross = domain_handlers.handle_memory_delete(
        {
            "tenant_id": "tenant_a",
            "user_id": "user_2",
            "memory_id": proposed["memory_id"],
        }
    )
    assert cross == {"deleted": False, "memory_id": proposed["memory_id"]}
    assert domain_handlers.handle_memory_list({"tenant_id": "tenant_a", "user_id": "user_1"})[
        "items"
    ]

    deleted = domain_handlers.handle_memory_delete(
        {
            "tenant_id": "tenant_a",
            "user_id": "user_1",
            "memory_id": proposed["memory_id"],
        }
    )
    assert deleted == {"deleted": True, "memory_id": proposed["memory_id"]}


def test_outcome_writeback_memory_provenance() -> None:
    from alba_one.agents.outcomes.service import OutcomeAndWriteBackService

    svc = OutcomeAndWriteBackService()
    decision = {
        "decision_id": "dec_step8",
        "tenant_id": "tenant_a",
        "workflow": "delivery_planning",
        "state": "approved_with_conditions",
        "source_acl_lists": [["role:analyst", "role:approver"]],
        "stored_calculators": {},
    }
    outcome = svc.submit_outcome_review(
        decision_record=decision,
        reviewer_id="usr_rev",
        payload={
            "topic_key": "cold_chain_lesson",
            "actual_kpis": {},
            "hypothesis_outcomes": {"H1": {"label": "confirmed", "rationale": "ok"}},
            "variance_reason": "on target",
        },
    )
    result = svc.approve_lesson_writeback(
        outcome_id=outcome["outcome_id"],
        tenant_id="tenant_a",
        steward_user_id="usr_steward",
        steward_role="knowledge_steward",
        edited_statement_ja="定温便はB3着岸でSLAを遵守した。",
        edited_statement_en="Cold-chain met SLA via B3.",
    )
    memories = svc.memory_service.list_my_memories(
        tenant_id="tenant_a", user_id="usr_anyone", team_id="tenant_shared"
    )
    assert len(memories) == 1
    memory = memories[0]
    assert memory.memory_id == result["memory_id"]
    assert memory.user_id == "usr_steward"
    assert memory.team_id == "tenant_shared"
    assert memory.source_decision_id == "dec_step8"
    assert memory.source_outcome_id == outcome["outcome_id"]
    assert memory.approval_id == f"wb_{result['lesson']['lesson_id']}"
    assert memory.metadata["lesson_id"] == result["lesson"]["lesson_id"]
    assert memory.metadata["lesson_type"] == result["lesson"]["lesson_type"]
    assert memory.metadata["evidence_grade"] == result["lesson"]["evidence_grade"]
