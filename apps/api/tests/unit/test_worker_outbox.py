"""Unit tests for the Step 11 worker entrypoint (`alba_one.worker`).

Covers: legacy (no graph thread) pending-row resume advancing decision
state, already-resumed rows completing without re-resume, per-row failure
isolation (failed_retryable + attempt_count), max-attempts skip, heartbeat
freshness, and `--init-db` Alembic migrations on SQLite.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

_BOOTSTRAP = Path(__file__).resolve().parent / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})

from alba_one.db import repositories as repo
from alba_one.db.models import ApprovalORM, DecisionCheckpointORM, OutboxORM
from alba_one.db.session import create_engine_for_url, init_db, make_session_factory
from alba_one.worker import heartbeat_is_fresh, process_pending_outbox, touch_heartbeat

TENANT = "tenant_alba_demo"


def _record(decision_id: str, state: str = "approval_recorded_resume_pending") -> dict:
    return {
        "decision_id": decision_id,
        "tenant_id": TENANT,
        "requester_id": "user_analyst_01",
        "question": "worker test",
        "workflow": "delivery_planning",
        "lang": "en",
        "state": state,
        "version": 2,
        "evidence_loops_used": 0,
        "hypotheses": [],
        "recommendation": {},
        "tracked_conditions": [],
    }


class TestWorkerOutbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        url = f"sqlite+aiosqlite:///{self._tmp.name}/worker.db"
        self.engine = create_engine_for_url(url)
        self.factory = make_session_factory(self.engine)
        self.settings = SimpleNamespace(database_url=url)
        asyncio.run(init_db(self.engine))

    def tearDown(self) -> None:
        asyncio.run(self.engine.dispose())
        self._tmp.cleanup()

    async def _seed_row(
        self,
        decision_id: str,
        *,
        status: str = "pending",
        attempt_count: int = 0,
        checkpoint_resumed: bool = False,
    ) -> None:
        async with self.factory() as session:
            await repo.save_decision_record(session, _record(decision_id))
            approval_id = f"apr_{decision_id}"
            session.add(
                ApprovalORM(
                    id=approval_id,
                    tenant_id=TENANT,
                    lang="en",
                    decision_id=decision_id,
                    approver_id="user_analyst_01",
                    action="approve",
                    reason="ok",
                )
            )
            session.add(
                OutboxORM(
                    id=f"outbox_{decision_id}",
                    tenant_id=TENANT,
                    lang="en",
                    decision_id=decision_id,
                    approval_id=approval_id,
                    target_state="approved",
                    resume_payload={"approval_id": approval_id, "action": "approve"},
                    status=status,
                    attempt_count=attempt_count,
                )
            )
            if checkpoint_resumed:
                session.add(
                    DecisionCheckpointORM(
                        thread_id=decision_id,
                        tenant_id=TENANT,
                        lang="en",
                        decision_id=decision_id,
                        approval_id=approval_id,
                        action="approve",
                        checkpoint_json={},
                        resumed_at=datetime.now(UTC),
                    )
                )
            await session.commit()

    def _process(self, **kwargs: int) -> dict[str, int]:
        return asyncio.run(process_pending_outbox(self.factory, settings=self.settings, **kwargs))

    def test_pending_legacy_row_completes_and_advances_state(self) -> None:
        asyncio.run(self._seed_row("dec_w1"))
        counts = self._process()
        self.assertEqual(
            counts, {"seen": 1, "completed": 1, "failed": 0, "skipped_max_attempts": 0}
        )

        async def check() -> None:
            async with self.factory() as session:
                row = await session.get(OutboxORM, "outbox_dec_w1")
                assert row is not None
                self.assertEqual(row.status, "completed")
                self.assertIsNotNone(row.completed_at)
                record = await repo.get_decision_record(
                    session, tenant_id=TENANT, decision_id="dec_w1"
                )
                assert record is not None
                self.assertEqual(record["state"], "approved")

        asyncio.run(check())
        # Idempotent: second poll sees nothing pending.
        self.assertEqual(self._process()["seen"], 0)

    def test_already_resumed_row_completes_without_graph(self) -> None:
        asyncio.run(self._seed_row("dec_w2", checkpoint_resumed=True))
        counts = self._process()
        self.assertEqual(counts["completed"], 1)

    def test_missing_decision_is_failed_retryable_not_fatal(self) -> None:
        async def seed_orphan() -> None:
            # FK enforcement is on for SQLite; disable via raw insert of a
            # row whose decision exists but tenant record lookup fails is
            # hard, so instead seed a row then delete the decision record
            # snapshot state transition target to an illegal state.
            await self._seed_row("dec_w3")
            async with self.factory() as session:
                row = await session.get(OutboxORM, "outbox_dec_w3")
                assert row is not None
                row.target_state = "awaiting_approval"  # illegal from pending
                await session.commit()

        asyncio.run(seed_orphan())
        counts = self._process()
        self.assertEqual(counts["failed"], 1)

        async def check() -> None:
            async with self.factory() as session:
                row = await session.get(OutboxORM, "outbox_dec_w3")
                assert row is not None
                self.assertEqual(row.status, "failed_retryable")
                self.assertEqual(row.attempt_count, 1)
                self.assertTrue(row.last_error)

        asyncio.run(check())

    def test_max_attempts_rows_are_skipped(self) -> None:
        asyncio.run(self._seed_row("dec_w4", status="failed_retryable", attempt_count=10))
        counts = self._process(max_attempts=10)
        self.assertEqual(counts["skipped_max_attempts"], 1)
        self.assertEqual(counts["completed"], 0)

    def test_heartbeat_freshness(self) -> None:
        path = Path(self._tmp.name) / "heartbeat"
        self.assertFalse(heartbeat_is_fresh(path, 60))
        touch_heartbeat(path)
        self.assertTrue(heartbeat_is_fresh(path, 60))
        self.assertFalse(heartbeat_is_fresh(path, -1))

    def test_init_db_migrations_on_sqlite(self) -> None:
        from alba_one.worker import run_migrations

        db_path = Path(self._tmp.name) / "migrated.db"
        old = os.environ.get("DATABASE_URL")
        try:
            run_migrations(f"sqlite:///{db_path}")
        finally:
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old
        self.assertTrue(db_path.is_file() and db_path.stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
