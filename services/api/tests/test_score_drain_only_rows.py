"""Rows a reader-access trigger queues as drain-only wait for the background drain even
for one family; a process with no drain starter still projects them in its commit."""

import argparse
from collections import namedtuple
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from ge_api import cli
from ge_api.services import score_drain, score_projection
from ge_api.services.user_roles import RoleChangeRefused
from ge_core.ports.identity import Role

#: One `score_refresh_queue` row as `project_pending` reads it.
Row = namedtuple(
    "Row", "queue_id task_org task_name job_id queued_by_insert drain_only in_commit"
)


async def _project(rows: list[Row], *, starter: bool) -> tuple[MagicMock, AsyncMock]:
    """Run `project_pending` over *rows*; return the drain request and inline drain."""
    session = MagicMock(info={})
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    request, drain = MagicMock(), AsyncMock()
    with (
        patch.object(score_projection, "can_drain", lambda: starter),
        patch.object(score_projection, "request_score_drain", request),
        patch.object(score_projection, "drain", drain),
    ):
        await score_projection.project_pending(session)
    return request, drain


async def test_one_drain_only_family_waits_for_the_drain() -> None:
    """A revoke of a one-member benchmark asks for the drain and projects nothing in the
    request's commit, which holds the board-key lock."""
    request, drain = await _project(
        [Row(1, "org", "task", None, True, True, True)], starter=True
    )

    request.assert_called_once()
    drain.assert_not_awaited()


async def test_the_queue_read_selects_the_fields_routing_reads() -> None:
    """The mocked rows above carry `drain_only` and `in_commit`, and the drain reads
    `queued_at`; the real read must select all three, or reading them fails."""
    session = MagicMock(info={})
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(all=list))
    await score_projection.project_pending(session)

    [statement] = [c.args[0] for c in session.execute.await_args_list]
    assert {"drain_only", "in_commit", "queued_at"} <= set(
        statement.selected_columns.keys()
    )


async def test_drain_only_rows_project_inline_without_a_starter() -> None:
    """A process that names no drain starter, such as a migration or a script, projects
    in its commit, since nothing else would."""
    rows = [Row(1, "org", "task", None, True, True, True)]
    request, drain = await _project(rows, starter=False)

    request.assert_not_called()
    drain.assert_awaited_once()
    assert list(drain.await_args.args[1]) == rows


async def test_a_task_insert_row_still_projects_in_its_commit() -> None:
    """A one-family row that is not drain-only, such as a new task version's, keeps the
    in-commit projection the writer reads its scores from."""
    request, drain = await _project(
        [Row(1, "org", "task", None, True, False, True)], starter=True
    )

    request.assert_not_called()
    drain.assert_awaited_once()


async def test_an_older_ordinary_row_leaves_a_drain_only_commit_waiting() -> None:
    """A revoke whose family still has an older queued insert waits for the drain too:
    only the commit's own rows decide, since it holds the board-key lock."""
    request, drain = await _project(
        [
            Row(1, "org", "task", None, True, False, False),
            Row(2, "org", "task", None, True, True, True),
        ],
        starter=True,
    )

    request.assert_called_once()
    drain.assert_not_awaited()


async def test_an_older_removal_row_leaves_a_drain_only_commit_waiting() -> None:
    """A failed task-change row left from earlier does not make a revoke project in its
    commit; the drain takes it along with the revoke's family."""
    request, drain = await _project(
        [
            Row(1, "org", "task", None, False, False, False),
            Row(2, "org", "task", None, True, True, True),
        ],
        starter=True,
    )

    request.assert_called_once()
    drain.assert_not_awaited()


async def test_an_older_removal_row_leaves_a_bulk_commit_waiting() -> None:
    """The same holds for a bulk change: only rows the commit queued can veto the
    drain."""
    request, drain = await _project(
        [
            Row(1, "org", "a", None, False, False, False),
            Row(2, "org", "a", None, True, False, True),
            Row(3, "org", "b", None, True, False, True),
        ],
        starter=True,
    )

    request.assert_called_once()
    drain.assert_not_awaited()


async def test_a_bulk_commit_that_removes_still_projects_in_its_commit() -> None:
    """A bulk change whose own rows remove data still rebuilds at once."""
    request, drain = await _project(
        [
            Row(1, "org", "a", None, False, False, True),
            Row(2, "org", "b", None, True, False, True),
        ],
        starter=True,
    )

    request.assert_not_called()
    drain.assert_awaited_once()


