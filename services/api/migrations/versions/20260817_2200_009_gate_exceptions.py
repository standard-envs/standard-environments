"""void is not zero: record exceptions and harness failures in the validity gate

SPEC 3.4, 5.3a, 8.4b, ruling R9. The spike measured the gate as three numbers,
not two -- oracle 1.000, nop 0.000, **Exceptions 0** -- and the third is the one
that decides whether the other two mean anything. A trial that threw produced no
reward file at all (Harbor raises `RewardFileNotFoundError`), so it is *void, not
failed*. Today the table cannot say that: `nop_reward` and `oracle_reward` are
nullable floats and nothing else, so "the nop run crashed" and "the nop run has
not been executed" are both NULL, and the moment a number is written "the oracle
scored 0.0" and "the oracle voided" are the same row forever.

Four columns close it.

`nop_exceptions` and `oracle_exceptions` are the counts, nullable because NULL
("the runner has not said") and 0 ("it ran and threw nothing") are different
facts and the ingest path legitimately knows neither.

`gate_error` is the harness-level failure that produced no trial at all, and it
is an **enum rather than free text**. The repo's precedent for an
under-determined vocabulary is free text, and that precedent is right when the
column is read by a human. This one is not: SPEC 8.4d requires void trials to be
excluded from metrics, which means counted, and "how many tasks voided, on
what?" has to survive someone rewording an exception message. Every label is a
failure mode the spec already observed or named (5.3a, 8.4b, 8.4d) plus one
honest catch-all; `gate_error_detail` carries the message the code cannot, and a
CHECK stops detail being written without a code, which is how free text would
otherwise creep back in through the side door.

`passed` is dropped and recreated rather than altered, because Postgres cannot
`ALTER` a generated expression. On 294 rows that is instant. It reads more
destructive in a diff than it is: the column's *definition* changes, no data
moves, and every existing row recomputes to the same `false` it already held --
all 294 have `nop_reward IS NULL`, which fails the first conjunct with or without
this change. Column ordering in `\\d` changes, which is the only visible effect.

Revision ID: 009a1b2c3d4e
Revises: e7a2c8b41f36
Create Date: 2026-08-17 22:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "009a1b2c3d4e"
down_revision: str | None = "e7a2c8b41f36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Kept in step with `ge_core.models.task.GateError` by
#: `test_gate_error_labels_match_ge_core`, which reads the labels back out of
#: `pg_enum`. A migration is a historical record and must not import a model
#: that will keep changing, so the labels are spelled out -- and then asserted.
_GATE_ERROR_LABELS = (
    "reward_file_missing",
    "image_unresolvable",
    "verifier_failed",
    "artifact_missing",
    "judge_unavailable",
    "timeout",
    "container_crashed",
    "credentials_failed",
    "harness_error",
)

#: Created explicitly, then referenced with `create_type=False` on the column --
#: without that flag `add_column` emits a second CREATE TYPE in the same
#: transaction and the migration fails on a type it just made itself.
_GATE_ERROR = sa.Enum(*_GATE_ERROR_LABELS, name="gate_error")
_GATE_ERROR_COLUMN = postgresql.ENUM(
    *_GATE_ERROR_LABELS, name="gate_error", create_type=False
)

#: The expression before this migration, restored verbatim on downgrade.
_PASSED_BEFORE = (
    "COALESCE(nop_reward = 0.0, false) "
    "AND COALESCE(oracle_reward = 1.0, false) "
    "AND canary_present AND schema_valid AND quality_check_passed"
)

#: The expression after. Conjunct-for-conjunct identical to
#: `ge_core.models.task.gate_passed`; `alembic check` cannot police that, since
#: it warns "Computed default on validity_gate_results.passed cannot be
#: modified" and moves on, so `test_generated_passed_matches_ge_core` does.
_PASSED_AFTER = (
    "gate_error IS NULL "
    "AND COALESCE(nop_exceptions, 0) = 0 "
    "AND COALESCE(oracle_exceptions, 0) = 0 "
    "AND " + _PASSED_BEFORE
)


def _recreate_passed(expression: str) -> None:
    """Swap the generated column for one with a different expression."""
    op.drop_column("validity_gate_results", "passed")
    op.add_column(
        "validity_gate_results",
        sa.Column(
            "passed",
            sa.Boolean(),
            sa.Computed(expression, persisted=True),
            nullable=False,
        ),
    )


def upgrade() -> None:
    _GATE_ERROR.create(op.get_bind(), checkfirst=True)

    op.add_column(
        "validity_gate_results",
        sa.Column("nop_exceptions", sa.Integer(), nullable=True),
    )
    op.add_column(
        "validity_gate_results",
        sa.Column("oracle_exceptions", sa.Integer(), nullable=True),
    )
    op.add_column(
        "validity_gate_results",
        sa.Column("gate_error", _GATE_ERROR_COLUMN, nullable=True),
    )
    op.add_column(
        "validity_gate_results",
        sa.Column("gate_error_detail", sa.Text(), nullable=True),
    )

    op.create_check_constraint(
        "nop_exceptions_non_negative",
        "validity_gate_results",
        "nop_exceptions >= 0",
    )
    op.create_check_constraint(
        "oracle_exceptions_non_negative",
        "validity_gate_results",
        "oracle_exceptions >= 0",
    )
    op.create_check_constraint(
        "gate_error_detail_requires_code",
        "validity_gate_results",
        "gate_error IS NOT NULL OR gate_error_detail IS NULL",
    )

    # No backfill. Every existing row has `checked_at IS NULL` -- the gate has
    # never run against any of them -- so NULL exception counts are the true
    # answer, and writing 0 would have 294 rows claim a trial that never
    # happened threw nothing.
    _recreate_passed(_PASSED_AFTER)


def downgrade() -> None:
    # `passed` first: it depends on `gate_error` and both exception columns, so
    # dropping them underneath it would fail.
    _recreate_passed(_PASSED_BEFORE)

    # `op.f()` marks these as final names. Without it alembic re-applies
    # `ck_%(table_name)s_%(constraint_name)s` to a string that already carries
    # the prefix, producing `ck_validity_gate_results_ck_validity_gate_...`,
    # truncating it to fit Postgres's 63-character identifier limit, and failing
    # on a constraint that does not exist -- inside `test_migration_round_trips`,
    # which is exactly where a downgrade bug should surface.
    for constraint in (
        "ck_validity_gate_results_gate_error_detail_requires_code",
        "ck_validity_gate_results_oracle_exceptions_non_negative",
        "ck_validity_gate_results_nop_exceptions_non_negative",
    ):
        op.drop_constraint(op.f(constraint), "validity_gate_results", type_="check")

    op.drop_column("validity_gate_results", "gate_error_detail")
    op.drop_column("validity_gate_results", "gate_error")
    op.drop_column("validity_gate_results", "oracle_exceptions")
    op.drop_column("validity_gate_results", "nop_exceptions")

    # Postgres does not drop a native enum type when the column that caused its
    # creation goes; `test_migration_round_trips` asserts zero leftover types,
    # and this is the line that satisfies it.
    _GATE_ERROR.drop(op.get_bind(), checkfirst=True)
