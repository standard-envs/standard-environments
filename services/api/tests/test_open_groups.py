"""The one check behind a run group's history, detail and verdicts, and the workbench
links beside them: whose answer it is, and what it does when it has nothing to go on."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import passes
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComparisonVerdict, JobSubmission, RunGroup
from ge_api.services import run_group_retries, run_group_summaries
from ge_api.services.comparison_verdict_reads import _readable
from ge_api.services.run_group_visibility import (
    BoundViewer,
    _open_groups_query,
    open_groups,
    viewer_statement,
)
from ge_api.services.visibility import _targets_query, workbench_targets
from ge_core.ports.identity import Principal, Role

pytestmark = pytest.mark.usefixtures("unpinned")

READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)
#: Each kept statement, by its builder and the shape flags it is asked for with.
KEPT: list[tuple[Callable[..., sa.Select[Any]], tuple[bool, ...]]] = [
    (_open_groups_query, (False,)),
    (_open_groups_query, (True,)),
    (_targets_query, (True, True)),
    (_targets_query, (True, False)),
    (_targets_query, (False, True)),
]


def _session(*, groups: list[Any] | None = None) -> Any:
    """A session that opens *groups* and holds no task or job."""
    return SimpleNamespace(
        scalars=AsyncMock(return_value=groups or []),
        scalar=AsyncMock(return_value=0),
        execute=AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[]))),
        get=AsyncMock(),
    )


def _flat(statement: sa.ClauseElement) -> str:
    """The statement as PostgreSQL gets it, on one line, its parameters by name."""
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


async def _ask(read: str, reader: Principal, ids: list[UUID]) -> tuple[Any, Any]:
    """The statement and values one read sends for *reader* and *ids*."""
    session = _session()
    if read == "groups":
        await open_groups(session, ids, reader)
        return cast(Any, session.scalars.await_args.args)
    tasks = set(ids) if read != "jobs" else set()
    jobs = set(ids) if read != "tasks" else set()
    await workbench_targets(session, reader, tasks, jobs)
    return cast(Any, session.execute.await_args.args)


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
@pytest.mark.parametrize("read", ["groups", "tasks and jobs", "tasks", "jobs"])
async def test_two_readers_send_one_statement_with_their_own_values(
    read: str, role: Role
) -> None:
    """The kept statement names no reader, group, task or job, and nothing of the first
    reader's call reaches the second's."""
    asked = {name: [uuid4(), uuid4()] for name in ("first-reader", "second-reader")}
    sent = [
        await _ask(read, Principal(user_id=name, role=role), ids)
        for name, ids in asked.items()
    ]

    assert sent[0][0] is sent[1][0]
    held = sent[0][0].compile(dialect=postgresql.dialect()).params
    carried = {
        str(one)
        for value in held.values()
        for one in (value if isinstance(value, (list, tuple)) else [value])
    }
    for (name, ids), (_statement, values) in zip(asked.items(), sent, strict=True):
        assert values["viewer_id"] == name
        bound = [value for key, value in values.items() if key in held]
        assert sorted(ids) in bound
        assert {held[key] for key in values if key in held} == {None}
        assert not carried & {name, *map(str, ids)}


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(("build", "shape"), KEPT)
def test_a_kept_statement_is_the_one_built_for_each_role(
    build: Callable[..., sa.Select[Any]], shape: tuple[bool, ...], role: Role
) -> None:
    """Every role reads the SQL built for it alone, so no rule tells two roles of one
    kind apart unseen."""
    reader = Principal(user_id="reader", role=role)

    def rendered(
        statement: sa.Select[Any] | sa.CompoundSelect[Any],
    ) -> tuple[str, list[Any]]:
        """The SQL with its parameters by place, and what each place holds."""
        compiled = statement.compile(dialect=postgresql.dialect())
        names = re.findall(r"%\((\w+)\)s", str(compiled))
        values = {**compiled.params, "viewer_id": reader.user_id}
        return re.sub(r"%\(\w+\)s", "?", str(compiled)), [values[n] for n in names]

    kept = viewer_statement(build, BoundViewer(is_admin=reader.is_admin), *shape)
    assert rendered(kept) == rendered(build(reader, *shape))


def test_only_a_reader_who_is_no_operator_is_asked_for_a_share() -> None:
    """An operator's check reads no share, and everyone else's works sharing out for the
    asked groups' own jobs alone."""
    operator, reader = (
        _flat(_open_groups_query(BoundViewer(is_admin=admin)))
        for admin in (True, False)
    )

    assert "open_shared_jobs" not in operator
    assert "custom_benchmark_shares" not in operator
    assert "custom_benchmark_shares" in reader
    asked = "IN (SELECT open_group_jobs.job_id FROM open_group_jobs)"
    shared = reader.split("open_shared_jobs AS MATERIALIZED", 1)[1]
    assert (
        f"WHERE run_group_jobs.job_id {asked} "
        "UNION SELECT run_group_attempt_executions.job_id"
    ) in shared
    assert f"AND run_group_attempt_executions.job_id {asked}) AS" in shared
    named = "open_group_jobs AS (SELECT trials.job_id AS job_id FROM open_group_trials "
    assert named in reader


