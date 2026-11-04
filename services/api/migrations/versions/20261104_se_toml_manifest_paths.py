"""se.toml: stored manifest paths move from the ge prefix to se, and each set keeps
its key."""

from alembic import op

revision = "f6363eb31e5e"
down_revision = "e36188757ba4"
branch_labels = None
depends_on = None

TABLES = ("repo_sources", "repo_imports", "repo_benchmarks")
#: A manifest name under one prefix: \1 keeps the slash before it, \2 the rest.
PATTERN = r"(^|/){old}((\.[^/]+)?\.toml)$"


def _rename(old: str, new: str) -> None:
    """Rewrite each table's manifest_path from the *old* prefix to the *new* one."""
    pattern = PATTERN.format(old=old)
    for table in TABLES:
        op.execute(
            f"UPDATE {table} SET manifest_path = "
            f"regexp_replace(manifest_path, '{pattern}', '\\1{new}\\2') "
            f"WHERE manifest_path ~ '{pattern}'"
        )
    op.alter_column("repo_sources", "manifest_path", server_default=f"{new}.toml")


def upgrade() -> None:
    """Key every stored set by its se.toml name; ge.toml files are still read."""
    _rename("ge", "se")


def downgrade() -> None:
    """Put the ge.toml names back, for code that reads only ge.toml."""
    _rename("se", "ge")
