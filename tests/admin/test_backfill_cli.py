"""Tests of ``python -m sama.admin backfill-run-audit`` (docs/architecture.md, Section 18.4)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.pool import NullPool

from sama.admin.__main__ import main
from sama.db import create_engine
from sama.db.models import AuditEntry, Run
from sama.observability.activation import audit_runs_ended, backfill_run_audit
from tests.orchestrator.conftest import Tenant, add_tenant

ENDED = datetime(2026, 11, 20, 10, tzinfo=UTC)
ACTIONS = ("run.completed", "run.failed", "run.cancelled")
SECRET = "a private reply for mia@example.test"

# label: (status, failure_code, by mia, unattended)
OLD_RUNS: dict[str, tuple[str, str | None, bool, bool]] = {
    "by_user": ("completed", None, True, False),
    "automated": ("completed", None, False, True),
    "failed": ("failed", "model_error", True, False),
    "cancelled": ("cancelled", "cancelled", True, False),
    "free_text": ("failed", f"Traceback: {SECRET}", False, False),
    "live": ("failed", "timeout", True, False),
    "open": ("queued", None, True, False),
}


async def _old_runs(url: str) -> tuple[Tenant, dict[str, uuid.UUID]]:
    """A tenant with runs that ended before the change, so they have no audit row. The run
    ``live`` ended after the change: it has its ``run.failed`` row already."""
    engine = create_engine(url, poolclass=NullPool)
    try:
        tenant = await add_tenant(engine)
        runs = {label: uuid.uuid4() for label in OLD_RUNS}
        async with engine.begin() as connection:
            for label, (status, code, by_user, unattended) in OLD_RUNS.items():
                ended = status != "queued"
                await connection.execute(
                    insert(Run).values(
                        id=runs[label],
                        org_id=tenant.org,
                        session_id=tenant.ids["s1"],
                        agent_profile_id=tenant.ids["profile"],
                        runtime="fake",
                        status=status,
                        failure_code=code,
                        failure_message=SECRET if code else None,
                        triggered_by_user_id=tenant.ids["mia"] if by_user else None,
                        unattended=unattended,
                        finished_at=ENDED if ended else None,
                    )
                )
            await audit_runs_ended(connection, tenant.org, [runs["live"]], ended_by="worker")
        return tenant, runs
    finally:
        await engine.dispose()


async def _rows(url: str, org: uuid.UUID) -> list[Any]:
    engine = create_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            return list(
                (
                    await connection.execute(
                        select(AuditEntry)
                        .where(AuditEntry.org_id == org, AuditEntry.action.in_(ACTIONS))
                        .order_by(AuditEntry.id)
                    )
                ).all()
            )
    finally:
        await engine.dispose()


def _flags(tenant: Tenant, *, unattended: bool = False) -> dict[str, Any]:
    return {
        "session_id": str(tenant.ids["s1"]),
        "kind": "chat",
        "compact": False,
        "side": False,
        "runtime": "fake",
        "human_origin": False,
        "unattended": unattended,
        "via": "backfill",
    }


def test_the_backfill_writes_one_row_per_ended_run_without_message_text(
    queue_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant, runs = asyncio.run(_old_runs(queue_database_url))
    monkeypatch.setenv("SAMA_DATABASE_URL", queue_database_url)
    # A batch of 1 proves that the loop goes on until no run is left.
    assert main(["backfill-run-audit", "--batch", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["written"] == out["run.completed"] + out["run.failed"] + out["run.cancelled"]
    assert out["run.completed"] >= 2
    assert out["run.failed"] >= 2
    assert out["run.cancelled"] >= 1

    rows = asyncio.run(_rows(queue_database_url, tenant.org))
    by_run: dict[uuid.UUID, list[Any]] = {}
    for row in rows:
        by_run.setdefault(row.run_id, []).append(row)
    assert set(by_run) == {runs[label] for label in OLD_RUNS if label != "open"}
    assert all(len(found) == 1 for found in by_run.values()), "one row per run"

    (first,) = by_run[runs["by_user"]]
    assert (first.action, first.actor_kind, first.actor_user_id, first.workspace_id) == (
        "run.completed",
        "user",
        tenant.ids["mia"],
        tenant.ids["ws"],
    )
    assert first.created_at == ENDED
    assert first.details == _flags(tenant)
    (second,) = by_run[runs["automated"]]
    assert (second.actor_kind, second.details) == ("system", _flags(tenant, unattended=True))

    (failed,) = by_run[runs["failed"]]
    assert (failed.action, failed.actor_kind, failed.created_at) == ("run.failed", "user", ENDED)
    assert failed.details == _flags(tenant) | {"failure_code": "model_error", "ended_by": "unknown"}
    (cancelled,) = by_run[runs["cancelled"]]
    assert cancelled.action == "run.cancelled"
    assert cancelled.details["failure_code"] == "cancelled"
    (free_text,) = by_run[runs["free_text"]]
    assert (free_text.action, free_text.details["failure_code"]) == ("run.failed", "unknown")
    (live,) = by_run[runs["live"]]
    assert "via" not in live.details, "the live row stays, the backfill adds no copy"
    assert all("example.test" not in str(row.details) for row in rows)

    # A second run adds no copy, with the new name or the old name.
    for command in ("backfill-run-audit", "backfill-run-completed"):
        assert main([command]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "written": 0,
            "run.completed": 0,
            "run.failed": 0,
            "run.cancelled": 0,
        }
    assert len(asyncio.run(_rows(queue_database_url, tenant.org))) == len(rows)


async def _two_backfills(url: str) -> list[dict[str, int]]:
    engines = [create_engine(url, poolclass=NullPool) for _ in range(2)]
    try:
        return list(await asyncio.gather(*(backfill_run_audit(e, batch=1) for e in engines)))
    finally:
        for engine in engines:
            await engine.dispose()


def test_two_backfills_at_the_same_time_write_one_row_per_run(queue_database_url: str) -> None:
    """The command and its old name can run at the same time. The batches take turns."""
    tenant, runs = asyncio.run(_old_runs(queue_database_url))
    asyncio.run(_two_backfills(queue_database_url))
    rows = asyncio.run(_rows(queue_database_url, tenant.org))
    ended = [label for label in OLD_RUNS if label != "open"]
    assert sorted(str(row.run_id) for row in rows) == sorted(str(runs[k]) for k in ended)


def test_the_batch_must_be_positive(
    queue_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SAMA_DATABASE_URL", queue_database_url)
    with pytest.raises(SystemExit):
        main(["backfill-run-audit", "--batch", "0"])
    assert "--batch must be 1 or more" in capsys.readouterr().err
    engine = create_engine(queue_database_url, poolclass=NullPool)
    with pytest.raises(ValueError, match="1 or more"):
        asyncio.run(backfill_run_audit(engine, batch=0))
    asyncio.run(engine.dispose())
