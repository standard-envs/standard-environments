"""What a shared organization's members may read and launch, as SQL predicates."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CustomBenchmark, Task, TaskShare
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.routers import custom_benchmarks, tasks
from ge_api.schemas import RunGroupSubmitRequest
from ge_api.services import (
    custom_benchmark_keys,
    round_completion,
    run_groups,
    run_list_rows,
)
from ge_api.services.benchmark_access import (
    benchmark_access,
    launch_access,
    may_launch,
)
from ge_api.services.organization_access import own_organizations
from ge_api.services.task_access import runnable_to, shared_task, visible_to
from ge_api.services.user_permissions import permission_sql
from ge_core.ports.identity import Principal, Role

MEMBER = Principal(user_id="member-1", role=Role.CONTRIBUTOR)

#: The organizations that open anything to `MEMBER`: shared ones it is in now.
OWN = (
    "(SELECT organization_members.organization_id FROM organization_members "
    "WHERE organization_members.user_id = 'member-1' "
    "AND (EXISTS (SELECT * FROM organizations "
    "WHERE organizations.organization_id = organization_members.organization_id "
    "AND organizations.kind = 'shared')))"
)
MEMBER_TASK = (
    "tasks.organization_id IS NOT NULL AND "
    f"tasks.organization_id IN {OWN} "
    f"AND tasks.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
)
MEMBER_BENCHMARK = (
    f"custom_benchmarks.organization_id IN {OWN} "
    "AND custom_benchmarks.archived_at IS NULL "
    "AND custom_benchmarks.deletion_started_at IS NULL"
)


def _compile(clause: Any) -> str:
    """Compile a SQLAlchemy expression with PostgreSQL literal binds."""
    compiled = clause.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.LAB])
@pytest.mark.parametrize("access", [visible_to, runnable_to])
def test_a_member_reads_and_runs_the_organizations_approved_tasks(
    access: Any, role: Role
) -> None:
    """Reading and running open a shared organization's task by its own row, and never
    one awaiting security review."""
    clause = access(Principal(user_id="member-1", role=role))

    assert MEMBER_TASK in [_compile(part) for part in clause.clauses]


def test_membership_opens_no_task_to_a_visitor_or_for_editing() -> None:
    """A visitor belongs to no organization, and editing needs an Edit share."""
    assert "organization" not in _compile(visible_to(None))
    assert "organization" not in _compile(shared_task(MEMBER, edit=True))


def test_a_member_reads_and_launches_the_organizations_live_benchmarks() -> None:
    """Reading and launching open a live benchmark of the member's own shared
    organization; editing does not."""
    read = [_compile(part) for part in benchmark_access(MEMBER).clauses]
    launch = [_compile(part) for part in launch_access(MEMBER).clauses]

    assert MEMBER_BENCHMARK in read
    assert MEMBER_BENCHMARK in launch
    assert "organization" not in _compile(benchmark_access(MEMBER, edit=True))


@pytest.mark.parametrize(
    ("visibility", "can_edit", "member", "granted"),
    [
        ("private", False, True, True),
        ("private", True, False, True),
        ("public", False, False, True),
        ("private", False, False, False),
    ],
)
def test_one_loaded_benchmark_launches_for_editors_members_and_publication(
    visibility: str, can_edit: bool, member: bool, granted: bool
) -> None:
    """Any one of Edit access, membership or publication grants the launch."""
    held = CustomBenchmark(visibility=visibility)

    assert may_launch(held, can_edit=can_edit, member=member) is granted


def test_own_organizations_follow_a_viewer_named_by_a_column() -> None:
    """Stored facts name the viewer by a column, which the lookup must not select."""
    clause = sa.select(Task.task_id).where(
        Task.organization_id.in_(own_organizations(TaskShare.user_id)),
        TaskShare.task_id == Task.task_id,
    )

    held = _compile(clause)
    assert "FROM organization_members WHERE" in held
    assert "organization_members.user_id = task_shares.user_id" in held


def test_an_account_holds_a_key_for_each_shared_organization_it_is_in() -> None:
    """Joining or leaving rewrites shared membership keys for operators too."""
    keys = " ".join(permission_sql()[0].split())

    assert (
        "END || ARRAY(SELECT 'org_member:' || m.organization_id "
        "FROM organization_members m "
        "JOIN organizations o ON o.organization_id = m.organization_id "
        "WHERE m.user_id = u.user_id AND o.kind = 'shared' ORDER BY 1) "
        "END FROM users u WHERE u.user_id = target"
    ) in keys
    assert keys.count("org_member:") == 1
    joins = next(
        " ".join(statement.split())
        for statement in permission_sql()
        if statement.startswith("CREATE FUNCTION user_permissions_organization_members")
    )
    assert (
        "CROSS JOIN LATERAL (SELECT r.user_id FROM organizations o "
        "WHERE o.organization_id = r.organization_id AND o.kind = 'shared')"
    ) in joins
    for event in ("insert", "delete", "update"):
        assert any(
            f"CREATE TRIGGER user_permissions_{event} AFTER {event.upper()} "
            "ON organization_members" in " ".join(statement.split())
            for statement in permission_sql()
        )


def test_a_live_benchmark_carries_its_shared_organizations_key() -> None:
    """The stored key says what `member_benchmark` does: shared and live."""
    rows = " ".join(custom_benchmark_keys.custom_benchmark_key_sql()[0].split())

    assert (
        "UNION SELECT 'org_member:' || o.organization_id FROM organizations o "
        "WHERE o.organization_id = b.organization_id AND o.kind = 'shared' "
        "AND b.archived_at IS NULL AND b.deletion_started_at IS NULL ) held(key)"
    ) in rows


def test_a_members_run_is_scoped_to_the_organizations_live_benchmark() -> None:
    """The run's scope key names both ids, so it matches no key an account holds and
    opens nothing, and only a live benchmark of a shared organization gives it."""
    keys = _compile(run_list_rows._keys([UUID(int=1)]))
    (member,) = [part for part in keys.split(" UNION ALL ") if "cb:org_member:" in part]
    assert (
        "'cb:org_member:' || CAST(custom_benchmarks.organization_id AS TEXT) || ':' "
        "|| CAST(custom_benchmarks.benchmark_id AS TEXT)" in member
    )
    assert (
        "(EXISTS (SELECT * FROM organizations WHERE organizations.organization_id = "
        "custom_benchmarks.organization_id AND organizations.kind = 'shared'))"
    ) in member
    assert "custom_benchmarks.archived_at IS NULL" in member
    assert "custom_benchmarks.deletion_started_at IS NULL" in member


#: Work already open to everyone, which the organization's lists leave out.
PUBLIC_TASK = [
    "(tasks.visibility NOT IN ('benchmark', 'public_fork'))",
    "NOT (tasks.visibility = 'listed' AND tasks.state = 'accepted')",
]


async def test_the_organization_task_list_is_other_members_private_work() -> None:
    """The list and its total hold tasks another member made in a shared organization
    the caller is in, none of them already open to everyone."""
    session = AsyncMock()
    session.scalar.return_value = 0
    session.scalars.return_value = iter([])

    await tasks.list_tasks(
        MEMBER, session, SimpleNamespace(max_page_size=500), organization=True
    )

    counted = session.scalar.await_args.args[0]
    listed = session.scalars.await_args.args[0]
    assert _compile(counted.whereclause) == _compile(listed.whereclause)
    clauses = [_compile(part) for part in _flat(listed.whereclause)]
    assert f"tasks.organization_id IN {OWN}" in clauses
    assert "tasks.contributor_id != 'member-1'" in clauses
    assert set(PUBLIC_TASK) < set(clauses)
    assert any(part.startswith("(tasks.task_id NOT IN") for part in clauses)


async def test_the_task_list_adds_no_organization_filter_unasked() -> None:
    """Every other task list keeps the rows it had."""
    session = AsyncMock()
    session.scalar.return_value = 0
    session.scalars.return_value = iter([])

    await tasks.list_tasks(MEMBER, session, SimpleNamespace(max_page_size=500))

    clauses = [
        _compile(p) for p in _flat(session.scalars.await_args.args[0].whereclause)
    ]
    assert f"tasks.organization_id IN {OWN}" not in clauses
    assert "tasks.contributor_id != 'member-1'" not in clauses


async def test_the_organization_benchmark_list_is_other_members_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list holds live private benchmarks another member made in a shared
    organization the caller is in."""
    read = AsyncMock(return_value=([], 0))
    monkeypatch.setattr("ge_api.services.custom_benchmarks._benchmark_page", read)

    await custom_benchmarks.list_custom_benchmarks(
        MEMBER, AsyncMock(), SimpleNamespace(max_page_size=500), organization=True
    )

    where = [_compile(part) for part in _flat(sa.and_(*read.await_args.args[2]))]
    assert [part for part in where if part not in MEMBER_BENCHMARK] == [
        "custom_benchmarks.owner_id != 'member-1'",
        "custom_benchmarks.visibility = 'private'",
    ]
    assert " AND ".join(where[:3]) == MEMBER_BENCHMARK


