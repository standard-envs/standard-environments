"""The members' key migration installs the service's SQL and takes it out again."""

import re
from pathlib import Path
from runpy import run_path
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest

from ge_api.services.behind_fork_state import behind_fork_sql
from ge_api.services.custom_benchmark_keys import custom_benchmark_key_sql
from ge_api.services.member_fork_invalidation import member_fork_sql
from ge_api.services.task_keys import task_key_sql, task_run_key_sql
from ge_api.services.user_permissions import permission_sql

_VERSIONS = Path(__file__).parents[1] / "migrations/versions"
_OPERATORS = "20261223_operator_org_member_keys.py"


def _executed(
    direction: str,
    monkeypatch: pytest.MonkeyPatch,
    filename: str = "20261208_member_access_keys.py",
) -> list[str]:
    """Every statement the migration runs in *direction*, in order."""
    migration = run_path(str(_VERSIONS / filename))
    operations = Mock()
    monkeypatch.setitem(migration[direction].__globals__, "op", operations)
    migration[direction]()
    return [call.args[0] for call in operations.execute.call_args_list]


def _older(name: str, constant: str) -> str:
    """The function an earlier migration installed, as a replacement."""
    migration: dict[str, Any] = run_path(str(_VERSIONS / name))
    return migration[constant].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


def test_the_upgrade_installs_the_service_sql_then_rewrites_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Install the service functions and the account rule the next revision restores
    before rewriting shared organizations' rows."""
    executed = _executed("upgrade", monkeypatch)
    functions = (
        task_key_sql()[0].replace("        OR t.visibility = 'public_fork'\n", ""),
        task_run_key_sql()[0],
        custom_benchmark_key_sql()[0],
    )
    triggers = [
        statement
        for group in (permission_sql()[1:], behind_fork_sql(), member_fork_sql())
        for statement in group
        if "organization_members()" in statement
    ]
    assert len(triggers) == 12
    assert executed[:12] == triggers
    assert executed[15:18] == [
        sql.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
        for sql in functions
    ]
    assert "o.kind = 'shared' ORDER BY 1) END END" in " ".join(executed[18].split())
    refreshes = executed[19:]
    assert [sql.split("(")[0] for sql in refreshes] == [
        "SELECT refresh_task_keys",
        "SELECT refresh_task_run_keys",
        "SELECT refresh_custom_benchmark_keys",
        "SELECT refresh_user_permissions",
    ]
    assert all("o.kind = 'shared'" in sql for sql in refreshes)


def test_operator_migration_replaces_the_function_before_refreshing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both directions refresh shared operators under the newly installed rule."""
    installed, refresh = _executed("upgrade", monkeypatch, _OPERATORS)
    restored, undo_refresh = _executed("downgrade", monkeypatch, _OPERATORS)
    assert installed == permission_sql()[0].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )
    assert restored == _executed("upgrade", monkeypatch)[18]
    assert undo_refresh == refresh
    assert " ".join(refresh.split()) == (
        "SELECT refresh_user_permissions(ARRAY( SELECT u.user_id FROM users u "
        "WHERE u.role IN ('admin', 'dev') AND EXISTS ( "
        "SELECT 1 FROM organization_members m "
        "JOIN organizations o ON o.organization_id = m.organization_id "
        "WHERE m.user_id = u.user_id AND o.kind = 'shared')))"
    )


def test_the_downgrade_puts_the_earlier_functions_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each trigger is dropped before its function, and each key function is the one
    an earlier migration installed, before the keys are rewritten."""
    executed = _executed("downgrade", monkeypatch)
    events = ("insert", "delete", "update")
    expected = [
        f"DROP TRIGGER IF EXISTS score_refresh_{event} ON organization_members"
        for event in events
    ]
    for prefix in ("user_permissions", "behind_fork_asks", "member_fork"):
        expected += [
            f"DROP TRIGGER {prefix}_{event} ON organization_members" for event in events
        ]
        expected.append(f"DROP FUNCTION {prefix}_organization_members()")
    assert executed[:15] == expected
    counts = "20261204_custom_member_counts.py"
    header = "20261130_custom_benchmark_header_zero.py"
    assert executed[15:19] == [
        _older("20261129_task_keys.py", "ROWS"),
        _older(counts, "ROWS"),
        _older(header, "KEY_ROWS"),
        _older(counts, "KEYS"),
    ]
    assert len(executed) == 23


