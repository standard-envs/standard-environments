"""Snapshot flow: target resolution, regrade roots, job reads and the wiring."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import BaseModel
from row_shape_support import DIGEST, is_stored_digest, scored_criterion, scored_reward
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    REPLACE_GRADING,
    CompletedRound,
    JobSubmission,
    Task,
    Trial,
    TrialMetricProjection,
)
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.schemas import JudgeSelectorsRead, RunGroupAttemptExecutionRead
from ge_api.services import observability
from ge_api.services.evaluation_config import UnrecordedReason
from ge_api.services.run_groups import RunGroupNotFound
from ge_api.services.trace_metrics import (
    EXTRACTOR_VERSION,
    compact_trajectory,
    source_revision,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
TOO_BIG = "Comparison exceeds the snapshot size limit"
STARTED = datetime(2026, 12, 1, 9, tzinfo=UTC)
FINISHED = datetime(2026, 12, 1, 10, tzinfo=UTC)


class _Group(BaseModel):
    """A stand-in run-group read: the target resolver only dumps it to JSON."""

    name: str


def _sql(statement: Any) -> str:
    """A statement compiled for PostgreSQL, values inline, on one line."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _session() -> AsyncMock:
    """A mocked async session; each test scripts the reads it expects."""
    return AsyncMock(spec=AsyncSession)


def _round_session(row: CompletedRound) -> AsyncMock:
    """A mocked session whose `get` finds *row* only under its own primary key."""
    session = _session()
    session.get.side_effect = lambda _model, key: row if key == row.round_id else None
    return session


def _attempt(job_id: UUID, task_id: UUID) -> RunGroupAttemptExecutionRead:
    """One lineage row, shaped as the attempt history read returns it."""
    return RunGroupAttemptExecutionRead(
        slot_id=uuid4(),
        task_id=task_id,
        task_ordinal=0,
        target_ordinal=0,
        sample_ordinal=0,
        attempt_number=1,
        job_id=job_id,
        job_task_id=task_id,
        predecessor_job_id=None,
        status=RunStatus.SUCCEEDED,
        reason_code=None,
        failure_reason=None,
        operator_retry_reason=None,
        next_attempt_at=None,
        automatic_retry_decision=None,
        automatic_retry_error=None,
        automatic_retry_evaluated_at=None,
        automatic_retry_state="not_applicable",
        is_current=True,
    )


def _job(**fields: Any) -> JobSubmission:
    """A job as ingest stores it, submitted by `OWNER`."""
    return JobSubmission(
        **{
            "job_id": uuid4(),
            "status": RunStatus.SUCCEEDED,
            "environment": "docker",
            "submitted_by": OWNER.user_id,
            "started_at": STARTED,
            "finished_at": FINISHED,
            "failure_reason": None,
            "retry_of_trial_id": None,
            "source_agent_job_id": None,
            "grading_purpose": REPLACE_GRADING,
            **fields,
        }
    )


def _trial(**fields: Any) -> Trial:
    """A trial as ingest stores it, owned by `OWNER`."""
    return Trial(
        **{
            "trial_id": uuid4(),
            "job_id": uuid4(),
            "trial_name": "task__abc",
            "trial_uri": "file:///jobs/task__abc",
            "task_id": None,
            "task_name": "task",
            "agent_name": "codex",
            "model_name": "gpt-6",
            "credential_source": CredentialSource.UNKNOWN,
            "submitted_by": OWNER.user_id,
            "owner_only": False,
            "finished_at": FINISHED,
            "harbor_payload": {"agent_result": {"n_output_tokens": 3}},
            "evaluation_config_digest": None,
            "evaluation_config_unrecorded": UnrecordedReason.NO_MODEL_INFO,
            **fields,
        }
    )


async def _resolve(session: AsyncMock, kind: str, target: Any) -> Any:
    """Resolve a target for `OWNER` through the production resolver."""
    return await observability._resolve_target(session, OWNER, kind, target)


async def test_a_member_set_rides_beside_its_added_gradings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extra grading trials do not refuse a set whose members are all visible."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 3)
    first, second, grading = (Trial(trial_id=uuid4()) for _ in range(3))
    session = _session()
    session.scalars.return_value = [first, second, grading]

    got = await _resolve(
        session, "trial_set", frozenset({first.trial_id, second.trial_id})
    )

    assert got == (None, [], [first, second, grading])
    sql = _sql(session.scalars.await_args.args[0])
    assert f"'{first.trial_id}'" in sql and f"'{second.trial_id}'" in sql
    assert " OR trials.job_id IN (SELECT job_submissions.job_id" in sql
    assert "trials.submitted_by = 'owner'" in sql
    assert sql.endswith("ORDER BY trials.started_at, trials.trial_id LIMIT 4")


