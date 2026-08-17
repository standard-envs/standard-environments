"""task provenance: benchmark corpus is not sellable inventory

SPEC 8.6 imports the 480-task apex-agents corpus as the first benchmark suite.
Those tasks are accepted, runnable, and benchmark-grade -- and they are not
contributor-owned inventory. `ReviewState` cannot express that, because every
value it has is a point in one review lifecycle; "may this be sold" is a
different question from "how far through review is this".

So `tasks.provenance` is a second, orthogonal enum, defaulted to `contributed`
so that every existing row and every ordinary submission keeps its current
meaning. Only an import writes `benchmark_reference`.

The trigger is the part that makes it a guarantee rather than a convention. A
`WHERE provenance = 'contributed'` in the listing route would hold until the
second write path appears -- a CLI, a bulk importer, a fixture, an admin
backfill -- and SPEC 8.6's requirement is that benchmark content can *never*
reach a listing or a delivery without explicit promotion. That is a statement
about the contents of a table, so the database enforces it, exactly as it
already enforces the ledger's append-only rule.

`listing_sample_tasks` is guarded too, and it is the easier one to forget: a
sample task is the free preview attached to a listing, so leaking a benchmark
task through it hands the corpus to the labs being benchmarked without even
charging for it.

Promotion stays possible and stays deliberate: set `provenance` to
`contributed`, then create the listing.

Revision ID: c41f7a9b2d05
Revises: 8b8404a34103
Create Date: 2026-08-17 20:10:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c41f7a9b2d05"
down_revision: str | None = "8b8404a34103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Built explicitly rather than let SQLAlchemy emit it as a side effect of
#: `add_column`: the enum has to exist before the column references it, and an
#: implicit CREATE TYPE inside add_column is not something the downgrade knows
#: how to undo.
_PROVENANCE = sa.Enum(
    "contributed",
    "benchmark_reference",
    name="task_provenance",
)


def upgrade() -> None:
    _PROVENANCE.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "tasks",
        sa.Column(
            "provenance",
            _PROVENANCE,
            nullable=False,
            server_default="contributed",
        ),
    )
    op.create_index(op.f("ix_tasks_provenance"), "tasks", ["provenance"], unique=False)

    # One function, two triggers. Both tables reference a task and both are a
    # route to a lab's hands, so both ask the same question; writing it once
    # means the two answers cannot drift.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION tasks_sellable_provenance()
        RETURNS TRIGGER AS $$
        DECLARE
            task_provenance_value TEXT;
        BEGIN
            SELECT provenance::TEXT INTO task_provenance_value
            FROM tasks WHERE task_id = NEW.task_id;

            IF task_provenance_value IS DISTINCT FROM 'contributed' THEN
                RAISE EXCEPTION
                    'task % has provenance % and cannot be listed or delivered. '
                    'Promote it explicitly (set tasks.provenance to '
                    '''contributed'') before creating a %.',
                    NEW.task_id, task_provenance_value, TG_TABLE_NAME;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_listings_sellable_provenance
        BEFORE INSERT OR UPDATE OF task_id ON listings
        FOR EACH ROW EXECUTE FUNCTION tasks_sellable_provenance();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_listing_sample_tasks_sellable_provenance
        BEFORE INSERT OR UPDATE OF task_id ON listing_sample_tasks
        FOR EACH ROW EXECUTE FUNCTION tasks_sellable_provenance();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_listing_sample_tasks_sellable_provenance "
        "ON listing_sample_tasks;"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_listings_sellable_provenance ON listings;"
    )
    op.execute("DROP FUNCTION IF EXISTS tasks_sellable_provenance();")
    op.drop_index(op.f("ix_tasks_provenance"), table_name="tasks")
    op.drop_column("tasks", "provenance")
    _PROVENANCE.drop(op.get_bind(), checkfirst=True)
