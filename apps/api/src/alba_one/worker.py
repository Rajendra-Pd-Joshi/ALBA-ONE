"""ALBA ONE background worker + one-shot DB init entrypoint (`alba_one.worker`).

Step 11 (deployment packaging): replaces the broken worker image entrypoint
``python -m alba_one.agents.hitl.outbox`` (that module has no ``__main__`` and
exited immediately).

Modes:
- default: poll the transactional outbox (``decision_outbox``) for
  ``pending`` / ``failed_retryable`` rows and resume each one idempotently:
  - already resumed by the API (``decision_checkpoints`` row for the same
    approval) -> just mark the outbox row completed, never re-resume the
    LangGraph thread;
  - decision has a LangGraph thread -> ``resume_decision_graph`` with
    ``Command(resume=...)`` (same path the approvals API uses);
  - legacy record without a graph thread -> advance the decision state via
    the HITL state machine and write the checkpoint record.
  Each row is committed separately so one bad row cannot block the batch;
  failures increment ``attempt_count``, record ``last_error`` and stay
  ``failed_retryable`` until ``WORKER_MAX_ATTEMPTS`` is reached.
- ``--once``: process one batch and exit (smoke tests / cron-style runs).
- ``--init-db``: one-shot init job used by Compose ``migrate`` service:
  Alembic ``upgrade head`` (absolute script location, so cwd does not
  matter), then optional labelled synthetic demo seed
  (``SEED_DEMO_DATA=true``: KB/ontology/domain seed via
  ``db.seed.seed_demo_data``; ``SEED_DEMO_SQL=true`` on Postgres only:
  ``infra/seed/*.sql`` demo tables + read-only views). Both default off in
  code; the dev Compose file turns them on, prod-like keeps them off.

Health: the loop touches a heartbeat file (``WORKER_HEARTBEAT_FILE``,
default ``/tmp/alba-worker-heartbeat``) every poll; the image HEALTHCHECK
verifies its mtime is fresh instead of re-running startup checks.
SIGTERM/SIGINT stop the loop gracefully after the current batch.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger("alba_one.worker")

DEFAULT_HEARTBEAT_FILE = "/tmp/alba-worker-heartbeat"
PENDING_STATUSES = ("pending", "failed_retryable")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def touch_heartbeat(path: str | Path) -> None:
    """Write the current epoch to the heartbeat file (best effort)."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(time.time()), encoding="utf-8")
    except OSError as exc:  # healthcheck will surface a stale heartbeat
        logger.warning("worker heartbeat write failed: %s", exc)


def heartbeat_is_fresh(path: str | Path, max_age_seconds: float) -> bool:
    try:
        return (time.time() - Path(path).stat().st_mtime) <= max_age_seconds
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Outbox processing
# ---------------------------------------------------------------------------


async def _process_one_row(session: Any, row: Any, *, settings: Any) -> str:
    """Resume one outbox row inside ``session``; returns an outcome label.

    Raises on failure; the caller records attempt/error and commits.
    """
    from alba_one.agents.decision_state import DecisionStateType, transition_decision_state
    from alba_one.db import repositories as repo
    from alba_one.db.models import DecisionCheckpointORM

    record = await repo.get_decision_record(
        session, tenant_id=row.tenant_id, decision_id=row.decision_id
    )
    if record is None:
        raise LookupError(f"decision {row.decision_id!r} not found for outbox {row.id!r}")

    checkpoint = await session.get(DecisionCheckpointORM, row.decision_id)
    already_resumed = (
        checkpoint is not None
        and checkpoint.approval_id == row.approval_id
        and checkpoint.resumed_at is not None
    )
    payload = dict(row.resume_payload or {})
    action = str(payload.get("action") or "")

    if already_resumed:
        outcome = "already_resumed"
    elif record.get("graph_thread_id"):
        from alba_one.agents.decision_graph import (
            record_from_graph_state,
            resume_decision_graph,
        )

        graph_result = await resume_decision_graph(
            row.decision_id,
            {
                "action": action,
                "approval_id": row.approval_id,
                "questions": payload.get("questions", []),
                "version": int(record.get("version", 1)),
                "tracked_conditions": record.get("tracked_conditions", []),
            },
            database_url=settings.database_url,
            settings=settings,
        )
        if action == "request_more_evidence":
            refreshed = record_from_graph_state(graph_result)
            refreshed["created_at"] = record.get("created_at")
            refreshed["tracked_conditions"] = record.get("tracked_conditions", [])
            record.update(refreshed)
        outcome = "graph_resumed"
    else:
        # Legacy record without a LangGraph thread: advancing the state
        # machine is the resume (mirrors agents.hitl.outbox semantics).
        outcome = "state_advanced"

    if record.get("state") == "approval_recorded_resume_pending":
        new_state, new_loops = transition_decision_state(
            "approval_recorded_resume_pending",
            cast("DecisionStateType", row.target_state),
            evidence_loops_used=int(record.get("evidence_loops_used", 0)),
        )
        record["state"] = new_state
        record["evidence_loops_used"] = new_loops
    await repo.save_decision_record(session, record)

    now = datetime.now(UTC)
    if checkpoint is None:
        session.add(
            DecisionCheckpointORM(
                thread_id=row.decision_id,
                tenant_id=row.tenant_id,
                lang=str(record.get("lang", "ja")),
                decision_id=row.decision_id,
                approval_id=row.approval_id,
                action=action or None,
                checkpoint_json={"source": "worker", "outbox_id": row.id},
                resumed_at=now,
            )
        )
    elif not already_resumed:
        checkpoint.approval_id = row.approval_id
        checkpoint.action = action or checkpoint.action
        checkpoint.resumed_at = now

    row.status = "completed"
    row.completed_at = now
    row.last_error = None
    return outcome