async def test_a_member_set_with_an_unreadable_trial_is_unavailable() -> None:
    """One member missing from the visible rows refuses the whole set."""
    first, hidden = Trial(trial_id=uuid4()), uuid4()
    session = _session()
    session.scalars.return_value = [first]

    with pytest.raises(HTTPException) as refused:
        await _resolve(session, "trial_set", frozenset({first.trial_id, hidden}))

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Trials unavailable",
    )


async def test_more_visible_trials_than_the_limit_is_a_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that finds one trial past the entry limit is refused, not cut short."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 2)
    trials = [Trial(trial_id=uuid4()) for _ in range(3)]
    session = _session()
    session.scalars.return_value = trials

    with pytest.raises(HTTPException) as refused:
        await _resolve(session, "trial_set", frozenset(t.trial_id for t in trials[:2]))

    assert (refused.value.status_code, refused.value.detail) == (413, TOO_BIG)


async def test_a_missing_round_is_unavailable() -> None:
    """A round with no row is a 404, whatever the viewer can read."""
    round_id = uuid4()
    session = _session()
    session.get.return_value = None

    with pytest.raises(HTTPException) as refused:
        await _resolve(session, "round", round_id)

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Round unavailable",
    )
    session.get.assert_awaited_once_with(CompletedRound, round_id)


@pytest.mark.parametrize(("visible", "refused"), [(1, True), (2, False)])
async def test_a_round_with_an_unreadable_member_is_unavailable(
    visible: int, refused: bool
) -> None:
    """Every member of a round must be visible, or the round is a 404."""
    first, second = Trial(trial_id=uuid4()), Trial(trial_id=uuid4())
    round_id = uuid4()
    session = _round_session(
        CompletedRound(
            round_id=round_id, member_trial_ids=[first.trial_id, second.trial_id]
        )
    )
    session.scalars.return_value = [first, second][:visible]

    if refused:
        with pytest.raises(HTTPException) as over:
            await _resolve(session, "round", round_id)
        assert (over.value.status_code, over.value.detail) == (404, "Round unavailable")
    else:
        assert (await _resolve(session, "round", round_id))[2] == [first, second]


async def test_a_round_reads_its_members_beside_their_added_gradings() -> None:
    """A round's trial read takes its members and the trials of their added gradings."""
    member, grading = Trial(trial_id=uuid4()), Trial(trial_id=uuid4())
    round_id = uuid4()
    session = _round_session(
        CompletedRound(round_id=round_id, member_trial_ids=[member.trial_id])
    )
    session.scalars.return_value = [member, grading]

    got = await _resolve(session, "round", round_id)

    assert got[2] == [member, grading]
    sql = _sql(session.scalars.await_args.args[0])
    assert f"'{member.trial_id}'" in sql
    assert " OR trials.job_id IN (SELECT job_submissions.job_id" in sql


