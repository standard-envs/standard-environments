"""Eval sets: a repository holds one per `ge.toml`, each imported and linked apart."""

import sqlalchemy as sa
from alembic import op

revision = "5e7a1c2d9b40"
down_revision = "b38ca917f052"
branch_labels = None
depends_on = None

RELATIVE = (
    "char_length(manifest_path) BETWEEN 1 AND 255 AND manifest_path !~ '(^/|\\.\\.)'"
)


def upgrade() -> None:
    """Key imports and links by set; every row starts unnamed, since a source's path may
    have moved since its imports, and the next sets read names it by its folders."""
    for table in ("repo_imports", "repo_benchmarks"):
        op.add_column(table, sa.Column("manifest_path", sa.Text(), nullable=True))
        op.create_check_constraint(
            op.f(f"ck_{table}_manifest_path_relative"), table, RELATIVE
        )
    op.drop_index("one_running_import_per_source", table_name="repo_imports")
    op.create_index(
        "one_running_import_per_set",
        "repo_imports",
        ["source_id", "manifest_path"],
        unique=True,
        postgresql_where=sa.text("state = 'running'"),
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint("uq_repo_benchmarks_source_id", "repo_benchmarks", "unique")
    op.create_unique_constraint(
        "one_per_set",
        "repo_benchmarks",
        ["source_id", "manifest_path"],
        postgresql_nulls_not_distinct=True,
    )


def downgrade() -> None:
    """Back to one set per repository; refused while a repository links several."""
    op.drop_constraint("one_per_set", "repo_benchmarks", "unique")
    op.create_unique_constraint(
        "uq_repo_benchmarks_source_id", "repo_benchmarks", ["source_id"]
    )
    op.drop_index("one_running_import_per_set", table_name="repo_imports")
    op.create_index(
        "one_running_import_per_source",
        "repo_imports",
        ["source_id"],
        unique=True,
        postgresql_where=sa.text("state = 'running'"),
    )
    for table in ("repo_imports", "repo_benchmarks"):
        op.drop_constraint(op.f(f"ck_{table}_manifest_path_relative"), table, "check")
        op.drop_column(table, "manifest_path")
