"""Alembic environment.

Two things worth knowing.

**The URL comes from `ApiSettings`, never from alembic.ini.** One source means
`alembic upgrade head` and the running API cannot point at different databases,
which is the failure that produces "the migration ran but the column isn't
there". `GE_API_DATABASE_URL` overrides both at once, which is how the test
suite targets `ge_test`.

**Migrations run over a sync driver.** The application uses asyncpg; alembic
here swaps it for psycopg (v3) sync on a normalized URL.
Async migrations are possible but buy nothing -- migrations are serial by
nature -- and they make every `op.execute` in a version file harder to write.
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, event, pool, text

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from ge_api.db.migration_retry import (  # noqa: E402
    bound_lock_waits,
    guard_replay_after_partial_commit,
    oldest_lock_holder,
    upgrade_until_applied,
)
from ge_api.db.tables import Base  # noqa: E402  -- needs the path above
from ge_api.db.unmapped_tables import autogenerate_reads  # noqa: E402
from ge_api.db.zero_publication import publication_notifications  # noqa: E402
from ge_api.settings import get_api_settings  # noqa: E402

config = context.config

if config.config_file_name is not None:
    # Keep every already-created logger alive (stdlib default disables them).
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata
MIGRATION_LOCK_ID = 20046916911228754


def _sync_url() -> str:
    """The configured DSN with the async driver stripped.

    `-x url=...` wins if given (handy for one-off targets); otherwise
    `ApiSettings` decides, so there is one answer to "which database".
    """
    override = context.get_x_argument(as_dictionary=True).get("url")
    url = override or get_api_settings().required_database_url()
    return url.replace("postgresql+asyncpg://", "postgresql+psycopg://")


def run_migrations_offline() -> None:
    context.configure(
        url=_sync_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _targets_head() -> bool:
    """Use revision transactions for the release runner's fixed head(s) target."""
    # Review (PR 4384), shown invalid: get_revision_argument() never returns "heads".
    # Alembic 1.19.1 resolves it to the tuple of head ids (script/base.py:289-304),
    # the same call get_head_revisions() makes, so `upgrade heads` compares equal here.
    try:
        destination = context.get_revision_argument()
    except KeyError:
        return False
    raw_heads = context.get_head_revisions()
    if not raw_heads:
        return False
    heads = frozenset((raw_heads,) if isinstance(raw_heads, str) else raw_heads)
    if isinstance(destination, str):
        return {destination} == heads
    if isinstance(destination, tuple):
        return frozenset(destination) == heads
    return False


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _sync_url()
    per_revision = _targets_head()

    connectable = engine_from_config(
        section, prefix="sqlalchemy.", poolclass=pool.NullPool
    )

    def upgrade() -> None:
        """One attempt on a fresh connection, whose close frees the advisory lock."""
        with (
            connectable.connect() as connection,
            publication_notifications(connection) as watch_publication,
            guard_replay_after_partial_commit(connection) as revision_applied,
        ):
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                include_name=autogenerate_reads,
                # Review (Devin #2698): upgrade head commits each revision's stamp.
                # Older and relative targets keep the outer transaction, so a later
                # downgrade refusal rolls back the earlier steps. Standalone version
                # setup commits under that same outer transaction.
                transaction_per_migration=per_revision,
                on_version_apply=revision_applied if per_revision else None,
                # Catches a Python-side type change that would otherwise pass
                # autogenerate silently and diverge from the live schema.
                compare_type=True,
                compare_server_default=True,
            )
            with context.begin_transaction():
                connection.execute(
                    text("SELECT pg_advisory_lock(:lock_id)"),
                    {"lock_id": MIGRATION_LOCK_ID},
                )
                # Migrators queue for the advisory lock before setting a timeout.
                # Every new transaction gets its own timeout.
                bound_lock_waits(connection)
                event.listen(connection, "begin", bound_lock_waits)
                watch_publication()
                context.run_migrations()

    def lock_winner() -> str:
        """Name the lost wait's likely winner over a fresh connection."""
        with connectable.connect() as connection:
            return oldest_lock_holder(connection)

    upgrade_until_applied(upgrade, holder=lock_winner)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