async def test_run_group_history_pages_are_followed_to_the_last_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attempt pages are read by cursor until none is left, in order."""
    group_id, job_one, job_two = uuid4(), uuid4(), uuid4()
    task_id = uuid4()
    monkeypatch.setattr(
        observability, "read_run_group", AsyncMock(return_value=_Group(name="g"))
    )
    history = AsyncMock(
        side_effect=[
            ([_attempt(job_one, task_id)], 2, "next"),
            ([_attempt(job_two, task_id)], 2, None),
        ]
    )
    monkeypatch.setattr(
        observability, "list_run_group_attempt_execution_history", history
    )
    trial = Trial(trial_id=uuid4())
    session = _session()
    session.scalars.return_value = [trial]

    group, lineage, trials = await _resolve(session, "run_group", group_id)

    assert group == {"name": "g"}
    assert [row["job_id"] for row in lineage] == [str(job_one), str(job_two)]
    assert trials == [trial]
    assert [call.kwargs for call in history.await_args_list] == [
        {"limit": 200, "cursor": None},
        {"limit": 200, "cursor": "next"},
    ]
    sql = _sql(session.scalars.await_args.args[0])
    assert f"'{job_one}'" in sql and f"'{job_two}'" in sql


@pytest.mark.parametrize(("limit", "refused"), [(1, True), (2, False)])
async def test_a_lineage_past_the_entry_limit_is_refused_before_the_next_page(
    monkeypatch: pytest.MonkeyPatch, limit: int, refused: bool
) -> None:
    """Two attempts pass a limit of two; the same two are a 413 at one."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", limit)
    monkeypatch.setattr(
        observability, "read_run_group", AsyncMock(return_value=_Group(name="g"))
    )
    task_id = uuid4()
    job_ids = [uuid4(), uuid4()]
    rows = [_attempt(job_id, task_id) for job_id in job_ids]
    page = (rows, 2, "more" if refused else None)
    history = AsyncMock(
        side_effect=[page, AssertionError("read a page past the limit")]
    )
    monkeypatch.setattr(
        observability, "list_run_group_attempt_execution_history", history
    )
    session = _session()
    session.scalars.return_value = []

    if refused:
        with pytest.raises(HTTPException) as over:
            await _resolve(session, "run_group", uuid4())
        assert (over.value.status_code, over.value.detail) == (413, TOO_BIG)
        assert history.await_count == 1
    else:
        kept = (await _resolve(session, "run_group", uuid4()))[1]
        assert [row["job_id"] for row in kept] == [str(j) for j in job_ids]


@pytest.mark.parametrize("fails", ["group", "history"])
async def test_an_unreadable_run_group_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """A group the caller cannot read is a 404 whether the group or history says so."""
    gone = RunGroupNotFound("hidden")
    monkeypatch.setattr(
        observability,
        "read_run_group",
        AsyncMock(side_effect=gone if fails == "group" else None),
    )
    monkeypatch.setattr(
        observability,
        "list_run_group_attempt_execution_history",
        AsyncMock(side_effect=gone),
    )

    with pytest.raises(HTTPException) as refused:
        await _resolve(_session(), "run_group", uuid4())

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Run unavailable",
    )


def _ids(sql: str) -> list[str]:
    """Every UUID a statement names."""
    return re.findall(r"'([0-9a-f-]{36})'", sql)


def _lineage(trials: list[Trial], jobs: list[JobSubmission]) -> tuple[AsyncMock, list]:
    """A session holding *trials* and *jobs*, and the table and SQL of each read."""
    seen: list[tuple[str, str]] = []
    stored: dict[str, dict[UUID, Any]] = {
        "trials": {t.trial_id: t for t in trials},
        "job_submissions": {j.job_id: j for j in jobs},
    }

    async def answer(statement: Any) -> list[Any]:
        """The stored rows of the table read whose id the statement names."""
        table, sql = statement.get_final_froms()[0].name, _sql(statement)
        seen.append((table, sql))
        return [row for key, row in stored[table].items() if f"'{key}'" in sql]

    async def get(_model: Any, key: UUID) -> Trial | None:
        """One trial by its id, recorded like any other read of the table."""
        seen.append(("trials", f"'{key}'"))
        return stored["trials"].get(key)

    session = _session()
    session.scalars.side_effect = answer
    session.get.side_effect = get
    return session, seen


async def test_each_regrade_job_maps_to_the_root_trial_it_rejudged() -> None:
    """Only a regrade whose source walks to a root outside itself is mapped."""
    root = _trial()
    middle_job = _job(retry_of_trial_id=root.trial_id)
    middle = _trial(job_id=middle_job.job_id)
    loop_ids = uuid4(), uuid4()
    loop_jobs = [_job(retry_of_trial_id=other) for other in reversed(loop_ids)]
    loop = [
        _trial(trial_id=i, job_id=j.job_id)
        for i, j in zip(loop_ids, loop_jobs, strict=True)
    ]
    rewritten_id = uuid4()
    asked = {
        "plain": _job(),
        "cycle": _job(retry_of_trial_id=loop_ids[0]),
        "gone": _job(retry_of_trial_id=uuid4()),
        "own": _job(retry_of_trial_id=rewritten_id, source_agent_job_id=uuid4()),
        "good": _job(retry_of_trial_id=middle.trial_id),
        "again": _job(retry_of_trial_id=middle.trial_id),
    }
    rewritten = _trial(trial_id=rewritten_id, job_id=asked["own"].job_id)
    session, seen = _lineage(
        [root, middle, *loop, rewritten], [*asked.values(), middle_job, *loop_jobs]
    )

    got = await observability._regraded_trials(
        session, {job.job_id: job for job in asked.values()}
    )

    assert got == {
        asked["good"].job_id: root.trial_id,
        asked["again"].job_id: root.trial_id,
    }
    read = {i for table, sql in seen if table == "trials" for i in _ids(sql)}
    sources = {j.retry_of_trial_id for j in asked.values() if j.retry_of_trial_id}
    assert read == {str(i) for i in (*sources, *loop_ids, root.trial_id)}