async def process_pending_outbox(
    session_factory: Any,
    *,
    settings: Any,
    batch_size: int = 20,
    max_attempts: int = 10,
) -> dict[str, int]:
    """Process one batch of pending outbox rows; returns outcome counts."""
    from sqlalchemy import select

    from alba_one.db.models import OutboxORM

    counts = {"seen": 0, "completed": 0, "failed": 0, "skipped_max_attempts": 0}
    async with session_factory() as session:
        stmt = (
            select(OutboxORM)
            .where(OutboxORM.status.in_(PENDING_STATUSES))
            .order_by(OutboxORM.created_at, OutboxORM.id)
            .limit(batch_size)
        )
        # Claim rows safely when several workers run (Postgres only;
        # SQLite has no SKIP LOCKED and is single-writer local/test).
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        rows = list((await session.execute(stmt)).scalars().all())
        counts["seen"] = len(rows)
        for row in rows:
            if row.attempt_count >= max_attempts:
                counts["skipped_max_attempts"] += 1
                continue
            row.attempt_count += 1
            try:
                outcome = await _process_one_row(session, row, settings=settings)
            except Exception as exc:  # per-row isolation; retry next poll
                row.status = "failed_retryable"
                row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                counts["failed"] += 1
                logger.exception("outbox row %s failed (attempt %s)", row.id, row.attempt_count)
            else:
                counts["completed"] += 1
                logger.info("outbox row %s completed (%s)", row.id, outcome)
            await session.commit()
    return counts


async def run_worker_loop(
    *,
    poll_interval: float,
    batch_size: int,
    max_attempts: int,
    heartbeat_file: str,
    once: bool = False,
) -> int:
    """Startup checks, then poll until SIGTERM/SIGINT (or once)."""
    from alba_one.core.config import get_settings
    from alba_one.core.startup_checks import enforce_startup_checks
    from alba_one.db.session import get_session_factory

    enforce_startup_checks(dict(os.environ))
    settings = get_settings()
    session_factory = get_session_factory()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # non-Unix / non-main thread
            signal.signal(sig, lambda *_: stop.set())

    logger.info(
        "worker started (once=%s poll=%.1fs batch=%s max_attempts=%s)",
        once,
        poll_interval,
        batch_size,
        max_attempts,
    )
    while True:
        touch_heartbeat(heartbeat_file)
        try:
            counts = await process_pending_outbox(
                session_factory,
                settings=settings,
                batch_size=batch_size,
                max_attempts=max_attempts,
            )
            if counts["seen"]:
                logger.info("outbox batch: %s", counts)
        except Exception:
            logger.exception("outbox poll failed; will retry next interval")
            if once:
                return 1
        touch_heartbeat(heartbeat_file)
        if once or stop.is_set():
            break
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_interval)
        except TimeoutError:
            continue
        break
    logger.info("worker stopped gracefully")
    return 0


# ---------------------------------------------------------------------------
# One-shot DB init (Compose `migrate` service)
# ---------------------------------------------------------------------------


