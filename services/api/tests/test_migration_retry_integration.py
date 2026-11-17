"""`services/api/migrations/env.py` retries a revision that loses a lock wait, from the
last committed stamp."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config, _version_and_columns

from ge_api.db import migration_retry
from ge_api.db.migration_retry import RETRY_DELAYS_SECONDS, LockLossAfterCommit
from ge_api.db.schema_revision import alembic_head
from ge_api.testing import API_ROOT, temporary_migrated_database


def _write_revision(directory, revision, down_revision, upgrade, downgrade) -> None:
    """A revision file in `directory` whose upgrade and downgrade run the given
    statements; a nested list of statements runs in an autocommit block."""

    def body(statements) -> str:
        """The function body that runs `statements`, in order."""
        lines = []
        for statement in statements:
            if isinstance(statement, list):
                lines.append("    with op.get_context().autocommit_block():")
                lines += [f"        op.execute({s!r})" for s in statement]
            else:
                lines.append(f"    op.execute({statement!r})")
        return "\n".join(lines)

    (directory / f"{revision}_lock_test.py").write_text(
        f'''"""A revision written by a migration retry test."""

from alembic import op

revision = "{revision}"
down_revision = "{down_revision}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Run the test's upgrade statements."""
{body(upgrade)}


def downgrade() -> None:
    """Run the test's downgrade statements."""
{body(downgrade)}
'''
    )


@pytest.fixture
def held_table_migration(database_url, tmp_path, monkeypatch):
    """A disposable migrated database with a table a reader holds, a config that also
    loads revisions from `tmp_path`, and the retry pauses, each ending that reader."""
    held = f"held_{uuid4().hex[:12]}"
    pauses: list[float] = []
    with temporary_migrated_database(database_url, purpose="revision-lock") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        with engine.begin() as connection:
            connection.execute(sa.text(f"CREATE TABLE {held} (id integer)"))
        holder = engine.connect()
        holder.begin()
        holder.execute(sa.text(f"SELECT * FROM {held}"))
        original = migration_retry.upgrade_until_applied

        def end_the_reader(delay: float) -> None:
            """Stand in for a retry pause by ending the reader the attempt waited on."""
            pauses.append(delay)
            holder.rollback()

        def upgrade_until_applied(upgrade, **kwargs) -> None:
            """env.py's retry loop, with each pause ending the reader."""
            original(upgrade, sleep=end_the_reader, **kwargs)

        # Review finding shown invalid: Alembic execs env.py afresh on every command
        # (`load_module_py`), so its import reads this patch each time.
        monkeypatch.setattr(
            migration_retry, "upgrade_until_applied", upgrade_until_applied
        )
        config = _alembic_config(url)
        config.set_main_option(
            "version_locations",
            os.pathsep.join([str(API_ROOT / "migrations" / "versions"), str(tmp_path)]),
        )
        try:
            yield config, engine, held, pauses
        finally:
            holder.close()
            engine.dispose()


def test_a_lock_lost_after_an_earlier_revision_committed_replays_only_that_revision(
    held_table_migration, tmp_path, capsys
) -> None:
    """Each revision commits with its stamp, so a later revision that loses its lock
    wait is retried after an earlier one committed through an autocommit block."""
    config, engine, held, pauses = held_table_migration
    indexed, first, second = f"indexed_{uuid4().hex[:12]}", uuid4().hex[:12], "b" * 12
    _write_revision(
        tmp_path,
        first,
        alembic_head(),
        [
            f"CREATE TABLE {indexed} (id integer)",
            [f"CREATE INDEX CONCURRENTLY {indexed}_id ON {indexed} (id)"],
        ],
        [f"DROP TABLE {indexed}"],
    )
    _write_revision(
        tmp_path,
        second,
        first,
        [f"ALTER TABLE {held} ADD COLUMN c integer"],
        [f"ALTER TABLE {held} DROP COLUMN c"],
    )

    command.upgrade(config, "head")

    assert _version_and_columns(engine, held) == (second, ["c", "id"])
    assert pauses == [RETRY_DELAYS_SECONDS[0]]
    assert "migration attempt 1 lost a lock to live traffic" in capsys.readouterr().err


def test_a_lock_lost_after_a_revisions_own_autocommit_block_is_not_replayed(
    held_table_migration, tmp_path
) -> None:
    """A revision whose autocommit block committed is unstamped until it ends, so its
    own later lock loss fails the run and leaves the previous stamp in place."""
    config, engine, held, pauses = held_table_migration
    indexed, revision = f"indexed_{uuid4().hex[:12]}", uuid4().hex[:12]
    _write_revision(
        tmp_path,
        revision,
        alembic_head(),
        [
            f"CREATE TABLE {indexed} (id integer)",
            [f"CREATE INDEX CONCURRENTLY {indexed}_id ON {indexed} (id)"],
            f"ALTER TABLE {held} ADD COLUMN c integer",
        ],
        [f"DROP TABLE {indexed}"],
    )

    with pytest.raises(LockLossAfterCommit):
        command.upgrade(config, "head")

    assert _version_and_columns(engine, held) == (alembic_head(), ["id"])
    assert pauses == []