async def test_more_regrades_cost_no_more_reads() -> None:
    """Ten regrades walk in the reads one takes: an export sent 645 on 2026-12-24."""

    async def reads(count: int) -> int:
        """How many statements naming the roots of *count* regrades sends."""
        roots = [_trial() for _ in range(count)]
        jobs = [_job(retry_of_trial_id=root.trial_id) for root in roots]
        session, seen = _lineage(roots, jobs)
        got = await observability._regraded_trials(session, {j.job_id: j for j in jobs})
        assert got == {j.job_id: r.trial_id for j, r in zip(jobs, roots, strict=True)}
        return len(seen)

    assert await reads(10) == await reads(1)


async def test_no_regrade_costs_no_read() -> None:
    """A set of first gradings asks the database for no lineage."""
    session, seen = _lineage([], [])
    job = _job()

    assert await observability._regraded_trials(session, {job.job_id: job}) == {}
    assert seen == []


def _route(**fields: Any) -> JobGatewayRoute:
    """A frozen gateway route with the sampling and load settings it recorded."""
    route = JobGatewayRoute(**{"job_id": uuid4(), **fields})
    route.model_load_settings = {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--api-key", "secret"),
    }
    return route


def test_a_job_read_names_its_trials_failure_and_regrade() -> None:
    """Each job lists its trials in order, and how it failed or what it re-judged."""
    first, second = uuid4(), uuid4()
    failed = _job(failure_reason="rate_limit")
    odd = _job(failure_reason="agent_timeout")
    source = uuid4()
    regrade = _job(
        retry_of_trial_id=first,
        grading_purpose="additional",
        source_agent_job_id=source,
    )
    draft, root = uuid4(), uuid4()
    trials = [
        Trial(trial_id=first, job_id=failed.job_id),
        Trial(trial_id=second, job_id=failed.job_id),
        Trial(trial_id=uuid4(), job_id=None),
    ]

    reads = observability._project_jobs(
        {job.job_id: job for job in (failed, odd, regrade)},
        trials,
        {failed.job_id: draft},
        {},
        OWNER,
        {regrade.job_id: root},
    )

    read = reads[str(failed.job_id)]
    assert read["trial_ids"] == [str(first), str(second)]
    assert (read["failure_kind"], read["failure_class"]) == ("rate_limit", "system")
    assert read["draft_revision_id"] == str(draft)
    assert (read["status"], read["environment"]) == ("succeeded", "docker")
    assert read["grading_purpose"] == REPLACE_GRADING
    assert (read["started_at"], read["finished_at"]) == (STARTED, FINISHED)
    unknown = reads[str(odd.job_id)]
    assert (unknown["failure_kind"], unknown["failure_class"]) == (None, "agent")
    again = reads[str(regrade.job_id)]
    assert again["trial_ids"] == [] and again["draft_revision_id"] is None
    assert (again["failure_kind"], again["failure_class"]) == (None, None)
    assert again["retry_of_trial_id"] == str(first)
    assert again["graded_trial_of"] == str(root)
    assert again["grading_purpose"] == "additional"
    assert again["source_agent_job_id"] == str(source)
    assert read["source_agent_job_id"] is None


def test_a_regrade_absent_from_the_graded_map_names_its_source_but_no_root() -> None:
    """With no root found the job still names its source trial, and never a root."""
    source = uuid4()
    job = _job(retry_of_trial_id=source)

    read = observability._project_jobs({job.job_id: job}, [], {}, {}, OWNER, {})[
        str(job.job_id)
    ]

    assert read["retry_of_trial_id"] == str(source)
    assert read["graded_trial_of"] is None