def _alembic_script_location() -> Path:
    override = os.getenv("ALEMBIC_SCRIPT_LOCATION")
    candidates = [
        Path(override) if override else None,
        Path(__file__).resolve().parents[2] / "alembic",  # apps/api/alembic (src layout)
        Path.cwd() / "apps" / "api" / "alembic",
        Path("/app/apps/api/alembic"),
    ]
    for candidate in candidates:
        if candidate is not None and (candidate / "env.py").is_file():
            return candidate
    raise FileNotFoundError("alembic script location not found; set ALEMBIC_SCRIPT_LOCATION")


def run_migrations(database_url: str) -> None:
    """Alembic ``upgrade head`` with an absolute script location."""
    from alembic import command
    from alembic.config import Config

    script_location = _alembic_script_location()
    config = Config(str(script_location.parent / "alembic.ini"))
    config.set_main_option("script_location", str(script_location))
    # env.py re-reads DATABASE_URL from the environment and normalizes the
    # async driver away; make sure it sees the URL we were given.
    os.environ["DATABASE_URL"] = database_url
    command.upgrade(config, "head")
    logger.info("alembic upgrade head complete (%s)", script_location)


def _apply_seed_sql(database_url: str) -> list[str]:
    """Apply infra/seed/*.sql (Postgres demo tables/views). Idempotent SQL."""
    from sqlalchemy import create_engine

    from alba_one.db.session import normalize_database_url
    from alba_one.kb.indexer import find_repo_root

    seed_dir = Path(os.getenv("SEED_SQL_DIR", str(find_repo_root() / "infra" / "seed")))
    files = sorted(seed_dir.glob("[0-9]*.sql"))
    if not files:
        raise FileNotFoundError(f"no seed SQL files in {seed_dir}")
    sync_url = normalize_database_url(database_url)
    engine = create_engine(sync_url)
    applied: list[str] = []
    try:
        with engine.begin() as conn:
            for path in files:
                conn.exec_driver_sql(path.read_text(encoding="utf-8"))
                applied.append(path.name)
    finally:
        engine.dispose()
    return applied


async def _seed_demo() -> dict[str, Any]:
    from alba_one.db.seed import seed_demo_data
    from alba_one.db.session import get_session_factory

    async with get_session_factory()() as session:
        result = await seed_demo_data(session)
        await session.commit()
    return result


def run_init_db() -> int:
    """Migrate, then optionally seed labelled synthetic demo data."""
    from alba_one.core.config import get_settings
    from alba_one.core.startup_checks import enforce_startup_checks
    from alba_one.db.session import is_sqlite_url

    enforce_startup_checks(dict(os.environ))
    settings = get_settings()
    run_migrations(settings.database_url)
    if _env_bool("SEED_DEMO_SQL"):
        if is_sqlite_url(settings.database_url):
            logger.warning("SEED_DEMO_SQL skipped: seed SQL is Postgres-only")
        else:
            logger.info("applied seed SQL: %s", _apply_seed_sql(settings.database_url))
    if _env_bool("SEED_DEMO_DATA"):
        result = asyncio.run(_seed_demo())
        logger.info(
            "demo seed complete (synthetic): documents=%s chunks=%s domain_records=%s",
            result.get("documents_indexed"),
            result.get("chunks_upserted"),
            result.get("mcp_domain_records_seeded"),
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ALBA ONE worker / DB init entrypoint")
    parser.add_argument("--once", action="store_true", help="process one outbox batch and exit")
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="run Alembic migrations (+ optional demo seed) and exit",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.getenv("WORKER_POLL_INTERVAL_SECONDS", "5")),
    )
    parser.add_argument("--batch-size", type=int, default=int(os.getenv("WORKER_BATCH_SIZE", "20")))
    parser.add_argument(
        "--max-attempts", type=int, default=int(os.getenv("WORKER_MAX_ATTEMPTS", "10"))
    )
    parser.add_argument(
        "--heartbeat-file",
        default=os.getenv("WORKER_HEARTBEAT_FILE", DEFAULT_HEARTBEAT_FILE),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if args.init_db:
        return run_init_db()
    return asyncio.run(
        run_worker_loop(
            poll_interval=args.poll_interval,
            batch_size=args.batch_size,
            max_attempts=args.max_attempts,
            heartbeat_file=args.heartbeat_file,
            once=args.once,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