def test_a_membership_change_queues_its_holders_boards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Joining or leaving queues, for the drain alone, the account's own boards and the
    run counts that another member's version of a task changes."""
    written = re.compile(
        r"CREATE TRIGGER score_refresh_(\w+) AFTER (\w+) ON organization_members"
        r" REFERENCING (.+) FOR EACH STATEMENT EXECUTE FUNCTION"
        r" queue_score_refresh\('(.+)', '([^']*)', 'true', 'true'\)"
    )
    found = [
        match.groups()
        for sql in _executed("upgrade", monkeypatch)[12:15]
        if (match := written.fullmatch(sql))
    ]
    old, new = "OLD TABLE AS old_score_rows", "NEW TABLE AS new_score_rows"
    assert [each[:3] for each in found] == [
        ("insert", "INSERT", new),
        ("delete", "DELETE", old),
        ("update", "UPDATE", f"{old} {new}"),
    ]
    [(families, columns)] = {each[3:] for each in found}
    assert columns == "organization_id, user_id"
    for rule in (
        "JOIN organizations o ON o.organization_id = c.organization_id"
        " AND o.kind = ''shared''",
        "JOIN custom_benchmarks b ON b.owner_id = c.user_id",
        "JOIN run_groups g ON g.custom_benchmark_id = b.benchmark_id",
        "JOIN run_group_tasks m ON m.group_id = g.group_id",
        "JOIN tasks v ON v.org = t.org AND v.name = t.name"
        " AND v.organization_id = c.organization_id"
        " AND v.contributor_id IS DISTINCT FROM c.user_id",
        " UNION SELECT v.org, v.name, NULL::uuid FROM changed c",
        "JOIN tasks v ON v.organization_id = c.organization_id",
        "JOIN job_submissions p ON p.job_id IN"
        " (j.retry_of_job_id, j.source_agent_job_id, s.job_id)"
        " AND p.task_id IS DISTINCT FROM v.task_id",
        "JOIN custom_benchmarks b ON b.benchmark_id = g.custom_benchmark_id"
        " AND (b.owner_id = c.user_id OR b.visibility = ''public''"
        " OR EXISTS (SELECT 1 FROM custom_benchmark_shares x"
        " WHERE x.benchmark_id = b.benchmark_id AND x.user_id = c.user_id))",
    ):
        assert rule in families


def test_fork_publication_installs_read_keys_after_the_enum_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade the read keys and restore their previous definition on downgrade."""
    migration = run_path(str(_VERSIONS / "20261221_public_fork.py"))
    operations = MagicMock()
    monkeypatch.setitem(migration["upgrade"].__globals__, "op", operations)
    migration["upgrade"]()
    executed = [call.args[0] for call in operations.execute.call_args_list]
    assert (
        executed[0]
        == "ALTER TYPE task_visibility ADD VALUE IF NOT EXISTS 'public_fork'"
    )
    assert executed[1] == task_key_sql()[0].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )
    assert "OR t.visibility = 'public_fork'" in executed[1]
    assert "public_fork" not in task_run_key_sql()[0]
    assert operations.create_check_constraint.call_args.kwargs["postgresql_not_valid"]
    assert (
        executed[-1]
        == "ALTER TABLE tasks VALIDATE CONSTRAINT ck_tasks_public_fork_lineage"
    )
    migration["downgrade"]()
    assert operations.execute.call_args.args[0] == _executed("upgrade", monkeypatch)[15]


@pytest.mark.parametrize("copies", [0, 2])
def test_fork_publication_requires_one_returned_fork_anchor(copies: int) -> None:
    """A missing or duplicated clause must stop the migration before any DDL."""
    previous = _older("20261208_member_access_keys.py", "TASK_KEYS")
    anchor = "        OR EXISTS (SELECT 1 FROM task_run_returns x"
    changed = previous.replace(anchor, anchor * copies)
    with (
        patch("runpy.run_path", return_value={"TASK_KEYS": changed}),
        pytest.raises(RuntimeError, match="task_run_returns"),
    ):
        run_path(str(_VERSIONS / "20261221_public_fork.py"))
