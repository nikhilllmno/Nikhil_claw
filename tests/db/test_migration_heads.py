"""The migrations have exactly one alembic head, and each revision id is unique.

Two pull requests can each add a revision with the same ``down_revision``. CI passes on each pull
request alone, but on ``main`` the two revisions make two heads, and ``alembic upgrade head`` in
the Fly release command fails. This test fails on ``main`` in that case. The fix: the pull
request that merges second changes its migration to the next revision number, with the
``down_revision`` of the other migration, and renames the file.

The test reads only the migration files. It does not need a database.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from alembic.script import ScriptDirectory

from tests.db.conftest import alembic_config

VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"
REVISION = re.compile(r'^revision: str = "([^"]+)"$', re.MULTILINE)


def test_the_migrations_have_exactly_one_alembic_head() -> None:
    # The URL is not used: ``ScriptDirectory`` reads only ``script_location``.
    script = ScriptDirectory.from_config(alembic_config("postgresql://unused/unused"))
    heads = script.get_heads()
    assert len(heads) == 1, (
        f"alembic has {len(heads)} heads: {sorted(heads)}. Give one of the new migrations the "
        "next revision number and the down_revision of the other, and rename its file."
    )


def test_each_revision_id_is_in_one_migration_file_only() -> None:
    """Alembic only warns when two files have the same revision id. Both files can then carry the
    same ``down_revision``, which is the collision of two pull requests that both add ``0053``."""
    ids = Counter(
        match
        for path in VERSIONS.glob("*.py")
        for match in REVISION.findall(path.read_text(encoding="utf-8"))
    )
    assert ids, "no migration file has a revision id"
    duplicates = sorted(revision for revision, count in ids.items() if count > 1)
    assert duplicates == [], f"revision ids in more than one file: {duplicates}"
