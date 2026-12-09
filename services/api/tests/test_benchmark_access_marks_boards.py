"""The STA-316 migration queues the families a benchmark's reader access opens or closes
outside a run, so the drain rewrites the totals of every board counting them."""

import ast
import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.services.task_access import public_benchmark
from ge_core.ports.identity import ADMIN_ROLES
from scripts.repo_scans import scanned_files

MIGRATIONS = Path(__file__).parents[1] / "migrations/versions"
REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "services/api/src/ge_api"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/src/ge_api/**/*.py",)

#: The follow path: each of these can repoint benchmark members in its caller's
#: transaction, which then holds the locks the repoint takes.
FOLLOW_PATH = {"repoint_members", "_follow", "follow_pushed_version"}

#: One `CREATE TRIGGER` of `queue_score_refresh()`: name, event, table, then its SQL,
#: columns and optional flags, quotes doubled as SQL writes them.
TRIGGER = re.compile(
    r"CREATE TRIGGER (\w+) AFTER (\w+) ON (\w+) REFERENCING .+ FOR EACH STATEMENT"
    r" EXECUTE FUNCTION queue_score_refresh\('((?:[^']|'')*)', '([^']*)'"
    r"((?:, '\w+')*)\)"
)


def _migration(name: str) -> ModuleType:
    """Load the migration module *name* outside Alembic's runner."""
    spec = spec_from_file_location(name, MIGRATIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(step: str) -> MagicMock:
    """The mocked `op` after the STA-316 migration's *step* (upgrade or downgrade)."""
    module = _migration("20261202_benchmark_access_marks_boards")
    # Review finding (run the trigger SQL on PostgreSQL) does not hold: Tests rule 5
    # keeps databases out of tests (STA-107). PR #3296 records each event fired on a
    # migrated ge_test database at head and after the downgrade.
    op = MagicMock()
    with patch.object(module, "op", op):
        getattr(module, step)()
    return op


def _executed(step: str) -> list[str]:
    """The SQL the STA-316 migration's *step* (upgrade or downgrade) executes."""
    return [call.args[0] for call in _run(step).execute.call_args_list]


def _parsed(
    statements: list[str],
) -> dict[tuple[str, str], tuple[str, set[str], tuple]]:
    """Each (table, event) trigger in *statements*: its SQL, columns and flags."""
    found = {}
    for statement in statements:
        if match := TRIGGER.fullmatch(statement):
            _, event, table, sql, columns, flags = match.groups()
            watched = {column.strip() for column in columns.split(",")}
            parsed = tuple(re.findall(r"'(\w+)'", flags))
            found[(table, event)] = (sql.replace("''", "'"), watched, parsed)
    return found


def _triggers() -> dict[tuple[str, str], tuple[str, set[str], tuple]]:
    """Each (table, event) trigger the upgrade creates: its SQL, columns and flags."""
    return _parsed(_executed("upgrade"))


def test_every_access_event_queues_its_families_for_the_drain() -> None:
    """A publish flip, a member change, a share grant or revoke and a role change each
    queue added, drain-only rows, so none projects in the request changing access."""
    triggers = _triggers()

    assert set(triggers) == {
        ("custom_benchmarks", "UPDATE"),
        ("custom_benchmark_tasks", "INSERT"),
        ("custom_benchmark_tasks", "UPDATE"),
        ("custom_benchmark_tasks", "DELETE"),
        ("custom_benchmark_shares", "INSERT"),
        ("custom_benchmark_shares", "DELETE"),
        ("users", "UPDATE"),
    }
    assert {flags for _, _, flags in triggers.values()} == {("true", "true")}
    for event in ("INSERT", "DELETE"):
        share, watched, _ = triggers[("custom_benchmark_shares", event)]
        assert watched == {"benchmark_id"}
        assert (
            "JOIN custom_benchmark_tasks m ON m.benchmark_id = c.benchmark_id" in share
        )
        assert "JOIN tasks t ON t.task_id = m.task_id" in share
    for event in ("INSERT", "UPDATE", "DELETE"):
        member, watched, _ = triggers[("custom_benchmark_tasks", event)]
        assert watched == {"benchmark_id", "task_id"}
        assert "JOIN tasks t ON t.task_id = c.task_id" in member
        assert "b.visibility = 'public'" in member
        assert "WHERE s.benchmark_id = c.benchmark_id" in member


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
    roles = ", ".join(f"'{role}'" for role in module.ADMIN_ROLES)
    # A demotion must queue too: the old row's admin status against the new row's.
    assert (
        f"(n.role::text IN ({roles})) IS DISTINCT FROM (o.role::text IN ({roles}))"
        in sql
    )
    assert "JOIN run_group_tasks m ON m.group_id = g.group_id" in sql


def test_the_upgrade_queues_every_benchmark_family_once_for_the_drain() -> None:
    """Access changes before this revision queued nothing, so the upgrade queues each
    family a custom benchmark holds or one of its groups names, once and drain-only."""
    queued = [
        statement
        for statement in _executed("upgrade")
        if statement.startswith("INSERT INTO score_refresh_queue")
    ]

    assert queued == [
        "INSERT INTO score_refresh_queue(task_org, task_name, queued_by_insert,"
        " drain_only) SELECT DISTINCT t.org, t.name, true, true FROM tasks t"
        " WHERE t.task_id IN (SELECT m.task_id FROM custom_benchmark_tasks m"
        " UNION SELECT r.task_id FROM run_group_tasks r"
        " JOIN run_groups g ON g.group_id = r.group_id"
        " WHERE g.custom_benchmark_id IS NOT NULL)"
    ]


async def test_a_repoint_moves_members_before_queued_scores_project() -> None:
    """The member rows lock first, and the member trigger's row must be projected with
    the rest before the marks and campaigns locks, or its commit asks families after."""
    from ge_api.services import custom_benchmarks

    session = MagicMock()
    session.execute = AsyncMock()
    moved = MagicMock(benchmark_id=uuid4())
    session.scalars = AsyncMock(
        side_effect=[MagicMock(all=lambda: [moved]), [], []],
    )
    before_projection: list[str] = []
    order: list[str] = []

    async def project(*_args, **_kwargs):
        """Record what the repoint executed before it projected."""
        order.append("projection")
        before_projection.extend(str(c.args[0]) for c in session.execute.call_args_list)
        return set(), set()

    members = AsyncMock(side_effect=lambda *_, **__: order.append("members"))
    marks = AsyncMock(side_effect=lambda *_: order.append("marks"))
    campaigns = AsyncMock(side_effect=lambda *_: order.append("campaigns"))
    old, new = MagicMock(task_id=uuid4()), MagicMock(task_id=uuid4())
    with (
        patch("ge_api.services.canonical_task_counts.lock_task_writes", members),
        patch("ge_api.services.score_projection.project_before_locks", project),
        patch.object(custom_benchmarks, "_mark_member_boards_batch", marks),
        patch("ge_api.services.campaign_cells.follow_queued_jobs", campaigns),
        patch("ge_api.services.campaign_cells.follow_new_versions", AsyncMock()),
        patch("ge_api.services.comparison_verdicts.follow_comparisons", AsyncMock()),
        patch("ge_api.services.live_changes.notify_comparison_definition", AsyncMock()),
    ):
        await custom_benchmarks.repoint_members(session, MagicMock(), old, new)

    assert any(s.startswith("UPDATE custom_benchmark_tasks") for s in before_projection)
    members.assert_awaited_once_with(
        session, keys=[new.task_id], task_ids=[old.task_id]
    )
    assert order == ["members", "projection", "marks", "campaigns"]


def _callers() -> dict[str, set[tuple[str, str]]]:
    """Each of `FOLLOW_PATH` to its (file, function) callers under ge_api. Only a file
    whose text names one is parsed, which keeps this under a second."""
    named = re.compile(rf"\b({'|'.join(sorted(FOLLOW_PATH))})\b".encode())
    found: dict[str, set[tuple[str, str]]] = {name: set() for name in FOLLOW_PATH}
    for path in scanned_files(REPO, SCANS, untracked=True):
        source = path.read_bytes()
        if not named.search(source):
            continue
        for func in ast.walk(ast.parse(source)):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(func):
                if isinstance(call, ast.Call):
                    called = getattr(call.func, "id", getattr(call.func, "attr", None))
                    if called in FOLLOW_PATH:
                        found[called].add((str(path.relative_to(SOURCE)), func.name))
    return found


def test_every_path_that_repoints_members_enters_a_sealed_boundary() -> None:
    """A new caller of the follow path fails here until its lock order is checked."""
    callers = _callers()

    # Review finding (pin `save_private_version` and `apply_prepared_update` callers
    # too) does not hold: STA-367 pins these three. Those two enter `repoint_members`,
    # which projects before its own locks, and `lock_order.reach` raises for a caller
    # that already began a later stage.
    assert callers["repoint_members"] == {
        ("services/private_versions.py", "_follow"),
        ("services/fork_updates.py", "apply_prepared_update"),
    }
    assert callers["_follow"] == {
        ("services/private_versions.py", "follow_pushed_version"),
        ("services/private_versions.py", "save_private_version"),
    }
    assert callers["follow_pushed_version"] == {
        ("routers/bundles.py", "ingest"),
        ("services/repo_imports.py", "index_folder"),
        ("services/upload_sessions.py", "_finalize"),
    }


def test_the_queue_function_records_the_drain_only_argument() -> None:
    """Every access trigger's fourth argument reaches the row, and any other trigger,
    passing none, queues rows the request still projects."""
    op = _run("upgrade")
    module = _migration("20261202_benchmark_access_marks_boards")

    [column] = [call.args[1] for call in op.add_column.call_args_list]
    assert (column.name, column.nullable) == ("drain_only", False)
    [function] = [
        s
        for s in _executed("upgrade")
        if "CREATE OR REPLACE FUNCTION queue_score_refresh" in s
    ]
    assert function == module.DRAIN_ONLY_QUEUE
    assert "queued_by_insert, drain_only)" in function
    assert "COALESCE(TG_ARGV[3]::boolean, false)" in function


def test_a_hard_delete_queues_a_shared_benchmarks_members_first() -> None:
    """The FK cascade takes the shares and members, so a row trigger queues them before
    the benchmark row goes, when it was shared or public and live."""
    executed = _executed("upgrade")

    [function] = [s for s in executed if "CREATE FUNCTION queue_deleted_benchmark" in s]
    assert "custom_benchmark_shares s" in function
    assert "OLD.visibility = 'public' AND OLD.archived_at IS NULL" in function
    assert "true, true FROM custom_benchmark_tasks m" in function
    assert (
        "CREATE TRIGGER score_refresh_delete BEFORE DELETE ON custom_benchmarks"
        " FOR EACH ROW EXECUTE FUNCTION queue_deleted_benchmark()"
    ) in executed


def test_downgrade_restores_the_20261126_triggers_and_function() -> None:
    """The downgrade drops every new trigger, puts back the publish and grant triggers
    without the new argument, restores the function, then drops the column."""
    publish = _migration("20261126_benchmark_publish_marks_boards")
    op = _run("downgrade")
    executed = [call.args[0] for call in op.execute.call_args_list]

    dropped = {
        (match.group(2), match.group(1))
        for statement in executed
        if (match := re.fullmatch(r"DROP TRIGGER IF EXISTS (\w+) ON (\w+)", statement))
    }
    assert dropped == {
        ("custom_benchmarks", "score_refresh_update"),
        ("custom_benchmarks", "score_refresh_delete"),
        ("custom_benchmark_tasks", "score_refresh_insert"),
        ("custom_benchmark_tasks", "score_refresh_update"),
        ("custom_benchmark_tasks", "score_refresh_delete"),
        ("custom_benchmark_shares", "score_refresh_insert"),
        ("custom_benchmark_shares", "score_refresh_delete"),
        ("users", "score_refresh_update"),
    }
    restored = _parsed(executed)
    assert set(restored) == {
        ("custom_benchmarks", "UPDATE"),
        ("custom_benchmark_shares", "INSERT"),
    }
    sql, _, flags = restored[("custom_benchmarks", "UPDATE")]
    assert (sql, flags) == (publish.PUBLISHED, ("true",))
    assert restored[("custom_benchmark_shares", "INSERT")][2] == ()
    assert executed[-1] == publish.ADDED
    op.drop_column.assert_called_once_with("score_refresh_queue", "drain_only")
