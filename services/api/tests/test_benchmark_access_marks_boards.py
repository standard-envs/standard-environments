"""The STA-316 migration queues the families a benchmark's reader access opens or closes
outside a run, so the drain rewrites the totals of every board counting them."""

import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

from sqlalchemy.dialects import postgresql

from ge_api.services.task_access import public_benchmark
from ge_core.ports.identity import ADMIN_ROLES

MIGRATIONS = Path(__file__).parents[1] / "migrations/versions"

#: One `CREATE TRIGGER` of `queue_score_refresh()`: name, event, table, then its SQL,
#: columns and added-rows flag, quotes doubled as SQL writes them.
TRIGGER = re.compile(
    r"CREATE TRIGGER (\w+) AFTER (\w+) ON (\w+) REFERENCING .+ FOR EACH STATEMENT"
    r" EXECUTE FUNCTION queue_score_refresh\('((?:[^']|'')*)', '([^']*)', '(\w+)'\)"
)


def _migration(name: str) -> ModuleType:
    """Load the migration module *name* outside Alembic's runner."""
    spec = spec_from_file_location(name, MIGRATIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _executed(step: str) -> list[str]:
    """The SQL the STA-316 migration's *step* (upgrade or downgrade) executes."""
    module = _migration("20261202_benchmark_access_marks_boards")
    op = MagicMock()
    with patch.object(module, "op", op):
        getattr(module, step)()
    return [call.args[0] for call in op.execute.call_args_list]


def _triggers() -> dict[tuple[str, str], tuple[str, set[str], str]]:
    """Each (table, event) trigger the upgrade creates: its SQL, columns and flag."""
    found = {}
    for statement in _executed("upgrade"):
        if match := TRIGGER.fullmatch(statement):
            _, event, table, sql, columns, flag = match.groups()
            watched = {column.strip() for column in columns.split(",")}
            found[(table, event)] = (sql.replace("''", "'"), watched, flag)
    return found


def test_every_access_event_queues_its_families_for_the_drain() -> None:
    """A publish flip, a member change, a share revoke and a role change each queue,
    as added rows that wait for the drain rather than project in the request."""
    triggers = _triggers()

    assert set(triggers) == {
        ("custom_benchmarks", "UPDATE"),
        ("custom_benchmark_tasks", "INSERT"),
        ("custom_benchmark_tasks", "UPDATE"),
        ("custom_benchmark_tasks", "DELETE"),
        ("custom_benchmark_shares", "DELETE"),
        ("users", "UPDATE"),
    }
    assert {flag for _, _, flag in triggers.values()} == {"true"}
    revoke, _, _ = triggers[("custom_benchmark_shares", "DELETE")]
    assert "JOIN custom_benchmark_tasks m ON m.benchmark_id = c.benchmark_id" in revoke
    member, watched, _ = triggers[("custom_benchmark_tasks", "DELETE")]
    assert watched == {"benchmark_id", "task_id"}
    assert "b.visibility = 'public'" in member
    assert "custom_benchmark_shares" in member


def test_the_publish_flip_watches_every_column_public_benchmark_reads() -> None:
    """Unpublish, archive and deletion start close `public_member()` as a publish opens
    it, so the trigger compares each column `public_benchmark()` reads, both ways."""
    sql, watched, _ = _triggers()[("custom_benchmarks", "UPDATE")]
    compiled = str(public_benchmark().compile(dialect=postgresql.dialect()))
    read = set(re.findall(r"custom_benchmarks\.(\w+)", compiled))

    assert read and read <= watched
    for column in read:
        assert f"n.{column}" in sql and f"o.{column}" in sql
    assert "IS DISTINCT FROM" in sql


def test_the_role_flip_names_every_admin_role() -> None:
    """An account entering or leaving `ADMIN_ROLES` changes what its benchmarks read,
    so the frozen roles must match the ones `Principal.is_admin` names."""
    sql, watched, _ = _triggers()[("users", "UPDATE")]
    module = _migration("20261202_benchmark_access_marks_boards")

    assert set(module.ADMIN_ROLES) == {role.value for role in ADMIN_ROLES}
    assert watched == {"role"}
    for role in module.ADMIN_ROLES:
        assert f"'{role}'" in sql
    assert "JOIN run_group_tasks m ON m.group_id = g.group_id" in sql


def test_the_repair_drops_only_benchmark_totals() -> None:
    """Rows a past event left stale go, so the start pass stores each benchmark whole;
    dataset owners read no benchmark access and keep theirs."""
    [repair] = [s for s in _executed("upgrade") if "leaderboard_task_totals" in s]

    assert repair == (
        "DELETE FROM leaderboard_task_totals WHERE owner_kind = 'benchmark'"
    )


def test_downgrade_restores_the_publish_only_trigger() -> None:
    """The downgrade drops every new trigger and puts back the 20261126 publish one."""
    published = _migration("20261126_benchmark_publish_marks_boards").PUBLISHED
    executed = _executed("downgrade")

    dropped = {
        (match.group(2), match.group(1))
        for statement in executed
        if (match := re.fullmatch(r"DROP TRIGGER IF EXISTS (\w+) ON (\w+)", statement))
    }
    assert {table for table, _ in dropped} == {
        "custom_benchmarks",
        "custom_benchmark_tasks",
        "custom_benchmark_shares",
        "users",
    }
    [restored] = [s for s in executed if s.startswith("CREATE TRIGGER")]
    assert published.replace("'", "''") in restored
    assert restored.endswith("'visibility', 'true')")
