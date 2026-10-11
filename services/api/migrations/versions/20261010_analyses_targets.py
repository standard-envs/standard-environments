"""Let an analysis target a round, a run group, or a chosen set of jobs."""

import sqlalchemy as sa
from alembic import op

revision = "e4b7c2a91d35"
down_revision = "3f1c9d2e7a40"
branch_labels = None
depends_on = None

#: Constraint suffixes the naming convention prefixed with the table's name.
_CHECKS = (
    "round_revision_positive",
    "file_count_positive",
    "unpacked_bytes_nonnegative",
    "producer_length",
    "model_length",
    "membership_digest_shape",
    "manifest_digest_format",
)


def _rename(old: str, new: str) -> None:
    """Rename `round_analyses` and every name derived from it to *new*'s prefix."""
    op.rename_table(old, new)
    names = [
        ("pk", ""),
        *(("ck", f"_{check}") for check in _CHECKS),
        ("fk", "_round_id"),
        ("fk", "_submitted_by"),
    ]
    for kind, suffix in names:
        op.execute(
            f"ALTER TABLE {new} RENAME CONSTRAINT "
            f"{kind}_{old}{suffix} TO {kind}_{new}{suffix}"
        )
    for index in ("round_created", "submitted_by"):
        op.execute(f"ALTER INDEX ix_{old}_{index} RENAME TO ix_{new}_{index}")


def upgrade() -> None:
    """Rename to `analyses`, add the target kind and run group, and `analysis_jobs`."""
    _rename("round_analyses", "analyses")
    op.add_column("analyses", sa.Column("target_kind", sa.Text(), nullable=True))
    op.execute("UPDATE analyses SET target_kind = 'round'")
    op.alter_column("analyses", "target_kind", nullable=False)
    op.add_column(
        "analyses",
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey(
                "run_groups.group_id",
                ondelete="CASCADE",
                name="fk_analyses_group_id",
            ),
            nullable=True,
        ),
    )
    op.alter_column("analyses", "round_id", nullable=True)
    op.alter_column("analyses", "round_revision", nullable=True)
    for name, condition in (
        ("target_kind_known", "target_kind IN ('round', 'run_group', 'jobs')"),
        ("round_target", "(target_kind = 'round') = (round_id IS NOT NULL)"),
        ("run_group_target", "(target_kind = 'run_group') = (group_id IS NOT NULL)"),
        ("round_revision_with_round", "(round_id IS NULL) = (round_revision IS NULL)"),
    ):
        op.create_check_constraint(op.f(f"ck_analyses_{name}"), "analyses", condition)
    op.create_index("ix_analyses_group_created", "analyses", ["group_id", "created_at"])
    op.create_table(
        "analysis_jobs",
        sa.Column(
            "analysis_id",
            sa.Uuid(),
            sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.create_index("ix_analysis_jobs_job", "analysis_jobs", ["job_id"])


def downgrade() -> None:
    """Drop the non-round analyses, then restore `round_analyses` as it was."""
    # Review (Devin, PR 814), shown edge-case: the old table has no column for a run
    # group or job target, so a rollback can only drop those rows; their report blobs
    # stay in CAS. A downgrade is a same-deploy rollback, before such rows pile up.
    op.drop_table("analysis_jobs")
    op.execute("DELETE FROM analyses WHERE target_kind <> 'round'")
    op.drop_index("ix_analyses_group_created", table_name="analyses")
    for name in (
        "target_kind_known",
        "round_target",
        "run_group_target",
        "round_revision_with_round",
    ):
        op.drop_constraint(op.f(f"ck_analyses_{name}"), "analyses", type_="check")
    op.drop_column("analyses", "group_id")
    op.drop_column("analyses", "target_kind")
    op.alter_column("analyses", "round_id", nullable=False)
    op.alter_column("analyses", "round_revision", nullable=False)
    _rename("analyses", "round_analyses")
