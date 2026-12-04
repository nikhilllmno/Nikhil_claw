"""The durable run audit rows for the product metrics (docs/architecture.md, Section 18.4).

Each run that ends writes one audit row in the transaction that ends it:

- ``run.completed``: ``RunQueue.complete`` (``sama.orchestrator.queue``).
- ``run.failed`` and ``run.cancelled``: ``audit_runs_ended`` in this module. Each code path that
  ends a run without a completion calls it. ``ended_by`` names the path.

The backfill writes the same rows for the ended runs that do not have one: the runs from
before the change, and the runs that an old worker ended during the deploy. Run it after the
deploy, when no worker of the old version is left: ``python -m sama.admin backfill-run-audit``.

Each batch is a short transaction of its own, so the backfill never holds a long lock. A second
run adds no copy. The details have flags, ids, and closed codes only: no message text, no
failure message, no name, and no email.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Final, Literal, get_args

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from sama.runtime.contract import FailureCode

DEFAULT_BATCH: Final = 500
VIA: Final = "backfill"

RunEnd = Literal["worker", "cancel", "reaper", "review_off", "user_deleted", "workflow"]
"""The code path that ended a run without a completion (``details.ended_by``):

- ``worker``: the worker ended the run with a ``RunFailed`` result, a timeout, a cancel at a
  heartbeat, or a cancel before a pause (``RunQueue.fail``, ``RunQueue.pause``).
- ``cancel``: a person or a service cancelled a queued or paused run (``RunQueue.cancel``).
- ``reaper``: the lease expired and the run cannot start again (``RunQueue.reap``).
- ``review_off``: a person turned the background review off after it was queued.
- ``user_deleted``: the delete of a user cancelled the queued and paused runs of the user.
- ``workflow``: the close of a workflow instance cancelled the run of an agent step.
"""
RUN_ENDS: Final[tuple[str, ...]] = get_args(RunEnd)
UNKNOWN: Final = "unknown"
BACKFILL_LOCK: Final = "sama.backfill_run_audit"
"""The advisory lock of a backfill batch. Two backfills at the same time (for example, the new
command name and the old one) take turns, so the ``NOT EXISTS`` check of a batch sees the rows
of the other batch and no run gets two rows."""
"""The ``failure_code`` of a run with a code outside ``FailureCode``, and the ``ended_by`` of a
backfilled row."""
FAILURE_CODES: Final[tuple[str, ...]] = tuple(code.value for code in FailureCode)

_UUIDS: Final = ARRAY(UUID(as_uuid=True))

_FLAGS: Final = """
    'session_id', r.session_id::text, 'kind', r.kind, 'compact', r.compact,
    'side', r.side, 'runtime', r.runtime, 'human_origin', r.human_origin,
    'unattended', r.unattended
"""
# A closed set: the runs table has no check on failure_code, so an unknown value becomes
# ``unknown`` and no free text gets into the audit log.
_FAILURE_CODE: Final = f"""
    CASE WHEN r.failure_code = ANY(CAST(:codes AS text[])) THEN r.failure_code
         ELSE '{UNKNOWN}' END
"""
_COLUMNS: Final = """
    org_id, workspace_id, actor_kind, actor_user_id, action, target_type, target_id, run_id,
    details
"""
_ACTOR: Final = """
    CASE WHEN r.triggered_by_user_id IS NULL THEN 'system' ELSE 'user' END,
    r.triggered_by_user_id
"""

_ENDED: Final = text(
    f"""
INSERT INTO audit_log ({_COLUMNS})
SELECT r.org_id, s.workspace_id, {_ACTOR}, 'run.' || r.status, 'run', r.id::text, r.id,
       jsonb_build_object(
           {_FLAGS}, 'failure_code', {_FAILURE_CODE}, 'ended_by', CAST(:ended_by AS text)
       )
FROM runs r
JOIN sessions s ON s.org_id = r.org_id AND s.id = r.session_id
WHERE r.org_id = :org AND r.id = ANY(:ids) AND r.status IN ('failed', 'cancelled')
"""  # noqa: S608 - only the constants of this module; the values are bound parameters.
).bindparams(bindparam("ids", type_=_UUIDS))

_BATCH: Final = text(
    f"""
WITH written AS (
    INSERT INTO audit_log ({_COLUMNS}, created_at)
    SELECT r.org_id, s.workspace_id, {_ACTOR}, 'run.' || r.status, 'run', r.id::text, r.id,
           jsonb_build_object({_FLAGS}, 'via', CAST(:via AS text))
           || CASE WHEN r.status = 'completed' THEN '{{}}'::jsonb
                   ELSE jsonb_build_object(
                       'failure_code', {_FAILURE_CODE}, 'ended_by', '{UNKNOWN}'
                   ) END,
           coalesce(r.finished_at, r.created_at)
    FROM runs r
    JOIN sessions s ON s.org_id = r.org_id AND s.id = r.session_id
    WHERE r.status IN ('completed', 'failed', 'cancelled')
      AND NOT EXISTS (
          SELECT 1 FROM audit_log a
          WHERE a.org_id = r.org_id AND a.run_id = r.id AND a.action = 'run.' || r.status
      )
    ORDER BY r.finished_at NULLS FIRST, r.id
    LIMIT :batch
    RETURNING action
)
SELECT action, count(*) AS written FROM written GROUP BY action
"""  # noqa: S608 - only the constants of this module; the values are bound parameters.
)


async def lock_org_key(connection: AsyncConnection, org_id: uuid.UUID) -> None:
    """Takes the ``FOR KEY SHARE`` lock of the org row, which the insert of an audit row takes
    too (``audit_log.org_id`` is a foreign key). Call it before the lock of a run: an org delete
    locks the org first and then the runs, so the same order means a wait and not a deadlock."""
    await connection.execute(
        text("SELECT 1 FROM orgs WHERE id = :org FOR KEY SHARE"), {"org": org_id}
    )


async def audit_runs_ended(
    connection: AsyncConnection,
    org_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
    *,
    ended_by: RunEnd,
) -> None:
    """Writes ``run.failed`` or ``run.cancelled`` for each run of ``run_ids``.

    Call it in the transaction that ended the runs, with only the runs that this transaction
    ended: a run ends once, so each run gets one row. A run of the list that is not ``failed``
    or ``cancelled`` gets no row. ``created_at`` of a row is the end of its run (``now()`` of
    the transaction). The actor is the user who started the run, as for ``run.completed``."""
    if ended_by not in RUN_ENDS:
        raise ValueError(f"unknown ended_by: {ended_by}")
    if not run_ids:
        return
    await connection.execute(
        _ENDED,
        {"org": org_id, "ids": list(run_ids), "codes": list(FAILURE_CODES), "ended_by": ended_by},
    )


async def backfill_run_audit(engine: AsyncEngine, *, batch: int = DEFAULT_BATCH) -> dict[str, int]:
    """Writes ``run.completed``, ``run.failed``, or ``run.cancelled`` for each ended run without
    its row. Returns how many rows it wrote, per action. ``created_at`` of a row is the end of
    its run."""
    if batch < 1:
        raise ValueError("the batch must be 1 or more")
    totals = {"run.completed": 0, "run.failed": 0, "run.cancelled": 0}
    while True:
        async with engine.begin() as connection:
            await connection.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended(BACKFILL_LOCK, 0)))
            )
            rows = (
                await connection.execute(
                    _BATCH, {"via": VIA, "batch": batch, "codes": list(FAILURE_CODES)}
                )
            ).all()
        written = 0
        for row in rows:
            totals[row.action] += row.written
            written += row.written
        if written < batch:
            return totals