def test_an_owner_reads_load_settings_whole_and_a_stranger_the_published_subset() -> (
    None
):
    """A stranger sees an argument list only as a fingerprint, never as typed."""
    job = _job()
    route = _route(job_id=job.job_id, model_quantization="q4", model_parallel_slots=2)

    owner = observability._project_jobs(
        {job.job_id: job}, [], {}, {job.job_id: route}, OWNER, {}
    )
    stranger = observability._project_jobs(
        {job.job_id: job}, [], {}, {job.job_id: route}, STRANGER, {}
    )

    mine, theirs = owner[str(job.job_id)], stranger[str(job.job_id)]
    assert mine["model_load_settings"] == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--api-key", "secret"),
    }
    assert set(theirs["model_load_settings"]) == {"cache_type_kv", "llama_extra_args"}
    assert theirs["model_load_settings"]["cache_type_kv"] == "q8_0"
    assert theirs["model_load_settings"]["llama_extra_args"] == "sha256:72a3cb69dc1d"
    assert "secret" not in str(theirs["model_load_settings"])
    for read in (mine, theirs):
        assert (read["model_quantization"], read["model_parallel_slots"]) == ("q4", 2)


def test_a_job_with_no_route_has_empty_route_fields() -> None:
    """With no frozen route the five route fields are null and the settings empty."""
    job = _job()

    read = observability._project_jobs({job.job_id: job}, [], {}, {}, OWNER, {})[
        str(job.job_id)
    ]

    assert read["model_load_settings"] == {}
    for field in (
        "model_quantization",
        "judge_model_quantization",
        "model_sampling",
        "judge_model_sampling",
        "model_parallel_slots",
    ):
        assert read[field] is None


def _projection(
    trial: Trial, job: JobSubmission, **fields: Any
) -> TrialMetricProjection:
    """A cached projection bound to the trial's current source, unless overridden."""
    return TrialMetricProjection(
        **{
            "trial_id": trial.trial_id,
            "source_revision": source_revision(trial, job),
            "extractor_version": EXTRACTOR_VERSION,
            "document": {"trace_status": "available", "tools": {"Bash": 2}},
            **fields,
        }
    )


async def test_snapshot_keeps_an_older_trace_only_while_readable() -> None:
    """A later snapshot must recheck access even while the same trace awaits refresh."""
    job = _job()
    trial = Trial(trial_id=uuid4(), job_id=job.job_id, finished_at=FINISHED)
    document = compact_trajectory({"steps": [{"source": "agent"}]})
    del document["skill_reads"]
    saved = _projection(trial, job, extractor_version=10, document=document)
    session = _session()
    session.scalars.side_effect = [[trial.trial_id], [saved], [], []]

    async def snapshot() -> dict[str, Any]:
        """Read the same trial through the snapshot's visibility and projection path."""
        return await observability._cached_projections(
            session, OWNER, [trial], {job.job_id: job}
        )

    assert await snapshot() == {str(trial.trial_id): document}
    assert await snapshot() == {}
    assert str(trial.trial_id) not in _sql(session.scalars.await_args.args[0])


