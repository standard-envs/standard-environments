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
#: Where a refinement keeps its import's manifest path, compared on apply.
SNAPSHOT_PATH = "'{prompt_snapshot,manifest_path}'"


def _rename(old: str, new: str) -> None:
    """Rewrite each stored manifest path, and each refinement's copy of one, from the
    *old* prefix to the *new* one."""
    pattern = PATTERN.format(old=old)

    def swapped(value: str) -> str:
        """SQL for *value* with its manifest prefix replaced."""
        return f"regexp_replace({value}, '{pattern}', '\\1{new}\\2')"

    # Review note (PR 1453): a ge/se alias pair on a source aborts this on one_per_set.
    # Production held none on 2026-11-04 (no se-named path in any table); only a
    # deliberate re-add before rollout makes one, the migration then fails whole, and
    # that duplicate link is removed by hand rather than merged here.
    for table in TABLES:
        op.execute(
            f"UPDATE {table} SET manifest_path = {swapped('manifest_path')} "
            f"WHERE manifest_path ~ '{pattern}'"
        )
    op.alter_column("repo_sources", "manifest_path", server_default=f"{new}.toml")
    target = f"target #>> {SNAPSHOT_PATH}"
    op.execute(
        f"UPDATE skill_refinements SET target = jsonb_set(target, {SNAPSHOT_PATH}, "
        f"to_jsonb({swapped(target)})) WHERE {target} ~ '{pattern}'"
    )
    item = f"item #>> {SNAPSHOT_PATH}"
    op.execute(
        "UPDATE skill_refinements SET feedback = ("
        f"SELECT jsonb_agg(CASE WHEN {item} ~ '{pattern}' THEN jsonb_set(item, "
        f"{SNAPSHOT_PATH}, to_jsonb({swapped(item)})) ELSE item END ORDER BY n) "
        "FROM jsonb_array_elements(feedback) WITH ORDINALITY AS e(item, n)) "
        "WHERE EXISTS (SELECT 1 FROM jsonb_array_elements(feedback) AS e(item) "
        f"WHERE {item} ~ '{pattern}')"
    )


def upgrade() -> None:
    """Key every stored set by its se.toml name; ge.toml files are still read."""
    _rename("ge", "se")


def downgrade() -> None:
    """Put the ge.toml names back, for code that reads only ge.toml."""
    _rename("se", "ge")
