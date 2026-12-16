"""Add per-run-group freshness counter tables, pass-3 settle triggers, and
`stored_benchmark_rounds` generation and private coverage columns (STA-868A, ADR-0058).

Revision ID: 868a9c4e2d1f.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.types import UserDefinedType

revision: str = "868a9c4e2d1f"
down_revision: str | Sequence[str] | None = "1b6d2fb52966"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


class _Xid8(UserDefinedType[int]):
    """PostgreSQL 64-bit transaction identifier (`xid8`) column type."""

    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        """Render the native PostgreSQL `xid8` type name."""
        del kw
        return "xid8"


# Frozen literal copy of `ge_api.services.run_group_freshness.freshness_sql()` and
# `freshness_downgrade_sql()`, held equal by
# `test_migration_matches_freshness_registry_sql` in
# `services/api/tests/test_run_group_freshness.py`.
_UPGRADE_DDL: tuple[str, ...] = (
    """CREATE OR REPLACE FUNCTION settle_run_group_revisions() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM run_group_revision_markers
    WHERE txid = NEW.txid AND stage = NEW.stage;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF NEW.stage < 3 THEN
        INSERT INTO run_group_revision_markers (txid, stage)
        VALUES (NEW.txid, NEW.stage + 1)
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    WITH drained AS (
        DELETE FROM run_group_revision_pending
        WHERE txid = NEW.txid
        RETURNING group_id
    )
    INSERT INTO run_group_revisions (group_id, revision)
    SELECT group_id, 1
    FROM drained
    ORDER BY group_id
    ON CONFLICT (group_id) DO UPDATE
    SET revision = run_group_revisions.revision + 1;
    RETURN NULL;