@pytest.mark.parametrize("other", ["shared", "public"])
async def test_a_benchmark_list_takes_one_audience(other: str) -> None:
    """The organization's list is refused beside another audience's."""
    with pytest.raises(HTTPException) as error:
        await custom_benchmarks.list_custom_benchmarks(
            MEMBER,
            AsyncMock(),
            SimpleNamespace(max_page_size=500),
            organization=True,
            **{other: True},
        )

    assert error.value.status_code == 422


def _flat(clause: Any) -> list[Any]:
    """The conditions *clause* requires, with nested ANDs opened."""
    if getattr(clause, "operator", None) is sa.sql.operators.and_:
        return [part for nested in clause.clauses for part in _flat(nested)]
    return [clause]


@pytest.mark.parametrize(
    ("readable", "refusal"),
    [
        (
            True,
            "old-task is no longer in this benchmark, so the round cannot be filled",
        ),
        (False, "this round has a task you cannot open, so you cannot fill it"),
        (
            None,
            "{key} is no longer in this benchmark, so the round cannot be filled",
        ),
    ],
)
async def test_a_round_names_no_task_hidden_from_the_member(
    readable: bool | None, refusal: str
) -> None:
    """A round missing a task the member cannot read is refused without naming it; one
    gone from the benchmark is still named, by its id once deleted."""
    ran, old = (
        SimpleNamespace(task_id=uuid4(), org="org", name=name, version=1)
        for name in ("ran-task", "old-task")
    )
    keyed: list[str] = []

    async def execute(statement: Any) -> Any:
        """The benchmark's members the member reads, or the round's own tasks."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if "JOIN custom_benchmark_tasks" in sql:
            return SimpleNamespace(all=lambda: [(ran, ran.name)])
        keyed.append(sql)
        tasks = [(ran, True)] if readable is None else [(ran, True), (old, readable)]
        return SimpleNamespace(all=lambda: tasks)

    row = SimpleNamespace(
        completed_rounds=0,
        evidence=[SimpleNamespace(round_number=1, task_key=str(ran.task_id))],
    )
    session: Any = SimpleNamespace(
        execute=execute, scalars=AsyncMock(return_value=[ran, old])
    )
    page: Any = SimpleNamespace(
        scored_rows=[row],
        task_keys=[str(ran.task_id), str(old.task_id)],
        ignore_task_versions=False,
    )

    with pytest.raises(round_completion.RoundCompletionRefused) as refused:
        await round_completion._row_gap(
            session,
            page,
            lambda _row: True,
            1,
            round_completion.TaskSource(custom_benchmark_id=uuid4()),
            principal=MEMBER,
            admitted=None,
            task_range=None,
            row_key="",
            missing_limit=50,
            missing_offset=0,
        )

    assert str(refused.value) == refusal.format(key=old.task_id)
    assert ["organization_members" in sql for sql in keyed] == [True]


@pytest.mark.parametrize(
    ("any_version", "readable", "offered"),
    [(False, False, False), (True, False, True), (False, True, True)],
    ids=["hidden, exact versions", "hidden, any version", "replaced"],
)
async def test_another_version_fills_a_hidden_tasks_slot_only_where_any_counts(
    monkeypatch: pytest.MonkeyPatch, any_version: bool, readable: bool, offered: bool
) -> None:
    """A board of exact versions never counts another version for a task hidden from
    the member; an any-version board does, and a replaced task offers its newer one."""
    ran, scored, other = (
        SimpleNamespace(task_id=uuid4(), org="org", name=name, version=version)
        for name, version in (("ran", 1), ("task", 1), ("task", 2))
    )

    async def execute(statement: Any) -> Any:
        """The benchmark's members the member reads, or the round's own tasks."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        members = [(ran, ran.name), (other, other.name)]
        rows = [(ran, True), (scored, readable)]
        found = members if "JOIN custom_benchmark_tasks" in sql else rows
        return SimpleNamespace(all=lambda: found)

    evidence = SimpleNamespace(
        round_number=1,
        task_key=str(ran.task_id),
        task_version=1,
        trial_id=uuid4(),
        group_id=None,
        configuration_id="c",
        score=1.0,
    )
    page: Any = SimpleNamespace(
        scored_rows=[
            SimpleNamespace(
                completed_rounds=0,
                evidence=[evidence],
                competitor_kind="single",
                team=None,
            )
        ],
        task_keys=[str(ran.task_id), str(scored.task_id)],
        ignore_task_versions=any_version,
    )
    trials = SimpleNamespace(
        document={"harness": "h", "model_name": "m"},
        digest="d",
        judges=(),
        credential_sources=(),
        contributors=[],
        latest=None,
    )
    for name, stub in (
        ("_round_trials", AsyncMock(return_value=trials)),
        ("observed_efforts", AsyncMock(return_value={})),
        ("progress_configuration", lambda *_, **__: None),
        ("DatasetLeaderboardProgressRead", SimpleNamespace),
    ):
        monkeypatch.setattr(round_completion, name, stub)
    session: Any = SimpleNamespace(execute=execute)
    gap = round_completion._row_gap(
        session,
        page,
        lambda _row: True,
        1,
        round_completion.TaskSource(custom_benchmark_id=uuid4()),
        principal=MEMBER,
        admitted=None,
        task_range=None,
        row_key="",
        missing_limit=50,
        missing_offset=0,
    )

    if offered:
        missing = (await gap).progress.missing_tasks
        assert [task.task_id for task in missing] == [other.task_id]
    else:
        with pytest.raises(
            round_completion.RoundCompletionRefused, match="a task you cannot open"
        ):
            await gap


