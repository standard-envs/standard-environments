"""task visibility and fork lineage: private by default, enforced in the query

Tickets 007 and 008 in one file, per 008's own note. They touch the same table
and the same INSERT-time rule, and splitting them would mean two migrations
where the second only makes sense in the presence of the first.

**What changes, in one sentence: a task is now private unless its author says
otherwise, where before it was public as soon as a reviewer accepted it.**

D17 and R1 say nothing a contributor authors is visible to another contributor
until they choose it. What existed was a two-case rule derived from review
state -- `state = accepted`, or you are the contributor, or you are an admin --
which conflated "reviewed" with "visible", offered no way to share with a named
person, and made an unreviewed task author-only by accident of the review
lifecycle rather than by design. So publication was a side effect of being
reviewed, and a contributor never actually chose it.

`tasks.visibility` is therefore a third axis, orthogonal to both `state` and
`provenance`, defaulted at the server to `private` so that an INSERT which
forgets the column cannot publish anything. The two axes AND rather than
substitute (R1): being accepted no longer makes a task readable, and being
`listed` additionally requires being accepted.

`task_shares` is the "who did you choose" half -- category B, normalized, real
foreign keys. Collaboration is `can_edit = true` on a share row rather than a
second enum: modelling "may edit" twice guarantees the two copies disagree the
first time someone is downgraded from editor to reader.

**Three of the six values are not a user's write.** `benchmark`, `listed`, and
`rfq_submitted` record that something happened -- curation, an accepted review,
an RFQ submission -- so a route accepting them from a request body would let any
contributor publish to the catalog with a PATCH. `trg_tasks_visibility` refuses
those writes, following `trg_listings_sellable_provenance` exactly: the rule is
about what may exist in the table, so it belongs to the table, and the moment a
second write path appears -- a CLI, a fixture, a bulk importer, an admin
backfill -- a route-level check is enforcing it for one caller out of five.

The same trigger *derives* two INSERT-time values, which is the part that keeps
every write path from having to remember them:

* `provenance = benchmark_reference` lands `visibility = benchmark`. R25: the
  imported corpus is public and clonable, which is what makes it a teaching
  surface (SPEC 8.4a, 8.5). This is why ticket 006's re-ingest of the 480 rows
  needs no visibility code of its own.
* `forked_from_digest IS NOT NULL` lands `private`, whatever the parent was
  (SPEC 8.4g, ticket 008). It runs second and therefore wins: forking a public
  benchmark task must not publish the fork.

A fork's privacy is enforced at INSERT rather than as a CHECK constraint on
purpose. `forked_from_digest IS NULL OR visibility = 'private'` would constrain
the row forever instead of the insert, and the first contributor to legitimately
share their fork would hit an IntegrityError with no way forward.

**The backfill.** Imported corpus rows are set to `benchmark`, matching what the
trigger derives for the same provenance on INSERT -- one rule at both entry
points rather than two that disagree for a release.

R1 originally read "the 294 pre-existing rows backfill to private", and an
earlier version of this migration did that. The principal then scoped R1: it
governs *user-authored* content and only once user identity exists, which is P4.
Before accounts there is no owner to be private from, so everything now is
public and R25 governs this population (SPEC 11 R1/R25, amended). Set explicitly
rather than left to the column default, so the value is a decision in the
migration history rather than an accident of DDL ordering. The `WHERE
provenance = 'benchmark_reference'` guard costs nothing and makes the statement
correct on a database that is not this one, where a contributor's genuine draft
might be sitting in the same table.

Row count note: the ticket says 480 imported rows; the database has **294**
(the README's own investigation agrees). 480 is the corpus size, not the row
count, and the two reconcile when ticket 006 lands.

`forked_from_digest` carries the same `digest_check` the other digest columns
carry and a **partial** index -- forks are a small minority of rows for a long
time, and a full index over 480 mostly-NULL values pays for rows the query can
never match. It is a digest and not a `task_id` FK because diagnostics join
parent to fork by digest, and because an FK invites `ON DELETE` semantics that
would either cascade a fork away with its parent or make the parent
undeletable.

Revision ID: 007a1b2c3d4e
Revises: 009a1b2c3d4e
Create Date: 2026-08-17 22:00:00.000000+00:00

Chained onto 009 rather than onto the pre-wave head `e7a2c8b41f36`, which is
the one-line integrator edit the reserved-revision convention calls for. Both
tickets in this cluster were authored against `e7a2c8b41f36` so each was
runnable alone; they share one working tree, so leaving both there produces two
alembic heads and `test_exactly_one_alembic_head` goes red for everyone. The
convention's merge order for this wave is 009 -> 007 -> 017, and this is 007
taking its place in it. Nothing in this migration depends on 009's columns.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007a1b2c3d4e"
down_revision: str | None = "009a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Built explicitly rather than as a side effect of `add_column`: the type has
#: to exist before the column references it, and an implicit CREATE TYPE inside
#: `add_column` is not something `downgrade()` knows how to undo -- which is
#: precisely what `test_migration_round_trips` fails on.
_VISIBILITY = sa.Enum(
    "private",
    "shared",
    "collaborative",
    "rfq_submitted",
    "benchmark",
    "listed",
    name="task_visibility",
)


def upgrade() -> None:
    _VISIBILITY.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "tasks",
        sa.Column(
            "visibility",
            _VISIBILITY,
            nullable=False,
            server_default="private",
        ),
    )
    op.add_column("tasks", sa.Column("forked_from_digest", sa.Text(), nullable=True))
    op.create_check_constraint(
        "forked_from_digest_format",
        "tasks",
        "forked_from_digest IS NULL OR forked_from_digest ~ "
        "'^sha256:[a-f0-9]{64}$'",
    )

    op.create_index(op.f("ix_tasks_visibility"), "tasks", ["visibility"], unique=False)
    op.create_index(
        "ix_tasks_visibility_contributor_id",
        "tasks",
        ["visibility", "contributor_id"],
        unique=False,
    )
    op.create_index(
        "ix_tasks_forked_from_digest",
        "tasks",
        ["forked_from_digest"],
        unique=False,
        postgresql_where=sa.text("forked_from_digest IS NOT NULL"),
    )

    op.create_table(
        "task_shares",
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column(
            "can_edit", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column("granted_by", sa.Text(), nullable=False),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.task_id"],
            name=op.f("fk_task_shares_task_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_task_shares_user_id"),
            ondelete="CASCADE",
        ),
        # RESTRICT, not CASCADE: deleting the granting user must not silently
        # revoke access their collaborators still rely on.
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["users.user_id"],
            name=op.f("fk_task_shares_granted_by"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("task_id", "user_id", name=op.f("pk_task_shares")),
    )

    # The backfill. Explicit rather than default-driven, and guarded on
    # provenance so it stays correct on a database holding real drafts.
    op.execute(
        "UPDATE tasks SET visibility = 'benchmark' "
        "WHERE provenance = 'benchmark_reference';"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION tasks_visibility_guard()
        RETURNS TRIGGER AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                -- R25: the imported corpus is public and clonable by
                -- construction, so no ingest path has to remember to say so.
                IF NEW.provenance::TEXT = 'benchmark_reference' THEN
                    NEW.visibility := 'benchmark';
                END IF;
                -- SPEC 8.4g: a fork starts private whatever its parent was.
                -- Second, and therefore the winner: forking a public benchmark
                -- task must not publish the fork.
                IF NEW.forked_from_digest IS NOT NULL THEN
                    NEW.visibility := 'private';
                END IF;
                RETURN NEW;
            END IF;

            IF NEW.visibility IS NOT DISTINCT FROM OLD.visibility THEN
                RETURN NEW;
            END IF;

            -- Moving *into* one of the three curation-only values. Each is
            -- allowed only when the thing it records actually happened.
            IF NEW.visibility::TEXT = 'benchmark' THEN
                IF NEW.provenance::TEXT <> 'benchmark_reference'
                   AND NEW.state::TEXT <> 'accepted' THEN
                    RAISE EXCEPTION
                        'task % cannot be made % : that value records '
                        'curation or an accepted review, not a preference. '
                        'Promote it through the review pipeline, or import it '
                        'with provenance ''benchmark_reference''.',
                        NEW.task_id, NEW.visibility;
                END IF;
            ELSIF NEW.visibility::TEXT = 'listed' THEN
                IF NEW.state::TEXT <> 'accepted' THEN
                    RAISE EXCEPTION
                        'task % cannot be made % until its review is '
                        'accepted; it is currently %.',
                        NEW.task_id, NEW.visibility, NEW.state;
                END IF;
            ELSIF NEW.visibility::TEXT = 'rfq_submitted' THEN
                IF NOT EXISTS (
                    SELECT 1 FROM rfq_submissions WHERE task_id = NEW.task_id
                ) THEN
                    RAISE EXCEPTION
                        'task % cannot be made % without an rfq_submissions '
                        'row recording the submission it claims.',
                        NEW.task_id, NEW.visibility;
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_tasks_visibility
        BEFORE INSERT OR UPDATE ON tasks
        FOR EACH ROW EXECUTE FUNCTION tasks_visibility_guard();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_tasks_visibility ON tasks;")
    op.execute("DROP FUNCTION IF EXISTS tasks_visibility_guard();")
    op.drop_table("task_shares")
    op.drop_index(
        "ix_tasks_forked_from_digest",
        table_name="tasks",
        postgresql_where=sa.text("forked_from_digest IS NOT NULL"),
    )
    op.drop_index("ix_tasks_visibility_contributor_id", table_name="tasks")
    op.drop_index(op.f("ix_tasks_visibility"), table_name="tasks")
    # `op.f` marks the name as already-conventional. Without it the naming
    # convention is applied a second time and the DROP asks for
    # `ck_tasks_ck_tasks_forked_from_digest_format`, which exists nowhere.
    op.drop_constraint(
        op.f("ck_tasks_forked_from_digest_format"), "tasks", type_="check"
    )
    op.drop_column("tasks", "forked_from_digest")
    op.drop_column("tasks", "visibility")
    # Postgres does not drop a native enum when the column referencing it goes,
    # so an omission here leaves a type behind and the *next* upgrade fails with
    # "type already exists" -- days later, on someone else's machine.
    _VISIBILITY.drop(op.get_bind(), checkfirst=True)
