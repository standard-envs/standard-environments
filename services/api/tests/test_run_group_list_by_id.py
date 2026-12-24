"""`GET /run-groups` narrowed to named groups: the ids only narrow a reader's list, and
a withheld group asked for by id stays withheld from everyone but its submitter."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from test_run_group_skill_overlay_visibility import NOW, _group, _Result, _sample_read

from ge_api.db.tables import RunGroupSummary
from ge_api.routers import run_groups as group_routes
from ge_api.schemas import RunGroupChildRead, RunGroupProgressRead, RunGroupRead
from ge_api.services import run_group_summaries as summaries
from ge_api.services.run_group_visibility import withhold_trial_derived_data
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

SUBMITTER = Principal(user_id="owner-user", role=Role.CONTRIBUTOR)
OTHERS = [
    Principal(user_id="sharee-or-member", role=Role.CONTRIBUTOR),
    Principal(user_id="lab-user", role=Role.LAB),
    Principal(user_id="admin-user", role=Role.ADMIN),
]


async def _full_read(group: object) -> RunGroupRead:
    """The group's calculated read, with values a withheld row must not carry."""
    read = await _sample_read(group)
    return read.model_copy(
        update={
            "trial_data_visible": True,
            "cost_usd": 4.25,
            "elapsed_seconds": 90.0,
            "children": [
                RunGroupChildRead(
                    task_id=uuid4(),
                    task_name="acme/fix-login",
                    job_id=uuid4(),
                    current_job_id=uuid4(),
                    status=RunStatus.SUCCEEDED,
                    error=None,
                )
            ],
            "progress": RunGroupProgressRead(
                queued_count=0,
                running_count=0,
                terminal_count=1,
                succeeded_count=1,
                failed_count=0,
                cancelled_count=0,
            ),
        }
    )


def _stored(group, read: RunGroupRead) -> RunGroupSummary:
    """The shared row the summary pass stores for *group* from *read*."""
    summary, detail = summaries._parts(read)
    return RunGroupSummary(
        group_id=group.group_id,
        custom_benchmark_id=group.custom_benchmark_id,
        submitted_by=group.submitted_by,
        owner_only=group.owner_only,
        created_at=group.created_at,
        summary=summary,
        detail=detail,
        trial_data_visible=read.trial_data_visible,
        digest="sha256:" + "e" * 64,
        shape=summaries.SHAPE,
    )


async def _listed(monkeypatch, principal: Principal, can_read_trials: bool):
    """The one withheld group *principal* named, and the calculator the list called."""
    group = _group()
    full = await _full_read(group)
    stored = _stored(group, withhold_trial_derived_data(full))

    async def calculate(_session, groups, **_kwargs):
        """Answer in full for each group the list recalculates."""
        return [full for _ in groups]

    calculator = AsyncMock(side_effect=calculate)
    monkeypatch.setattr(summaries, "_run_group_reads", calculator)
    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=_Result([(group, stored, NOW, can_read_trials, 1)])
    )
    [item], _total = await summaries.list_run_groups(
        session,
        principal,
        dataset_id=None,
        custom_benchmark_id=group.custom_benchmark_id,
        group_ids=[group.group_id],
        limit=50,
        offset=0,
    )
    return item, calculator


@pytest.mark.parametrize("can_read_trials", [False, True])
@pytest.mark.parametrize("principal", OTHERS, ids=lambda reader: reader.user_id)
async def test_a_withheld_group_asked_for_by_id_stays_withheld_from_others(
    monkeypatch: pytest.MonkeyPatch, principal: Principal, can_read_trials: bool
) -> None:
    """Naming the group's id shows no value and recalculates nothing, even for a reader
    who could open every trial."""
    item, calculator = await _listed(monkeypatch, principal, can_read_trials)

    assert item.trial_data_visible is False
    assert item.cost_usd is None
    assert item.elapsed_seconds is None
    assert item.progress.succeeded_count is None
    assert item.progress.terminal_count is None
    assert item.children[0].status is None
    assert [call.args[1] for call in calculator.await_args_list] == [(), ()]


async def test_the_submitter_gets_their_withheld_group_in_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The submitter naming their own withheld group gets its calculated values."""
    item, _calculator = await _listed(monkeypatch, SUBMITTER, True)

    assert item.trial_data_visible is True
    assert item.cost_usd == 4.25
    assert item.progress.succeeded_count == 1
    assert item.children[0].status is RunStatus.SUCCEEDED


def _where(session: AsyncMock, call: int) -> str:
    """The conditions of the list's *call*-th statement, with its values bound in."""
    statement = session.scalar.await_args_list[call].args[0]
    compiled = statement.whereclause.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return str(compiled)


@pytest.mark.parametrize("principal", [SUBMITTER, *OTHERS], ids=lambda r: r.user_id)
async def test_ids_narrow_what_the_reader_may_list_and_replace_no_rule(
    principal: Principal,
) -> None:
    """The narrowed list keeps every condition of the plain one and adds the ids, in
    both its statements."""
    benchmark, wanted = uuid4(), uuid4()
    session = AsyncMock()
    session.execute = AsyncMock(return_value=_Result([]))
    session.scalar = AsyncMock(return_value=0)
    for group_ids in (None, [wanted]):
        await summaries.list_run_groups(
            session,
            principal,
            dataset_id=None,
            custom_benchmark_id=benchmark,
            group_ids=group_ids,
            limit=50,
            offset=0,
        )

    plain, narrowed = _where(session, 0), _where(session, 1)
    assert "run_groups.submitted_by" in plain
    assert narrowed.startswith(f"{plain} AND run_groups.group_id = ANY")
    assert str(wanted) in narrowed
    page = str(
        session.execute.await_args_list[1]
        .args[0]
        .whereclause.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert page == narrowed


async def test_the_route_passes_the_named_ids_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route hands each repeated `group_id` to the list, and none when absent."""
    listed = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(group_routes, "list_run_groups", listed)
    settings = type("Settings", (), {"max_page_size": 200})()
    wanted = [uuid4(), uuid4()]
    for group_id in (wanted, None):
        await group_routes.list_run_groups_route(
            SUBMITTER,
            AsyncMock(),
            settings,
            custom_benchmark_id=uuid4(),
            group_id=group_id,
            limit=50,
            offset=0,
        )

    assert [call.kwargs["group_ids"] for call in listed.await_args_list] == [
        wanted,
        None,
    ]