def _where(table: Any, clause: Any) -> str:
    """The clause as it compiles inside a query of *table*."""
    return _compile(sa.select(table).where(clause)).split(" WHERE ", 1)[1]


def _launch_session(
    monkeypatch: pytest.MonkeyPatch, runnable: Sequence[bool], opened: Sequence[int]
) -> tuple[Any, list[UUID]]:
    """A session over a benchmark whose tasks run as *runnable* says, and their ids; a
    member who launches by no other right opens those at *opened*."""
    rows = [
        SimpleNamespace(task_id=uuid4(), digest=f"d{i}") for i in range(len(runnable))
    ]
    ids = [row.task_id for row in rows]
    records = [(i, *each) for i, each in enumerate(zip(rows, runnable, strict=True))]
    monkeypatch.setattr(run_groups, "load_launchable", AsyncMock())
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: records)),
        scalars=AsyncMock(return_value=[ids[i] for i in opened]),
    )
    return session, ids


def _whole_run(benchmark_id: UUID) -> RunGroupSubmitRequest:
    """A launch over every task of the benchmark."""
    return RunGroupSubmitRequest.model_validate(
        {
            "custom_benchmark_id": str(benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": "whole",
            "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
        }
    )


async def test_a_members_whole_run_launches_the_tasks_they_can_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One hidden from them is left out, and still counts in the benchmark's size and
    snapshot, so the run never passes for the whole benchmark."""
    session, ids = _launch_session(monkeypatch, [True, False, True], opened=[0, 2])
    body = _whole_run(uuid4())

    found = await run_groups.select_tasks(session, MEMBER, body)

    assert [row.task.task_id for row in found.tasks] == [ids[0], ids[2]]
    assert found.total_task_count == 3
    assert [task for task, _ in found.benchmark_snapshot or ()] == [str(i) for i in ids]
    asked = _compile(session.scalars.await_args.args[0])
    assert f"custom_benchmarks.benchmark_id = '{body.custom_benchmark_id}'" in asked
    assert MEMBER_BENCHMARK in asked
    edits = _where(CustomBenchmark, benchmark_access(MEMBER, edit=True))
    assert f" AND NOT ({edits}) AND " in asked
    assert " AND NOT (custom_benchmarks.visibility = 'public' AND " in asked
    assert asked.endswith(f" AND ({_where(Task, visible_to(MEMBER))})")


@pytest.mark.parametrize(
    "opened",
    [pytest.param([], id="not-only-a-member"), pytest.param([0, 1], id="open")],
)
async def test_a_whole_run_is_refused_over_a_task_its_caller_cannot_run(
    monkeypatch: pytest.MonkeyPatch, opened: list[int]
) -> None:
    """An owner or editor launches all or nothing, and so does a member who can open a
    task but not run it."""
    session, _ = _launch_session(monkeypatch, [True, False], opened)

    with pytest.raises(run_groups.RunGroupRefused, match="not runnable"):
        await run_groups.select_tasks(session, MEMBER, _whole_run(uuid4()))


async def test_a_whole_run_of_runnable_tasks_asks_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A launch that is refused nothing makes no membership read."""
    session, ids = _launch_session(monkeypatch, [True, True], opened=[0])

    found = await run_groups.select_tasks(session, MEMBER, _whole_run(uuid4()))

    assert [row.task.task_id for row in found.tasks] == ids
    session.scalars.assert_not_awaited()