def test_a_workbench_link_passes_its_task_rule_and_a_run_its_own_too() -> None:
    """Only the asked tasks and runs are linked: each by the task rule, and a run also
    by the rule its own page opens by."""
    sql = _flat(_targets_query(BoundViewer(is_admin=False), True, True))
    task_rule = "(tasks.contributor_id = %(viewer_id)s OR "

    assert (f"WHERE tasks.task_id = ANY (%(task_ids)s::UUID[]) AND {task_rule}") in sql
    asked, runs = sql.split(
        "WHERE job_submissions.job_id = ANY (%(job_ids)s::UUID[]) AND ", 1
    )
    assert asked.endswith("JOIN tasks ON tasks.task_id = job_submissions.task_id ")
    assert runs.startswith(task_rule)
    assert ") AND (job_submissions.submitted_by = %(viewer_id)s OR " in runs


async def test_no_ids_asked_opens_nothing() -> None:
    """An empty list is bound as an empty list, never left out as "any group", and no
    workbench link is asked for when a page names no task or job."""
    session = _session()

    assert await open_groups(session, [], READER) == []
    statement, values = session.scalars.await_args.args
    assert values["group_ids"] == []
    assert "run_groups.group_id = ANY (%(group_ids)s" in _flat(statement)

    links = await workbench_targets(session, READER, set(), set())
    assert (links.tasks, links.jobs) == ([], {})
    session.execute.assert_not_awaited()