async def test_only_readable_unpurged_current_projections_are_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purged job, a stale revision and a trial with no job each yield nothing."""
    monkeypatch.setattr(observability, "MAX_TRACE_PROJECTION_BYTES", 1000)
    live_job, purged_job, stale_job = _job(), _job(purged_at=STARTED), _job()
    live = Trial(trial_id=uuid4(), job_id=live_job.job_id)
    purged = Trial(trial_id=uuid4(), job_id=purged_job.job_id)
    stale = Trial(trial_id=uuid4(), job_id=stale_job.job_id)
    jobless = Trial(trial_id=uuid4(), job_id=None)
    unreadable = Trial(trial_id=uuid4(), job_id=live_job.job_id)
    trials = [live, purged, stale, jobless, unreadable]
    jobs = {j.job_id: j for j in (live_job, purged_job, stale_job)}
    readable = {t.trial_id for t in trials[:4]}
    session = _session()
    session.scalars.side_effect = [
        readable,
        [
            _projection(live, live_job),
            _projection(purged, purged_job),
            _projection(stale, stale_job, source_revision="old"),
            _projection(jobless, live_job),
        ],
    ]

    got = await observability._cached_projections(session, OWNER, trials, jobs)

    assert got == {
        str(live.trial_id): {"trace_status": "available", "tools": {"Bash": 2}}
    }
    asked, cached = (_sql(c.args[0]) for c in session.scalars.await_args_list)
    assert all(f"'{t.trial_id}'" in asked for t in trials)
    assert "trials.owner_only IS false OR trials.submitted_by = 'owner'" in asked
    assert f"'{unreadable.trial_id}'" not in cached
    assert f"'{live.trial_id}'" in cached
    assert "<= 1000" in cached


def _scripted(rows: dict[str, list[Any]], seen: list[tuple[str, str]]) -> AsyncMock:
    """A session answering each read by the first table it selects from."""
    session = _session()

    async def answer(statement: Any) -> list[Any]:
        """Record the statement and return the rows scripted for its table."""
        table = statement.get_final_froms()[0].name
        seen.append((table, _sql(statement)))
        return rows.get(table, [])

    session.scalars.side_effect = answer
    session.execute.side_effect = answer
    return session


async def _snapshot_world(
    monkeypatch: pytest.MonkeyPatch,
    seen: list[tuple[str, str]],
    *,
    trial_fields: dict[str, Any] | None = None,
    job_fields: dict[str, Any] | None = None,
    job_trials: int | None = None,
) -> tuple[AsyncMock, dict[str, Any]]:
    """Fake the helpers around `indexed_snapshot` and script the session's reads."""
    task_id, lineage_job, lineage_task = uuid4(), uuid4(), uuid4()
    trial = _trial(task_id=task_id, **(trial_fields or {}))
    job = _job(job_id=trial.job_id, **(job_fields or {}))
    extra = {
        "trial": trial,
        "job": job,
        "task_id": task_id,
        "lineage_job": lineage_job,
        "lineage_task": lineage_task,
        "grading_job": uuid4(),
        "root": uuid4(),
    }
    lineage = [{"job_id": str(lineage_job), "task_id": str(lineage_task)}]
    fakes = {
        "_admit_snapshot": AsyncMock(),
        "_resolve_target": AsyncMock(return_value=({"name": "g"}, lineage, [trial])),
        "_added_gradings": AsyncMock(return_value={extra["grading_job"]}),
        "judge_selectors_for_jobs": AsyncMock(
            return_value={
                trial.job_id: JudgeSelectorsRead(backend="rewardkit", model="m")
            }
        ),
        "reward_rows": AsyncMock(return_value={}),
        "leaderboard_counted_trial_ids": AsyncMock(return_value={trial.trial_id}),
        "_regraded_trials": AsyncMock(return_value={job.job_id: extra["root"]}),
        "_cached_projections": AsyncMock(
            return_value={str(trial.trial_id): {"trace_status": "available"}}
        ),
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(observability, name, fake)
    session = _scripted(
        {
            "job_submissions": [job],
            "trials": [] if job_trials is None else [(job.job_id, job_trials)],
            "trial_rewards": [scored_reward(trial.trial_id, "reward", 1.0)],
            "trial_criterion_results": [scored_criterion(trial.trial_id, "c1")],
            "tasks": [Task(task_id=task_id, org="acme", name="fix", digest=DIGEST)],
        },
        seen,
    )
    return session, extra


async def test_a_snapshot_carries_its_six_parts_for_the_resolved_trials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group, lineage, jobs, trials, tasks and projections come out of one read."""
    seen: list[tuple[str, str]] = []
    session, world = await _snapshot_world(monkeypatch, seen)
    trial = world["trial"]

    snapshot = await observability.indexed_snapshot(
        session, OWNER, "run_group", uuid4()
    )

    assert set(snapshot) == {
        "projections",
        "group",
        "lineage",
        "jobs",
        "trials",
        "tasks",
    }
    assert snapshot["group"] == {"name": "g"}
    assert snapshot["lineage"] == [
        {"job_id": str(world["lineage_job"]), "task_id": str(world["lineage_task"])}
    ]
    assert snapshot["projections"] == {
        str(trial.trial_id): {"trace_status": "available"}
    }
    assert snapshot["tasks"] == {
        str(world["task_id"]): {"org": "acme", "name": "fix", "digest": DIGEST}
    }
    assert is_stored_digest(snapshot["tasks"][str(world["task_id"])]["digest"])
    assert snapshot["jobs"][str(world["job"].job_id)]["trial_ids"] == [
        str(trial.trial_id)
    ]
    projected = snapshot["trials"][str(trial.trial_id)]
    assert (projected["model_name"], projected["reward"]) == ("gpt-6", 1.0)
    assert [c["criterion_id"] for c in projected["criterion_results"]] == ["c1"]
    assert projected["judge"] == {"backend": "rewardkit", "model": "m", "effort": None}
    assert projected["leaderboard_unrecorded"] == {
        "reason": "no_model_info",
        "text": "Harbor recorded no model information.",
    }
    assert snapshot["jobs"][str(world["job"].job_id)]["graded_trial_of"] == str(
        world["root"]
    )
    jobs_read = dict(seen)["job_submissions"]
    for wanted in (trial.job_id, world["lineage_job"], world["grading_job"]):
        assert f"'{wanted}'" in jobs_read
    tasks_read = dict(seen)["tasks"]
    assert f"'{world['lineage_task']}'" in tasks_read
    assert "tasks.contributor_id = 'owner' OR tasks.visibility = 'benchmark'" in (
        tasks_read
    )


async def test_a_regraded_run_the_reader_may_not_open_gives_its_id_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regrade names the run it re-judged; nothing else of that run is sent."""
    walk = observability._regraded_trials
    hidden = _trial(
        submitted_by=STRANGER.user_id,
        owner_only=True,
        trial_name="secret__run",
        model_name="secret-model",
    )
    session, world = await _snapshot_world(
        monkeypatch, [], job_fields={"retry_of_trial_id": hidden.trial_id}
    )
    monkeypatch.setattr(observability, "_regraded_trials", walk)
    scripted = session.scalars.side_effect

    async def answer(statement: Any) -> list[Any]:
        """The hidden run to the read that names it, the scripted rows to the rest."""
        if statement.get_final_froms()[0].name == "trials":
            return [hidden] if f"'{hidden.trial_id}'" in _sql(statement) else []
        return await scripted(statement)

    session.scalars.side_effect = answer
    session.get.side_effect = lambda _model, key: {hidden.trial_id: hidden}.get(key)

    snapshot = await observability.indexed_snapshot(
        session, OWNER, "run_group", uuid4()
    )

    job = snapshot["jobs"][str(world["job"].job_id)]
    assert job["graded_trial_of"] == str(hidden.trial_id)
    assert set(snapshot["trials"]) == {str(world["trial"].trial_id)}
    sent = json.dumps(snapshot, default=str)
    for secret in ("secret", STRANGER.user_id, str(hidden.job_id)):
        assert secret not in sent


@pytest.mark.parametrize(("job_trials", "kept"), [(1, True), (2, False), (None, False)])
async def test_a_jobs_copied_gateway_usage_stays_only_on_its_sole_trial(
    monkeypatch: pytest.MonkeyPatch, job_trials: int | None, kept: bool
) -> None:
    """A job-wide usage total is a trial's own only when it was the job's sole trial."""
    # test_observability_snapshot.py hands `_project_trial` its count and job; this
    # pins where `indexed_snapshot` gets them.
    seen: list[tuple[str, str]] = []
    session, world = await _snapshot_world(
        monkeypatch,
        seen,
        trial_fields={"harbor_payload": {"_ge_gateway_usage": {"scope": "job"}}},
        job_trials=job_trials,
    )

    snapshot = await observability.indexed_snapshot(
        session, OWNER, "run_group", uuid4()
    )

    payload = snapshot["trials"][str(world["trial"].trial_id)]["harbor_payload"]
    assert ("_ge_gateway_usage" in payload) is kept
    assert "GROUP BY trials.job_id" in dict(seen)["trials"]


@pytest.mark.parametrize(("purged_at", "kept"), [(None, True), (STARTED, False)])
async def test_a_purged_jobs_trial_keeps_no_chart_steps(
    monkeypatch: pytest.MonkeyPatch, purged_at: datetime | None, kept: bool
) -> None:
    """Chart steps come from the stored payload only while the job is unpurged."""
    session, world = await _snapshot_world(
        monkeypatch, [], job_fields={"purged_at": purged_at}
    )

    snapshot = await observability.indexed_snapshot(
        session, OWNER, "run_group", uuid4()
    )

    payload = snapshot["trials"][str(world["trial"].trial_id)]["harbor_payload"] or {}
    assert ("step_results" in payload) is kept


def _placed(trial: Trial, finished: datetime | None, root: UUID) -> tuple[Any, ...]:
    """A stored outcome's order key: the run it stands for finished at this time."""
    return (trial.trial_id, finished, uuid4() if finished else None, finished, root)


async def test_a_regrade_and_a_retry_take_the_place_of_the_run_they_stand_for() -> None:
    """Both finished after the second attempts, and both are still listed first."""
    second, regrade, retry = (
        _trial(finished_at=FINISHED + timedelta(hours=hours)) for hours in (1, 5, 6)
    )
    session = _session()
    session.execute.return_value = [
        _placed(second, second.finished_at, second.trial_id),
        _placed(regrade, FINISHED, uuid4()),
        _placed(retry, FINISHED + timedelta(minutes=1), retry.trial_id),
    ]

    order = await observability._sample_order(session, [second, regrade, retry])

    assert order == [str(t.trial_id) for t in (regrade, retry, second)]


async def test_a_trial_the_boards_never_ranked_is_placed_by_its_own_finish() -> None:
    """No stored row, or a stored row with no key: neither leaves the list."""
    ranked = _trial(finished_at=FINISHED + timedelta(hours=1))
    unstored = _trial(finished_at=FINISHED)
    failed = _trial(finished_at=FINISHED + timedelta(hours=2))
    unfinished = [_trial(finished_at=None) for _ in range(2)]
    session = _session()
    session.execute.return_value = [
        _placed(ranked, ranked.finished_at, ranked.trial_id),
        _placed(failed, None, failed.trial_id),
    ]

    order = await observability._sample_order(
        session, [*unfinished, failed, ranked, unstored]
    )

    last = sorted(unfinished, key=lambda trial: trial.trial_id)
    assert order == [str(t.trial_id) for t in (unstored, ranked, failed, *last)]


async def test_a_trial_sets_order_names_only_readable_trials_that_were_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An id the reader may not see, and another judge's grading, are both left out."""
    seen: list[tuple[str, str]] = []
    session, world = await _snapshot_world(monkeypatch, seen)
    trial, grading, unreadable = world["trial"], _trial(), uuid4()
    monkeypatch.setattr(
        observability,
        "_resolve_target",
        AsyncMock(return_value=(None, [], [trial, grading])),
    )

    snapshot = await observability.indexed_snapshot(
        session, OWNER, "trials", frozenset({trial.trial_id, unreadable})
    )

    assert snapshot["sample_order"] == [str(trial.trial_id)]
    [read] = [sql for table, sql in seen if table == "trial_outcomes"]
    assert f"'{trial.trial_id}'" in read
    assert str(unreadable) not in read and str(grading.trial_id) not in read


async def test_a_snapshot_refused_at_admission_resolves_no_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request the admission gate refuses ends there, whatever the target holds."""
    session, _ = await _snapshot_world(monkeypatch, [])
    resolve = AsyncMock()
    monkeypatch.setattr(observability, "_resolve_target", resolve)
    monkeypatch.setattr(
        observability,
        "_admit_snapshot",
        AsyncMock(side_effect=HTTPException(413, TOO_BIG)),
    )

    with pytest.raises(HTTPException) as refused:
        await observability.indexed_snapshot(session, OWNER, "run_group", uuid4())

    assert (refused.value.status_code, refused.value.detail) == (413, TOO_BIG)
    resolve.assert_not_awaited()


async def test_a_payload_past_the_byte_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The finished JSON is measured; one byte over the limit is a 413."""
    session, _ = await _snapshot_world(
        monkeypatch, [], trial_fields={"task_name": "tâche"}
    )
    snapshot = await observability.indexed_snapshot(
        session, OWNER, "run_group", uuid4()
    )
    size = len(json.dumps(snapshot, default=str, ensure_ascii=False).encode())

    monkeypatch.setattr(observability, "MAX_SNAPSHOT_BYTES", size)
    assert await observability.indexed_snapshot(session, OWNER, "run_group", uuid4())

    monkeypatch.setattr(observability, "MAX_SNAPSHOT_BYTES", size - 1)
    with pytest.raises(HTTPException) as refused:
        await observability.indexed_snapshot(session, OWNER, "run_group", uuid4())

    assert (refused.value.status_code, refused.value.detail) == (413, TOO_BIG)


async def test_a_snapshots_size_is_measured_in_one_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The piece-by-piece encoder held the event loop for seconds on 2026-12-24."""
    session, _ = await _snapshot_world(monkeypatch, [])
    monkeypatch.setattr(
        json.encoder, "_make_iterencode", Mock(side_effect=AssertionError)
    )

    assert await observability.indexed_snapshot(session, OWNER, "run_group", uuid4())
