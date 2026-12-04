"""The SQL of the activation metrics in docs/architecture.md, Section 18.4.

The test runs the two queries of the doc, as they are, on a migrated database. Thus the doc
cannot drift from the schema and the ``run.completed`` rows. A qualifying run is a chat run
that a person started in the web app or a chat channel (``human_origin``). A run of an org API
key, an unattended run, a compact, and a review do not count. An internal org is not in the
cohort.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from tests.db.conftest import migrated_database

pytestmark = pytest.mark.filterwarnings("ignore::ResourceWarning")

DOC = Path(__file__).resolve().parents[2] / "docs" / "architecture.md"


HEADINGS = ("**7-day activation rate.**", "**7-day return use.**")


def _queries() -> list[str]:
    """The first SQL block after each heading of ``HEADINGS``, in Section 18.4."""
    text = DOC.read_text(encoding="utf-8")
    section = text[text.index("### 18.4 ") : text.index("## 19. ")]
    queries = []
    for heading in HEADINGS:
        found = re.search(r"```sql\n(.*?)```", section[section.index(heading) :], re.DOTALL)
        assert found is not None, f"no SQL after {heading}"
        queries.append(
            found[1]
            .replace(":period_start", "now() - interval '60 days'")
            .replace(":period_end", "now()")
        )
    return queries


HUMAN = {"kind": "chat", "compact": False, "unattended": False, "human_origin": True}
API_KEY = {**HUMAN, "human_origin": False}
"""A run of an org API key with approvals ``pending``: attended, but not from a person."""


async def _seed_and_run(url: str) -> list[dict[str, Any]]:
    connection = await asyncpg.connect(url)
    try:

        async def org(days_ago: int, internal: bool = False) -> uuid.UUID:
            org_id = uuid.uuid4()
            await connection.execute(
                "INSERT INTO orgs (id, name, slug, is_internal, created_by_auth_user_id,"
                " created_at) VALUES ($1, 'Org', $2, $3, $4, now() - make_interval(days => $5))",
                org_id,
                f"org-{org_id.hex[:12]}",
                internal,
                uuid.uuid4(),
                days_ago,
            )
            return org_id

        async def run(org_id: uuid.UUID, hours_after_signup: int, details: dict[str, Any]) -> None:
            await connection.execute(
                "INSERT INTO audit_log (org_id, actor_kind, action, target_type, target_id,"
                " details, created_at) SELECT id, 'system', 'run.completed', 'run', 'r',"
                " $2::jsonb, created_at + make_interval(hours => $3) FROM orgs WHERE id = $1",
                org_id,
                json.dumps(details),
                hours_after_signup,
            )

        returned = await org(30)
        await run(returned, 24, HUMAN)
        await run(returned, 72, HUMAN)
        once = await org(30)
        await run(once, 48, HUMAN)
        await run(once, 48, HUMAN)  # A second run at the same time: no later day.
        api_only = await org(30)
        await run(api_only, 24, API_KEY)
        await run(api_only, 72, API_KEY)
        other = await org(30)
        await run(other, 24, {**HUMAN, "unattended": True})
        await run(other, 25, {**HUMAN, "kind": "review"})
        await run(other, 26, {**HUMAN, "compact": True})
        await run(other, 24 * 9, HUMAN)  # After the first 7 days.
        mixed = await org(30)
        await run(mixed, 24, HUMAN)
        await run(mixed, 72, API_KEY)  # An API-key run is no return use.
        internal = await org(30, internal=True)
        await run(internal, 24, HUMAN)
        await run(internal, 72, HUMAN)
        young = await org(3)
        await run(young, 1, HUMAN)

        results = []
        for query in _queries():
            row = await connection.fetchrow(query)
            assert row is not None
            results.append(dict(row))
        return results
    finally:
        await connection.close()


def test_the_metrics_count_only_human_runs_of_external_orgs() -> None:
    with migrated_database() as url:
        activation, return_use = asyncio.run(_seed_and_run(url))
    # Cohort: returned, once, api_only, other, mixed (not internal, not young).
    assert (activation["cohort_orgs"], activation["activated_orgs"]) == (5, 3)
    assert str(activation["activation_rate_pct"]) == "60.0"
    # Activated: returned, once, mixed. Only "returned" has a human run on a later day.
    assert return_use == {"activated_orgs": 3, "returned_orgs": 1}