async def test_a_verdict_on_a_group_the_check_leaves_out_is_not_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id with no answer, unknown or refused, hides every row of its family; the
    other measure, whose groups all came back, stays."""
    base, edit, unknown = (RunGroup(group_id=uuid4()) for _ in range(3))

    def row(measure: str, group: RunGroup) -> Any:
        """One verdict of *group* against the baseline."""
        return SimpleNamespace(
            comparison_id=UUID(int=1),
            measure=measure,
            group_id=group.group_id,
            baseline_group_id=base.group_id,
        )

    async def everyone(_session: Any, groups: Any, _principal: Any) -> set[UUID]:
        """Every group the check hands on is one this reader may see."""
        return {group.group_id for group in groups}

    monkeypatch.setattr(
        "ge_api.services.comparison_verdict_reads.evidence_readable_group_ids",
        everyone,
    )
    rows = [row("reward", edit), row("cost_usd", edit), row("cost_usd", unknown)]

    session = _session(groups=[base, edit])
    shown = await _readable(session, READER, rows)

    assert shown == {(UUID(int=1), "reward")}
    statement, values = session.scalars.await_args.args
    assert statement is viewer_statement(
        _open_groups_query, BoundViewer(is_admin=False), True
    )
    assert values["viewer_id"] == READER.user_id


@pytest.mark.parametrize("opened", [True, False])
@pytest.mark.parametrize("submitter", ["reader", "someone-else"])
async def test_history_is_empty_for_a_reader_the_check_refuses(
    monkeypatch: pytest.MonkeyPatch, submitter: str, opened: bool
) -> None:
    """A refused reader gets no row and no count; the submitter is never asked about."""
    group = RunGroup(group_id=uuid4(), submitted_by=submitter)
    session = _session(groups=[group] if opened else [])
    session.get.return_value = group
    session.scalar.return_value = 7
    monkeypatch.setattr(
        run_group_retries, "can_see_run_group", AsyncMock(return_value=True)
    )

    found = await run_group_retries.list_run_group_attempt_execution_history(
        session, group.group_id, READER, limit=50, cursor=None
    )

    own = submitter == READER.user_id
    assert found == ((), 7 if own or opened else 0, None)
    asked = [call.args[1] for call in session.scalars.await_args_list]
    assert asked == (
        [] if own else [{"viewer_id": "reader", "group_ids": [group.group_id]}]
    )


@pytest.mark.parametrize("opened", [True, False])
@pytest.mark.parametrize("submitter", ["reader", "someone-else"])
async def test_detail_reads_its_values_by_the_same_check(
    monkeypatch: pytest.MonkeyPatch, submitter: str, opened: bool
) -> None:
    """The stored row is handed on with the check's answer for this one reader, and the
    submitter's own is always a yes."""
    group = RunGroup(group_id=uuid4(), submitted_by=submitter)
    now = datetime.now(UTC)
    session = _session(groups=[group] if opened else [])
    session.execute.return_value.all.return_value = [(group, None, now)]
    reads = AsyncMock(return_value=["read"])
    monkeypatch.setattr(run_group_summaries, "_reads", reads)
    monkeypatch.setattr(
        run_group_summaries,
        "evidence_readable_group_ids",
        AsyncMock(return_value={group.group_id}),
    )

    await run_group_summaries.read_stored_run_group(session, group.group_id, READER)

    own = submitter == READER.user_id
    assert reads.await_args is not None
    assert reads.await_args.args[1] == [(group, None, now, own or opened)]
    assert session.scalars.await_count == (0 if own else 1)


async def test_stored_verdict_requires_original_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending retry can leave the stored measure based on a now-deleted score."""
    base, edit, sibling = [
        RunGroup(group_id=uuid4(), submitted_by="other") for _ in range(3)
    ]
    live = JobSubmission(job_id=uuid4())
    removed = JobSubmission(
        job_id=uuid4(), purged_at=datetime(2026, 12, 23, tzinfo=UTC)
    )
    cid = uuid4()
    rows = [
        ComparisonVerdict(
            comparison_id=cid,
            measure="reward",
            group_id=group.group_id,
            baseline_group_id=base.group_id,
        )
        for group in (edit, sibling)
    ]

    def opened(statement: Any, values: Any) -> list[RunGroup]:
        """Apply the purge exclusion to two readable siblings, one missing a score."""

        def purged(element: Any, **kw: Any) -> Any:
            """Evaluate the purge test on the affected group's two jobs."""
            if isinstance(element, sa.Exists):
                query = element.element.element
                if query._having_criteria:
                    aggregate = query._having_criteria[0]
                    (predicate,) = aggregate.clauses
                    check = sa.select(JobSubmission).where(predicate)
                    return sa.literal(
                        all(passes(job, check) for job in (live, removed))
                    )
                return sa.literal(any(passes(job, query) for job in (live, removed)))
            return None

        gate = statement.params(values).whereclause.clauses[-1]
        check = sa.sql.visitors.replacement_traverse(gate, {}, purged)
        return [base, edit] + (
            [sibling] if passes(sibling, sa.select(RunGroup).where(check)) else []
        )

    async def granted(_session: Any, groups: Any, _principal: Any) -> set[UUID]:
        """This benchmark is shared with the reader."""
        return {group.group_id for group in groups}

    monkeypatch.setattr(
        "ge_api.services.comparison_verdict_reads.evidence_readable_group_ids", granted
    )
    session = _session()
    session.scalars.side_effect = opened
    assert await _readable(session, READER, rows) == set()
    ids = [base.group_id, edit.group_id, sibling.group_id]
    assert await open_groups(session, ids, READER) == [base, edit, sibling]
    removed.purged_at = None
    assert await _readable(session, READER, rows) == {(cid, "reward")}