async def _set_role_command(refuse: bool) -> tuple[int, list[tuple[str, bool]]]:
    """Run `ge users set-role` with mocked storage; return its exit code and each step
    with whether the process could ask for the drain at that step."""
    steps: list[tuple[str, bool]] = []

    async def set_role(*_: Any) -> Role:
        """Record the role write, or refuse it."""
        steps.append(("set_role", score_drain.can_drain()))
        if refuse:
            raise RoleChangeRefused("inactive")
        return Role.CONTRIBUTOR

    @asynccontextmanager
    async def scope() -> AsyncIterator[MagicMock]:
        """A session whose commit is recorded once the block succeeds."""
        yield MagicMock()
        steps.append(("commit", score_drain.can_drain()))

    async def drain_queued(_: Any) -> int:
        """Record the drain after the commit."""
        steps.append(("drain", score_drain.can_drain()))
        return 1

    with (
        patch.object(cli, "set_role", set_role),
        patch.object(cli, "session_scope", scope),
        patch.object(cli, "drain_queued", drain_queued),
        patch.object(cli, "get_sessionmaker", MagicMock()),
    ):
        code = await cli._run_users_set_role(
            argparse.Namespace(user_id="user-1", role="admin")
        )
    return code, steps


async def test_the_set_role_command_drains_its_rows_after_its_commit() -> None:
    """`ge users set-role` holds the board-key lock until it commits, so its rows wait
    for the commit and project after it, never under that lock."""
    code, steps = await _set_role_command(refuse=False)

    assert code == 0
    assert steps == [("set_role", True), ("commit", True), ("drain", False)]


async def test_a_refused_set_role_command_leaves_no_starter_behind() -> None:
    """A refused role change drains nothing and leaves the process without a starter."""
    code, steps = await _set_role_command(refuse=True)

    assert code == 2
    assert steps == [("set_role", True)]
    assert not score_drain.can_drain()


async def test_startup_queue_commit_leaves_drain_only_rows_for_family_drain() -> None:
    """A startup queue commit without a starter does not project its families inline."""
    rows = [Row(1, "org", "task", None, True, True, True)]
    session = MagicMock(info={"score_defer_startup": True})
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    drain = AsyncMock()
    with (
        patch.object(score_projection, "can_drain", lambda: False),
        patch.object(score_projection, "drain", drain),
    ):
        await score_projection.project_pending(session)
    drain.assert_not_awaited()
    assert "score_defer_startup" not in session.info


async def test_startup_deferral_does_not_defer_a_mixed_removal() -> None:
    """A startup transaction with its own removal still projects inline."""
    rows = [
        Row(1, "org", "a", None, True, True, True),
        Row(2, "org", "b", None, False, False, True),
    ]
    session = MagicMock(info={"score_defer_startup": True})
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    drain = AsyncMock()
    with (
        patch.object(score_projection, "can_drain", lambda: False),
        patch.object(score_projection, "drain", drain),
    ):
        await score_projection.project_pending(session)
    drain.assert_awaited_once_with(session, rows)


async def test_startup_deferral_does_not_defer_an_ordinary_writer() -> None:
    """An ordinary writer row still projects inline even with startup deferral."""
    rows = [Row(1, "org", "task", None, True, False, True)]
    session = MagicMock(info={"score_defer_startup": True})
    session.flush = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    drain = AsyncMock()
    with (
        patch.object(score_projection, "can_drain", lambda: False),
        patch.object(score_projection, "drain", drain),
    ):
        await score_projection.project_pending(session)
    drain.assert_awaited_once_with(session, rows)


async def test_late_external_job_stays_inline_without_a_starter() -> None:
    """A CLI without a drain starter must process even an unplanned external job."""
    from uuid import uuid4

    job = uuid4()
    rows = [
        Row(1, "org", "task", None, True, False, True),
        Row(2, "org", "task", job, True, False, False),
    ]
    with patch.object(score_projection, "unplanned_jobs", return_value={job}):
        request, drain = await _project(rows, starter=False)

    request.assert_not_called()
    assert list(drain.await_args.args[1]) == rows