END;
$$""",
    "ALTER FUNCTION settle_run_group_revisions() SET jit = off",
    (
        "CREATE CONSTRAINT TRIGGER run_group_revision_marker_step"
        " AFTER INSERT ON run_group_revision_markers"
        " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
        " EXECUTE FUNCTION settle_run_group_revisions()"
    ),
    (
        "CREATE OR REPLACE FUNCTION run_group_revision_trial_outcomes()"
        " RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    IF NOT EXISTS (SELECT 1 FROM rgr_new_rows) THEN\n"
        "        RETURN NULL;\n"
        "    END IF;\n"
        "    IF TG_OP = 'INSERT' THEN\n"
        "        WITH added AS (SELECT DISTINCT root_agent_job_id, trial_id"
        " FROM rgr_new_rows WHERE root_agent_job_id IS NOT NULL"
        " AND (eligible OR ungraded)),"
        " added_roots AS (SELECT DISTINCT root_agent_job_id FROM added),"
        " groups AS (SELECT m.group_id FROM run_group_jobs m"
        " JOIN added_roots a ON m.job_id = a.root_agent_job_id"
        " UNION SELECT m.group_id FROM run_group_attempt_executions m"
        " JOIN added_roots a ON m.job_id = a.root_agent_job_id),"
        " queued AS (INSERT INTO run_group_revision_pending (txid, group_id)"
        " SELECT pg_current_xact_id(), group_id FROM groups"
        " ON CONFLICT DO NOTHING RETURNING group_id)"
        " INSERT INTO run_group_revision_markers (txid, stage)"
        " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
        " ON CONFLICT DO NOTHING;\n"
        "    ELSE\n"
        "        WITH added AS (SELECT root_agent_job_id, trial_id"
        " FROM rgr_new_rows WHERE root_agent_job_id IS NOT NULL"
        " AND (eligible OR ungraded) EXCEPT SELECT root_agent_job_id, trial_id"
        " FROM rgr_old_rows WHERE root_agent_job_id IS NOT NULL"
        " AND (eligible OR ungraded)),"
        " added_roots AS (SELECT DISTINCT root_agent_job_id FROM added),"
        " groups AS (SELECT m.group_id FROM run_group_jobs m"
        " JOIN added_roots a ON m.job_id = a.root_agent_job_id"
        " UNION SELECT m.group_id FROM run_group_attempt_executions m"
        " JOIN added_roots a ON m.job_id = a.root_agent_job_id),"
        " queued AS (INSERT INTO run_group_revision_pending (txid, group_id)"
        " SELECT pg_current_xact_id(), group_id FROM groups"
        " ON CONFLICT DO NOTHING RETURNING group_id)"
        " INSERT INTO run_group_revision_markers (txid, stage)"
        " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
        " ON CONFLICT DO NOTHING;\n"
        "    END IF;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$"
    ),
    "ALTER FUNCTION run_group_revision_trial_outcomes() SET jit = off",
    (
        "CREATE TRIGGER rgr_trial_outcomes_insert AFTER INSERT ON trial_outcomes\n"
        "    REFERENCING NEW TABLE AS rgr_new_rows\n"
        "    FOR EACH STATEMENT EXECUTE FUNCTION run_group_revision_trial_outcomes()"
    ),
    (
        "CREATE TRIGGER rgr_trial_outcomes_update AFTER UPDATE ON trial_outcomes\n"
        "    REFERENCING OLD TABLE AS rgr_old_rows NEW TABLE AS rgr_new_rows\n"
        "    FOR EACH STATEMENT EXECUTE FUNCTION run_group_revision_trial_outcomes()"
    ),
    (
        "CREATE OR REPLACE FUNCTION run_group_revision_run_group_jobs()"
        " RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    IF NOT EXISTS (SELECT 1 FROM rgr_new_rows) THEN\n"
        "        RETURN NULL;\n"
        "    END IF;\n"
        "    IF TG_OP = 'INSERT' THEN\n"
        "        WITH added AS (SELECT DISTINCT group_id, job_id FROM rgr_new_rows),"
        " groups AS (SELECT DISTINCT group_id FROM added),"
        " queued AS (INSERT INTO run_group_revision_pending (txid, group_id)"
        " SELECT pg_current_xact_id(), group_id FROM groups"
        " ON CONFLICT DO NOTHING RETURNING group_id)"
        " INSERT INTO run_group_revision_markers (txid, stage)"
        " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
        " ON CONFLICT DO NOTHING;\n"
        "    ELSE\n"
        "        WITH added AS (SELECT group_id, job_id FROM rgr_new_rows"
        " EXCEPT SELECT group_id, job_id FROM rgr_old_rows),"
        " groups AS (SELECT DISTINCT group_id FROM added),"
        " queued AS (INSERT INTO run_group_revision_pending (txid, group_id)"
        " SELECT pg_current_xact_id(), group_id FROM groups"
        " ON CONFLICT DO NOTHING RETURNING group_id)"
        " INSERT INTO run_group_revision_markers (txid, stage)"
        " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
        " ON CONFLICT DO NOTHING;\n"
        "    END IF;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$"
    ),
    "ALTER FUNCTION run_group_revision_run_group_jobs() SET jit = off",
    (
        "CREATE TRIGGER rgr_run_group_jobs_insert AFTER INSERT ON run_group_jobs\n"
        "    REFERENCING NEW TABLE AS rgr_new_rows\n"
        "    FOR EACH STATEMENT EXECUTE FUNCTION run_group_revision_run_group_jobs()"
    ),
    (
        "CREATE TRIGGER rgr_run_group_jobs_update AFTER UPDATE ON run_group_jobs\n"
        "    REFERENCING OLD TABLE AS rgr_old_rows NEW TABLE AS rgr_new_rows\n"
        "    FOR EACH STATEMENT EXECUTE FUNCTION run_group_revision_run_group_jobs()"
    ),
    (
        "CREATE OR REPLACE FUNCTION run_group_revision_run_group_attempt_executions()"
        " RETURNS trigger\n"
        "LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    IF NOT EXISTS (SELECT 1 FROM rgr_new_rows) THEN\n"
        "        RETURN NULL;\n"
        "    END IF;\n"
        "    IF TG_OP = 'INSERT' THEN\n"
        "        WITH added AS (SELECT DISTINCT group_id, job_id FROM rgr_new_rows),"
        " groups AS (SELECT DISTINCT group_id FROM added),"
        " queued AS (INSERT INTO run_group_revision_pending (txid, group_id)"
        " SELECT pg_current_xact_id(), group_id FROM groups"
        " ON CONFLICT DO NOTHING RETURNING group_id)"
        " INSERT INTO run_group_revision_markers (txid, stage)"
        " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
        " ON CONFLICT DO NOTHING;\n"
        "    ELSE\n"
        "        WITH added AS (SELECT group_id, job_id FROM rgr_new_rows"
        " EXCEPT SELECT group_id, job_id FROM rgr_old_rows),"
        " groups AS (SELECT DISTINCT group_id FROM added),"
        " queued AS (INSERT INTO run_group_revision_pending (txid, group_id)"
        " SELECT pg_current_xact_id(), group_id FROM groups"
        " ON CONFLICT DO NOTHING RETURNING group_id)"
        " INSERT INTO run_group_revision_markers (txid, stage)"
        " SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued)"
        " ON CONFLICT DO NOTHING;\n"
        "    END IF;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$"
    ),
    "ALTER FUNCTION run_group_revision_run_group_attempt_executions() SET jit = off",
    (
        "CREATE TRIGGER rgr_run_group_attempt_executions_insert"
        " AFTER INSERT ON run_group_attempt_executions\n"
        "    REFERENCING NEW TABLE AS rgr_new_rows\n"
        "    FOR EACH STATEMENT EXECUTE FUNCTION"
        " run_group_revision_run_group_attempt_executions()"
    ),
    (
        "CREATE TRIGGER rgr_run_group_attempt_executions_update"
        " AFTER UPDATE ON run_group_attempt_executions\n"
        "    REFERENCING OLD TABLE AS rgr_old_rows NEW TABLE AS rgr_new_rows\n"
        "    FOR EACH STATEMENT EXECUTE FUNCTION"
        " run_group_revision_run_group_attempt_executions()"
    ),
)

_DOWNGRADE_DDL: tuple[str, ...] = (
    (
        "DROP TRIGGER IF EXISTS rgr_run_group_attempt_executions_update"
        " ON run_group_attempt_executions"
    ),
    (
        "DROP TRIGGER IF EXISTS rgr_run_group_attempt_executions_insert"
        " ON run_group_attempt_executions"
    ),
    "DROP FUNCTION IF EXISTS run_group_revision_run_group_attempt_executions()",
    "DROP TRIGGER IF EXISTS rgr_run_group_jobs_update ON run_group_jobs",
    "DROP TRIGGER IF EXISTS rgr_run_group_jobs_insert ON run_group_jobs",
    "DROP FUNCTION IF EXISTS run_group_revision_run_group_jobs()",
    "DROP TRIGGER IF EXISTS rgr_trial_outcomes_update ON trial_outcomes",
    "DROP TRIGGER IF EXISTS rgr_trial_outcomes_insert ON trial_outcomes",
    "DROP FUNCTION IF EXISTS run_group_revision_trial_outcomes()",
    (
        "DROP TRIGGER IF EXISTS run_group_revision_marker_step"
        " ON run_group_revision_markers"
    ),
    "DROP FUNCTION IF EXISTS settle_run_group_revisions()",
)


def upgrade() -> None:
    """Create private freshness tables, header columns, and pass-3 settle triggers."""
    op.create_table(
        "run_group_revisions",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column(
            "revision",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.PrimaryKeyConstraint("group_id", name=op.f("pk_run_group_revisions")),
    )
    op.create_table(
        "run_group_revision_pending",
        sa.Column(
            "txid",
            _Xid8(),
            nullable=False,
            server_default=sa.text("pg_current_xact_id()"),
        ),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint(
            "txid", "group_id", name=op.f("pk_run_group_revision_pending")
        ),
    )
    op.create_table(
        "run_group_revision_markers",
        sa.Column(
            "txid",
            _Xid8(),
            nullable=False,
            server_default=sa.text("pg_current_xact_id()"),
        ),
        sa.Column("stage", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint(
            "stage IN (1, 2, 3)",
            name=op.f("ck_run_group_revision_markers_stage_valid"),
        ),
        sa.PrimaryKeyConstraint(
            "txid", "stage", name=op.f("pk_run_group_revision_markers")
        ),
    )
    op.add_column(
        "stored_benchmark_rounds",
        sa.Column(
            "generation",
            sa.BigInteger(),
            sa.Identity(always=True, cycle=False),
            nullable=False,
        ),
    )
    op.add_column(
        "stored_benchmark_rounds",
        sa.Column("coverage_group_ids", ARRAY(sa.Uuid()), nullable=True),
    )
    op.add_column(
        "stored_benchmark_rounds",
        sa.Column("coverage_group_revisions", ARRAY(sa.BigInteger()), nullable=True),
    )
    op.add_column(
        "stored_benchmark_rounds",
        sa.Column("coverage_omissions", JSONB(), nullable=True),
    )
    for statement in _UPGRADE_DDL:
        op.execute(statement)


def downgrade() -> None:
    """Drop freshness triggers, functions, header columns, and private tables."""
    for statement in _DOWNGRADE_DDL:
        op.execute(statement)
    op.drop_column("stored_benchmark_rounds", "coverage_omissions")
    op.drop_column("stored_benchmark_rounds", "coverage_group_revisions")
    op.drop_column("stored_benchmark_rounds", "coverage_group_ids")
    op.drop_column("stored_benchmark_rounds", "generation")
    op.drop_table("run_group_revision_markers")
    op.drop_table("run_group_revision_pending")
    op.drop_table("run_group_revisions")
