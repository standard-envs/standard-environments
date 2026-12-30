"""Withdraw public and audience-specific Run scores in pass three (STA-870)."""

from collections.abc import Iterator
from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "870b4f16be38"
down_revision = "d9e6c82bc701"
branch_labels = None
depends_on = None

_PUBLIC = Path(__file__).with_name("20261230_public_benchmark_rounds.py")
_EXTRA_COLUMNS = {
    "users": "role",
    "custom_benchmarks": "organization_id",
    "tasks": "contributor_id, organization_id",
    "run_groups": "submitted_by, organization_id",
    "job_submissions": "submitted_by, organization_id",
    "trials": "submitted_by",
}
_ORG = ("organization", "organization_id")
_NEW_SOURCES = {
    "custom_benchmark_shares": (
        "benchmark_id, user_id",
        (("direct", "benchmark_id"), ("benchmark", "benchmark_id")),
    ),
    "task_shares": ("task_id, user_id", (("task", "task_id"),)),
    "organization_members": (
        "organization_id, user_id",
        (_ORG, ("user", "md5(user_id)::uuid")),
    ),
    "organizations": ("organization_id, kind", (_ORG,)),
}

_WITHDRAW = """    IF NOT EXISTS (
        SELECT 1 FROM public_benchmark_round_pending WHERE txid = NEW.txid
    ) THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(870, 1);
    WITH changed AS (
        DELETE FROM public_benchmark_round_pending WHERE txid = NEW.txid
        RETURNING kind, source_id
    ), targets AS (
        SELECT source_id AS benchmark_id FROM changed WHERE kind = 'direct'
        UNION
        SELECT w.benchmark_id FROM changed
        JOIN public_benchmark_round_watches w USING (kind, source_id)
        UNION
        SELECT benchmark_id FROM (
            SELECT benchmark_id FROM public_benchmark_rounds
            UNION ALL SELECT benchmark_id FROM authorized_benchmark_rounds
            UNION ALL SELECT benchmark_id FROM public_benchmark_round_asks
            UNION ALL SELECT benchmark_id FROM public_benchmark_round_watches
        ) known WHERE EXISTS (SELECT 1 FROM changed WHERE kind = 'truncate')
    ), withdrawn AS (
        DELETE FROM public_benchmark_rounds r USING targets t
        WHERE r.benchmark_id = t.benchmark_id
    ), revoked AS (
        DELETE FROM authorized_benchmark_rounds r USING targets t
        WHERE r.benchmark_id = t.benchmark_id
    )
    INSERT INTO public_benchmark_round_asks (benchmark_id)
    SELECT benchmark_id FROM targets
    ON CONFLICT (benchmark_id) DO UPDATE SET request_seq = excluded.request_seq;
"""


def _triggers(*, restore: bool) -> Iterator[str]:
    """Render the frozen public capture functions with or without the new edges."""
    public = run_path(str(_PUBLIC))
    sources = public["_SOURCES"]
    capture = public["_capture"]
    transitions = public["_TRANSITIONS"]
    withdrawal = public["_WITHDRAW"] if restore else _WITHDRAW
    yield public["_SETTLE"] + withdrawal + public["_END"]
    for table, extra in _EXTRA_COLUMNS.items():
        if not restore:
            columns, edges = sources[table]
            sources[table] = (f"{columns}, {extra}", edges)
        yield capture(table).replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    for table, source in _NEW_SOURCES.items():
        if restore:
            for event in transitions:
                yield f"DROP TRIGGER pbr_{event.lower()}_{table} ON {table}"
            yield f"DROP FUNCTION pbr_{table}()"
        else:
            sources[table] = source
            yield capture(table)
            for event, transition in transitions.items():
                yield (
                    f"CREATE TRIGGER pbr_{event.lower()}_{table} AFTER {event} "
                    f"ON {table} "
                    f"{transition} FOR EACH STATEMENT EXECUTE FUNCTION pbr_{table}()"
                )


def upgrade() -> None:
    """Create the grant table empty and withdraw both kinds of answer together."""
    op.create_table(
        "authorized_benchmark_rounds",
        sa.Column("benchmark_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("priority", sa.SmallInteger, nullable=False),
        sa.Column(
            "page_version",
            sa.Uuid,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("answer", JSONB, nullable=False),
        sa.Column("organization_id", sa.Uuid),
        sa.Column("generation", sa.BigInteger, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_seq", sa.BigInteger, nullable=False),
        sa.CheckConstraint(
            "(priority = 4) = (organization_id IS NOT NULL)", name="organization_grant"
        ),
    )
    for ddl in _triggers(restore=False):
        # bounded: one definition per changed capture, trigger or settlement function.
        op.execute(ddl)


def downgrade() -> None:
    """Restore the public captures and pass three before dropping audience grants."""
    for ddl in _triggers(restore=True):
        # bounded: restore six captures and settlement, remove the four new sources.
        op.execute(ddl)
    op.drop_table("authorized_benchmark_rounds")
