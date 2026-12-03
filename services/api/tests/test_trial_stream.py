from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import Request

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services import trial_stream
from ge_api.services.authoring import AuthoringNotFound
from ge_api.services.results import AGENT_TRIAL_NAME_KEY
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    LOCAL_SHIP_LANES,
    LaneOutputUnavailable,
)
from ge_api.services.task_qa_commands import command_wakes
from ge_api.services.trial_stream import (
    RelayTrialStream,
    ResolvedTrialStream,
    _attempt_failure,
    _finished_from_database,
    _live_name,
    _local_output_present,
    _may_read_job_stream,
    _NothingPushed,
    _open_relay,
    _stored_stream,
    _StoredSteps,
    _task_subjects,
    current_attempt_failure,
    may_continue_trial_stream,
    open_trial_stream_wakes,
    relay_final_trajectory,
    relay_stream_meta,
    resolve_trial_stream,
    trial_stream_subjects,
)
from ge_api.services.worker_wakes import worker_wakes
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    TrajectoryAvailability,
    make_stream_ref,
    write_authoritative,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)


_GOOSE_FIXTURE = (
    Path(__file__).parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "goose-1.49-stream.jsonl"
)


async def test_a_watch_error_at_close_does_not_replace_a_held_cancel() -> None:
    """1794: a watch that fails as it stops must not replace the cancel the closing
    stream held back from it."""
    from ge_api.routers.trials import _close_watch

    stop = asyncio.Event()

    async def failing_watch():
        """A watch that fails a few loop passes after it is stopped."""
        await stop.wait()
        for _ in range(3):
            await asyncio.sleep(0)
        raise OSError("watched folder vanished")
        yield set()

    watcher = failing_watch()
    next_change = asyncio.create_task(anext(watcher))
    closing = asyncio.create_task(_close_watch(watcher, next_change, stop))
    await asyncio.sleep(0)  # the close is now waiting for the watch to end
    closing.cancel()
    done, _ = await asyncio.wait({closing}, timeout=10)

    assert done, "the close never ended"
    assert closing.cancelled(), f"the held cancel was lost to {closing.exception()!r}"


async def test_every_cancel_while_a_watch_closes_is_held_until_it_ends() -> None:
    """1794: a closing response cancels the stream again on each loop pass; no later
    cancel may abandon the watch before it ends, and the close then raises one."""
    from ge_api.routers.trials import _close_watch

    stop = asyncio.Event()
    ended = asyncio.Event()

    async def slow_watch():
        """A watch that ends a few loop passes after it is stopped."""
        await stop.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        ended.set()
        return
        yield set()

    watcher = slow_watch()
    next_change = asyncio.create_task(anext(watcher))
    closing = asyncio.create_task(_close_watch(watcher, next_change, stop))
    await asyncio.sleep(0)  # the close is now waiting for the watch to end
    for _ in range(3):
        closing.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({closing}, timeout=10)

    assert done, "the close never ended"
    assert ended.is_set(), "a later cancel abandoned the watch before it ended"
    assert closing.cancelled()


VIEWER = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
TRIAL = "widget__abc1234"
FIRST_TRIAL, SECOND_TRIAL = uuid4(), uuid4()
#: The reads of an access check that stop nothing: no unreadable trial, no draft run.
CLEAR = {
    "trials.trial_id": None,
    "validity_gate_runs.draft_revision_id": None,
    "draft_quality_check_runs.revision_id": None,
}


def _column(statement: Any) -> str:
    """The "table.column" a select reads, or just the table for a whole-row select."""
    entity = statement.column_descriptions[0]["expr"]
    if isinstance(entity, type):
        return cast(Any, entity).__tablename__
    return str(next(iter(statement.selected_columns)))


def _db(
    *,
    scalar: dict[str, Any] | None = None,
    scalars: dict[str, Any] | None = None,
    get: dict[Any, Any] | None = None,
    chain: list[Any] | None = None,
) -> Any:
    """A session answering each read by the column it selects, not by read order."""
    # Review finding shown invalid: the where clauses (`_live_name_clause`, the trial,
    # share and campaign predicates) stay unpinned, because pinning them needs a
    # database test (CLAUDE.md Tests 5) or a SQL-text assert (STA-264 brief), and both
    # are barred. An unlisted column raises KeyError.
    answers, many, loaded = scalar or {}, scalars or {}, get or {}

    async def one(statement: Any) -> Any:
        """The value a single-column read finds."""
        return answers[_column(statement)]

    async def rows(statement: Any) -> Any:
        """The values a column read returns."""
        return list(many[_column(statement)])

    async def load(model: Any, *_: Any, **__: Any) -> Any:
        """The row a primary-key load finds."""
        return loaded[model]

    return SimpleNamespace(
        scalar=AsyncMock(side_effect=one),
        scalars=AsyncMock(side_effect=rows),
        get=AsyncMock(side_effect=load),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: list(chain or []))),
        close=AsyncMock(),
        commit=AsyncMock(),
    )


def _job(*, owner: str = "owner", private: bool = False) -> JobSubmission:
    """A job submitted by *owner*, owner-only when *private*."""
    return JobSubmission(
        job_id=uuid4(),
        submitted_by=owner,
        task_id=uuid4(),
        harbor_job_config={"owner_only": True} if private else {},
    )


def _meta(job_id: UUID | None = None) -> LiveStreamMeta:
    """The meta a running agent VM pushed for `TRIAL`."""
    return LiveStreamMeta(
        stream_ref=make_stream_ref(job_id or uuid4(), TRIAL),
        trial_name=TRIAL,
        agent_name="codex",
        state=LiveStreamState.RUNNING,
    )


def _resolved(job_id: UUID | None = None, **fields: Any) -> ResolvedTrialStream:
    """A resolved stream of one job, `fields` overriding the defaults."""
    job_id = job_id or uuid4()
    return ResolvedTrialStream(
        **{
            "trial_dir": None,
            "meta": _meta(job_id),
            "job_id": job_id,
            "draft_id": None,
            "task_id": None,
            **fields,
        }
    )


def _request(listener: Any = None) -> Request:
    """A request whose app holds *listener* as the authorization listener."""
    state = SimpleNamespace(trial_stream_authorization_listener=listener)
    return cast(Request, SimpleNamespace(app=SimpleNamespace(state=state)))


async def test_stored_steps_replay_what_is_past_the_cursor_once() -> None:
    """A finished trial's steps go out once past the client's step, then never."""
    steps = [{"step_id": 1}, {"step_id": 2}, {"step_id": 3}]
    stored = _StoredSteps(steps)

    first = await stored.steps(TRIAL, after_sequence=0, after_step=1)
    again = await stored.steps(TRIAL, after_sequence=1, after_step=1)

    assert first == ([{"step_id": 2}, {"step_id": 3}], 1)
    assert again == ([], 1)
    assert await stored.meta(TRIAL) is None


async def test_a_trial_with_no_live_objects_pushes_no_steps_and_keeps_the_cursor() -> (
    None
):
    """No steps come back and the client's sequence is not moved."""
    nothing = _NothingPushed()

    assert await nothing.steps(TRIAL, after_sequence=7, after_step=3) == ([], 7)
    assert await nothing.meta(TRIAL) is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({AGENT_TRIAL_NAME_KEY: "agent__vm1"}, "agent__vm1"),
        ({}, "widget__abc1234"),
        ({AGENT_TRIAL_NAME_KEY: ""}, "widget__abc1234"),
        ({AGENT_TRIAL_NAME_KEY: 5}, "widget__abc1234"),
        (["not", "a", "dict"], "widget__abc1234"),
        (None, "widget__abc1234"),
    ],
)
def test_the_live_name_is_the_agent_trial_name_ingest_recorded_when_it_is_usable(
    payload: Any, expected: str
) -> None:
    """Only a non-empty recorded string replaces the ingested trial's own name."""
    trial = Trial(trial_id=uuid4(), trial_name=TRIAL, harbor_payload=payload)

    assert _live_name(trial) == expected


async def test_closing_a_relay_stream_closes_its_store_once() -> None:
    """The generator and the response's task both close; the store hears one."""
    close = AsyncMock()
    store = cast(NamedObjectStore, SimpleNamespace(close=close))
    stream = RelayTrialStream(store=store, reader=_NothingPushed(), trial_name=TRIAL)

    await stream.close()
    await stream.close()

    close.assert_awaited_once_with()
    assert stream.closed


@pytest.mark.parametrize("store", [None, SimpleNamespace()])
async def test_closing_a_relay_stream_without_a_closable_store_still_marks_it_closed(
    store: Any,
) -> None:
    """A stream with nothing pushed, or a store with no close, closes quietly."""
    stream = RelayTrialStream(store=store, reader=_NothingPushed(), trial_name=TRIAL)

    await stream.close()

    assert stream.closed


@pytest.mark.parametrize(
    ("status", "trial_ids", "trial_id", "state"),
    [
        (RunStatus.SUCCEEDED, [FIRST_TRIAL], FIRST_TRIAL, LiveStreamState.COMPLETE),
        (RunStatus.FAILED, [FIRST_TRIAL], FIRST_TRIAL, LiveStreamState.FAILED),
        (RunStatus.CANCELLED, [], None, LiveStreamState.CANCELLED),
        (RunStatus.RUNNING, [FIRST_TRIAL], FIRST_TRIAL, LiveStreamState.RUNNING),
        (RunStatus.PENDING, [], None, LiveStreamState.RUNNING),
        (None, [FIRST_TRIAL, SECOND_TRIAL], None, LiveStreamState.RUNNING),
        (
            RunStatus.SUCCEEDED,
            [FIRST_TRIAL, SECOND_TRIAL],
            None,
            LiveStreamState.COMPLETE,
        ),
    ],
)
async def test_the_pushed_meta_gains_the_trial_id_and_end_state_from_the_database(
    status: RunStatus | None,
    trial_ids: list[UUID],
    trial_id: UUID | None,
    state: LiveStreamState,
) -> None:
    """One matching trial names its id and a finished job its end state."""
    session = _db(
        scalar={"job_submissions.status": status},
        scalars={"trials.trial_id": trial_ids},
    )
    pushed = _meta()

    meta = await relay_stream_meta(session, uuid4(), TRIAL, pushed)

    assert (meta.trial_id, meta.state) == (trial_id, state)
    assert (pushed.trial_id, pushed.state) == (None, LiveStreamState.RUNNING)


async def test_a_pushed_meta_nothing_finishes_is_returned_as_it_came() -> None:
    """No terminal status and no single trial leaves the very object the VM pushed."""
    session = _db(
        scalar={"job_submissions.status": RunStatus.RUNNING},
        scalars={"trials.trial_id": []},
    )
    pushed = _meta()

    assert await relay_stream_meta(session, uuid4(), TRIAL, pushed) is pushed


@pytest.mark.parametrize("viewer", [VIEWER, Principal(user_id="root", role=Role.ADMIN)])
async def test_an_owner_only_job_is_refused_to_anyone_but_its_submitter_before_any_read(
    viewer: Principal,
) -> None:
    """Even an admin, and a job a share would open, is refused unread."""
    job = _job(private=True)
    session = _db(scalar={**CLEAR, "job_submissions.job_id": job.job_id})

    refused = await _may_read_job_stream(session, viewer, job, None, TRIAL)

    assert refused == (False, None, None)
    session.scalar.assert_not_awaited()


async def test_an_owner_only_job_is_read_by_its_submitter() -> None:
    """The submitter of an owner-only job streams it like any job of their own."""
    job = _job(private=True, owner=VIEWER.user_id)

    allowed = await _may_read_job_stream(_db(scalar=CLEAR), VIEWER, job, None, TRIAL)

    assert allowed == (True, None, job.task_id)


async def test_a_trial_the_viewer_may_not_read_refuses_the_stream_at_once() -> None:
    """An unreadable trial of the job ends the check before any later read."""
    job = _job(owner=VIEWER.user_id)
    session = _db(scalar={**CLEAR, "trials.trial_id": uuid4()})

    refused = await _may_read_job_stream(session, VIEWER, job, None, TRIAL)

    assert refused == (False, None, None)
    assert session.scalar.await_count == 1


async def test_gate_and_quality_runs_naming_two_drafts_refuse_the_stream() -> None:
    """A job tied to two different draft revisions is trusted with neither."""
    session = _db(
        scalar={
            **CLEAR,
            "validity_gate_runs.draft_revision_id": uuid4(),
            "draft_quality_check_runs.revision_id": uuid4(),
        }
    )

    refused = await _may_read_job_stream(session, VIEWER, _job(), None, TRIAL)

    assert refused == (False, None, None)
    assert session.scalar.await_count == 3


@pytest.mark.parametrize("layout", ["gate", "quality", "both"])
async def test_a_draft_run_streams_for_a_viewer_who_can_read_its_draft(
    monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    """One revision, from either run or both, puts the draft right in the job's."""
    revision, draft_id, base_task = uuid4(), uuid4(), uuid4()
    get_draft = AsyncMock(return_value=SimpleNamespace(base_task_id=base_task))
    monkeypatch.setattr(trial_stream, "get_draft", get_draft)
    session = _db(
        scalar={
            **CLEAR,
            "validity_gate_runs.draft_revision_id": (
                revision if layout != "quality" else None
            ),
            "draft_quality_check_runs.revision_id": (
                revision if layout != "gate" else None
            ),
            "draft_revisions.draft_id": draft_id,
        }
    )

    allowed = await _may_read_job_stream(session, VIEWER, _job(), None, TRIAL)

    assert allowed == (True, draft_id, base_task)
    get_draft.assert_awaited_once_with(session, VIEWER, draft_id)


async def test_a_draft_run_is_refused_when_its_revision_has_no_draft() -> None:
    """A revision whose draft is gone opens nothing, and no draft is asked for."""
    session = _db(
        scalar={
            **CLEAR,
            "validity_gate_runs.draft_revision_id": uuid4(),
            "draft_revisions.draft_id": None,
        }
    )

    refused = await _may_read_job_stream(session, VIEWER, _job(), None, TRIAL)

    assert refused == (False, None, None)


async def test_a_draft_run_is_refused_when_the_viewer_cannot_read_the_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft the viewer may not open takes the stream with it."""
    get_draft = AsyncMock(side_effect=AuthoringNotFound("gone"))
    monkeypatch.setattr(trial_stream, "get_draft", get_draft)
    draft_id = uuid4()
    session = _db(
        scalar={
            **CLEAR,
            "validity_gate_runs.draft_revision_id": uuid4(),
            "draft_revisions.draft_id": draft_id,
        }
    )

    refused = await _may_read_job_stream(session, VIEWER, _job(), None, TRIAL)

    assert refused == (False, None, None)
    get_draft.assert_awaited_once_with(session, VIEWER, draft_id)


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_an_admin_reads_another_users_job_without_the_sharing_lookup(
    role: Role,
) -> None:
    """The operator boundary skips the share and campaign read."""
    job = _job()
    session = _db(scalar=CLEAR)

    allowed = await _may_read_job_stream(
        session, Principal(user_id="root", role=role), job, None, TRIAL
    )

    assert allowed == (True, None, job.task_id)
    assert session.scalar.await_count == 3


@pytest.mark.parametrize(
    ("job_owner", "trial_owner", "has_trial", "allowed"),
    [
        (VIEWER.user_id, None, False, True),
        ("owner", VIEWER.user_id, True, True),
        (VIEWER.user_id, "owner", True, False),
        ("owner", "owner", True, False),
    ],
)
async def test_the_submitter_is_the_trials_when_a_trial_is_given_else_the_jobs(
    job_owner: str, trial_owner: str | None, has_trial: bool, allowed: bool
) -> None:
    """Submitting the job but not the trial falls through to the sharing read."""
    trial = Trial(trial_id=uuid4(), submitted_by=trial_owner) if has_trial else None
    session = _db(scalar={**CLEAR, "job_submissions.job_id": None})

    result = await _may_read_job_stream(
        session, VIEWER, _job(owner=job_owner), trial, TRIAL
    )

    assert result[0] is allowed
    assert session.scalar.await_count == (3 if allowed else 4)


@pytest.mark.parametrize("granted", [True, False])
async def test_a_stranger_reads_a_job_only_where_a_share_or_campaign_opens_it(
    granted: bool,
) -> None:
    """The sharing read's answer decides for a viewer with no claim of their own."""
    job = _job()
    session = _db(
        scalar={**CLEAR, "job_submissions.job_id": job.job_id if granted else None}
    )

    allowed, draft_id, _ = await _may_read_job_stream(session, VIEWER, job, None, TRIAL)

    assert (allowed, draft_id) == (granted, None)


# Review finding shown out of scope: the reauthorize-before-yield gate sits in the
# `relay_events` route generator (routers/trials.py), whose tests belong to the
# router chunk (STA-275); these tests cover `may_continue_trial_stream`, the check
# that generator calls.
async def test_a_recheck_of_a_job_that_is_gone_refuses_without_loading_a_trial() -> (
    None
):
    """A deleted job closes the stream, and the trial is not looked up."""
    session = _db(get={JobSubmission: None})

    resolved = _resolved(authorization_trial_id=uuid4())

    assert not await may_continue_trial_stream(session, VIEWER, resolved)
    session.get.assert_awaited_once()


async def test_a_recheck_of_a_trial_that_is_gone_refuses() -> None:
    """A stream authorized through a trial ends when that trial row does."""
    job = _job(owner=VIEWER.user_id)
    session = _db(scalar=CLEAR, get={JobSubmission: job, Trial: None})

    resolved = _resolved(job.job_id, authorization_trial_id=uuid4())

    assert not await may_continue_trial_stream(session, VIEWER, resolved)


async def test_a_recheck_reloads_the_job_fresh_and_reads_by_its_submitter() -> None:
    """The job is reread fresh with a loader option; no trial is loaded unprompted."""
    job = _job(owner=VIEWER.user_id)
    session = _db(scalar=CLEAR, get={JobSubmission: job})

    assert await may_continue_trial_stream(session, VIEWER, _resolved(job.job_id))

    session.get.assert_awaited_once()
    assert session.get.await_args.args == (JobSubmission, job.job_id)
    assert session.get.await_args.kwargs["populate_existing"] is True
    (loader,) = session.get.await_args.kwargs["options"]
    assert loader.strategy == (("lazy", "raise"),)


async def test_a_recheck_through_a_trial_reloads_it_fresh_and_uses_its_submitter() -> (
    None
):
    """The trial's submitter, not the job's, keeps the stream open."""
    job, trial = _job(), Trial(trial_id=uuid4(), submitted_by=VIEWER.user_id)
    session = _db(scalar=CLEAR, get={JobSubmission: job, Trial: trial})

    resolved = _resolved(job.job_id, authorization_trial_id=trial.trial_id)

    assert await may_continue_trial_stream(session, VIEWER, resolved)
    trial_load = session.get.await_args_list[1]
    assert trial_load.args == (Trial, trial.trial_id)
    assert trial_load.kwargs["populate_existing"] is True


async def test_a_recheck_closes_a_stream_whose_job_turned_owner_only() -> None:
    """Immutable execution privacy is checked on every recheck, not only at open."""
    job = _job(private=True)
    session = _db(scalar=CLEAR, get={JobSubmission: job})

    assert not await may_continue_trial_stream(session, VIEWER, _resolved(job.job_id))


async def test_a_draft_stream_is_rechecked_through_its_draft_not_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The viewer's draft right decides, and the job row is never loaded."""
    draft_id = uuid4()
    get_draft = AsyncMock()
    monkeypatch.setattr(trial_stream, "get_draft", get_draft)
    session = _db()

    assert await may_continue_trial_stream(
        session, VIEWER, _resolved(draft_id=draft_id)
    )

    get_draft.assert_awaited_once_with(session, VIEWER, draft_id)
    session.get.assert_not_awaited()


async def test_a_draft_stream_closes_when_the_draft_can_no_longer_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked or deleted draft ends its stream."""
    get_draft = AsyncMock(side_effect=AuthoringNotFound("gone"))
    monkeypatch.setattr(trial_stream, "get_draft", get_draft)
    draft_id, session = uuid4(), _db()

    assert not await may_continue_trial_stream(
        session, VIEWER, _resolved(draft_id=draft_id)
    )
    get_draft.assert_awaited_once_with(session, VIEWER, draft_id)


async def test_a_task_set_with_no_tasks_reads_nothing() -> None:
    """No task ids means no benchmark lookup and no subjects."""
    session = _db()

    assert await _task_subjects(session, set()) == set()
    session.scalars.assert_not_awaited()


async def test_a_task_names_its_subject_and_those_of_its_benchmarks() -> None:
    """Both gate who may read the task, so a hint about either wakes the stream."""
    task, other, benchmark = uuid4(), uuid4(), uuid4()
    session = _db(scalars={"custom_benchmark_tasks.benchmark_id": [benchmark]})

    subjects = await _task_subjects(session, {task, other})

    assert subjects == {f"task:{task}", f"task:{other}", f"benchmark:{benchmark}"}


async def test_a_draft_streams_hints_for_the_viewer_the_draft_and_its_base_task() -> (
    None
):
    """A draft stream has no job lineage: the viewer, the draft, its base task."""
    draft_id, task, benchmark = uuid4(), uuid4(), uuid4()
    session = _db(scalars={"custom_benchmark_tasks.benchmark_id": [benchmark]})

    subjects = await trial_stream_subjects(
        session, VIEWER, _resolved(draft_id=draft_id, task_id=task)
    )

    assert subjects == {
        f"user:{VIEWER.user_id}",
        f"draft:{draft_id}",
        f"task:{task}",
        f"benchmark:{benchmark}",
    }
    session.execute.assert_not_awaited()


async def test_a_draft_stream_without_a_base_task_names_no_task_subjects() -> None:
    """With no base task there is nothing to look up beyond the viewer and the draft."""
    draft_id = uuid4()

    subjects = await trial_stream_subjects(_db(), VIEWER, _resolved(draft_id=draft_id))

    assert subjects == {f"user:{VIEWER.user_id}", f"draft:{draft_id}"}


async def test_a_job_names_its_lineage_groups_benchmarks_trials_and_tasks() -> None:
    """Everything a read right rests on is named, the retry chain's tasks included."""
    job, parent, task = uuid4(), uuid4(), uuid4()
    run_group, attempt_group = uuid4(), uuid4()
    group_benchmark, task_benchmark = uuid4(), uuid4()
    session = _db(
        scalars={
            "run_group_jobs.group_id": [run_group],
            "run_group_attempt_executions.group_id": [attempt_group],
            "run_groups.custom_benchmark_id": [group_benchmark],
            "trials.trial_id": [FIRST_TRIAL, SECOND_TRIAL],
            "custom_benchmark_tasks.benchmark_id": [task_benchmark],
        },
        chain=[
            SimpleNamespace(job_id=job, task_id=task),
            SimpleNamespace(job_id=parent, task_id=None),
        ],
    )

    subjects = await trial_stream_subjects(session, VIEWER, _resolved(job))

    assert subjects == {
        f"user:{VIEWER.user_id}",
        f"job:{job}",
        f"job:{parent}",
        f"trial:{FIRST_TRIAL}",
        f"trial:{SECOND_TRIAL}",
        f"group:{run_group}",
        f"group:{attempt_group}",
        f"benchmark:{group_benchmark}",
        f"benchmark:{task_benchmark}",
        f"task:{task}",
    }


async def test_a_job_whose_chain_has_no_task_asks_for_no_task_subjects() -> None:
    """A lineage with no tasks names no `task:None` and reads no task benchmarks."""
    job = uuid4()
    session = _db(
        scalars={
            "run_group_jobs.group_id": [],
            "run_group_attempt_executions.group_id": [],
            "run_groups.custom_benchmark_id": [],
            "trials.trial_id": [],
        },
        chain=[SimpleNamespace(job_id=job, task_id=None)],
    )

    subjects = await trial_stream_subjects(session, VIEWER, _resolved(job))

    assert subjects == {f"user:{VIEWER.user_id}", f"job:{job}"}


def test_a_stream_hears_every_hint_until_it_names_its_subjects_then_only_those() -> (
    None
):
    """Hints are unscoped at first, and scoped to the identified subjects after."""
    with open_trial_stream_wakes(_request(), ["job:data"]) as wakes:
        key = wakes.key
        command_wakes.receive(None, 0, "auth", "job:anything")
        assert wakes.take_hint()

        wakes.identify({"job:mine"})
        command_wakes.receive(None, 0, "auth", "job:other")
        assert not wakes.take_hint()
        command_wakes.receive(None, 0, "auth", "job:mine")
        assert wakes.take_hint()
        assert not wakes.take_hint()

    assert key not in command_wakes.streams


def test_a_data_notice_wakes_only_the_stream_subscribed_to_its_subject() -> None:
    """A notice for another trial wakes nothing, and a closed stream is not woken."""
    with open_trial_stream_wakes(_request(), ["live_relay:job:trial"]) as wakes:
        worker_wakes.receive(None, 0, "ge_worker_queues", "live_relay:job:other")
        assert not wakes.data.is_set()
        worker_wakes.receive(None, 0, "ge_worker_queues", "live_relay:job:trial")
        assert wakes.data.is_set()
        wakes.data.clear()

    worker_wakes.receive(None, 0, "ge_worker_queues", "live_relay:job:trial")
    assert not wakes.data.is_set()


@pytest.mark.parametrize(
    ("listener", "listening"),
    [
        (None, True),
        (SimpleNamespace(connected=True), True),
        (SimpleNamespace(connected=False), False),
    ],
)
def test_a_stream_listens_unless_the_shared_listener_is_down(
    listener: Any, listening: bool
) -> None:
    """No listener configured counts as listening; a disconnected one does not."""
    with open_trial_stream_wakes(_request(listener), []) as wakes:
        assert wakes.listening() is listening


@pytest.mark.parametrize("fired", ["data", "hint", "also"])
async def test_a_stream_waits_for_data_a_hint_or_the_extra_future_then_cleans_up(
    fired: str,
) -> None:
    """Nothing fires, nothing returns; any one of the three ends the wait."""
    with open_trial_stream_wakes(_request(), ["job:wait"]) as wakes:
        also = asyncio.get_running_loop().create_future()
        waiting = asyncio.ensure_future(wakes.until_woken(also))
        await asyncio.sleep(0)
        assert not waiting.done()

        {
            "data": wakes.data.set,
            "hint": wakes.hint.set,
            "also": lambda: also.set_result(None),
        }[fired]()
        await asyncio.wait_for(waiting, 5)

    assert not asyncio.all_tasks() - {asyncio.current_task()}


async def test_a_wake_returns_only_after_the_waits_it_cancelled_have_ended() -> None:
    """Cancelled waits are awaited, so none is still pending when the wake returns."""
    with open_trial_stream_wakes(_request(), ["job:wait"]) as wakes:
        wakes.data.set()

        await wakes.until_woken()

        assert not asyncio.all_tasks() - {asyncio.current_task()}


async def test_a_resolved_stream_closes_its_relay_and_none_when_it_has_none() -> None:
    """Closing a resolved stream closes its relay; one with no relay closes quietly."""
    close = AsyncMock()
    store = cast(NamedObjectStore, SimpleNamespace(close=close))
    relay = RelayTrialStream(store=store, reader=_NothingPushed(), trial_name=TRIAL)

    await _resolved(relay=relay).aclose()
    await _resolved().aclose()

    close.assert_awaited_once_with()


def test_a_stream_with_no_trial_folder_has_no_authoritative_trajectory() -> None:
    """A relay stream reads from the bucket, so there is no file to read."""
    resolved = _resolved()

    assert resolved.authoritative_trajectory() is None
    assert resolved.authoritative_trajectory_state() == (
        TrajectoryAvailability.ABSENT,
        None,
    )


def test_the_authoritative_trajectory_is_read_for_the_streams_own_reference(
    tmp_path: Path,
) -> None:
    """A trajectory written for this stream is present; another's is refused."""
    trial_dir = tmp_path / TRIAL
    trial_dir.mkdir()
    document = {"schema_version": "ATIF-v1.7", "steps": []}
    mine = _resolved(trial_dir=trial_dir)
    write_authoritative(trial_dir, document, stream_ref=mine.meta.stream_ref)
    other = _resolved(trial_dir=trial_dir)

    assert mine.authoritative_trajectory() == document
    assert mine.authoritative_trajectory_state() == (
        TrajectoryAvailability.PRESENT,
        document,
    )
    assert other.authoritative_trajectory() is None
    assert other.authoritative_trajectory_state() == (
        TrajectoryAvailability.REFUSED,
        None,
    )


def test_a_trial_folder_without_a_trajectory_reports_it_absent(tmp_path: Path) -> None:
    """A folder with no trajectory.json reports absent, not refused."""
    trial_dir = tmp_path / TRIAL
    trial_dir.mkdir()

    state = _resolved(trial_dir=trial_dir).authoritative_trajectory_state()

    assert state == (TrajectoryAvailability.ABSENT, None)


REMOTE_LANE = min(REMOTE_PHASE_LANES)
LOCAL_LANE = min(LOCAL_SHIP_LANES)
#: What each finished job status streams as, once nothing live is left.
FINISHES = [
    (RunStatus.SUCCEEDED, LiveStreamState.COMPLETE),
    (RunStatus.FAILED, LiveStreamState.FAILED),
    (RunStatus.CANCELLED, LiveStreamState.CANCELLED),
]


def _trial(**fields: Any) -> Trial:
    """A trial named `TRIAL`, `fields` overriding the defaults."""
    return Trial(
        **{
            "trial_id": uuid4(),
            "trial_name": TRIAL,
            "submitted_by": "owner",
            "agent_name": "codex",
            **fields,
        }
    )


def _attempt(
    owner: str = "owner", outcome: str = "failed", failure: Any = None
) -> Trial:
    """A trial whose harbor payload records an attempt *outcome* and *failure*."""
    payload: dict[str, Any] = {ATTEMPT_OUTCOME_KEY: outcome}
    if failure is not None:
        payload[ATTEMPT_FAILURE_KEY] = failure
    return _trial(submitted_by=owner, harbor_payload=payload)


def _stored_job(
    *, status: RunStatus = RunStatus.RUNNING, lane: str = REMOTE_LANE
) -> JobSubmission:
    """The viewer's job on *lane*, with an output folder."""
    job = _job(owner=VIEWER.user_id)
    job.status, job.environment, job.output_dir = status, lane, "out"
    return job


def _store() -> Any:
    """A bucket client that can only be closed."""
    return SimpleNamespace(close=AsyncMock())


def _opener(store: Any) -> Any:
    """A relay-store opener that has a bucket only for the live relay phase."""

    async def opener(job: Any, phase: str) -> Any:
        """The *store* for the live phase, else no bucket."""
        return store if phase == LIVE_RELAY_PHASE else None

    return opener


def _reader_answering(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    """Make relay readers answer `meta` with *answer*, raising it if it is an error."""
    raised = answer if isinstance(answer, BaseException) else None
    reader = SimpleNamespace(meta=AsyncMock(return_value=answer, side_effect=raised))

    def reader_for(store: Any, *, job_id: Any, phase: str) -> Any:
        """The reader, only for the live relay phase."""
        assert phase == LIVE_RELAY_PHASE
        return reader

    monkeypatch.setattr(trial_stream, "LiveRelayReader", reader_for)


def test_a_failed_attempt_streams_failed_and_hides_its_message_from_strangers() -> None:
    """Everyone sees the failure's code; only its owner sees the message."""
    trial = _attempt(failure={"code": "oom", "message": "path /srv/x"})

    assert _attempt_failure(trial, VIEWER) == {"code": "oom"}
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"] == "path /srv/x"


def test_the_owner_of_a_failed_attempt_sees_its_message() -> None:
    """The owner reads the bounded detail, as on the trial read."""
    failure = {"code": "oom", "message": "path /srv/x"}

    assert (
        _attempt_failure(_attempt(VIEWER.user_id, failure=failure), VIEWER) == failure
    )


@pytest.mark.parametrize("failure", [None, "boom", ["oom"]])
def test_a_failed_attempt_with_no_detail_streams_the_bare_failed_code(
    failure: Any,
) -> None:
    """A failure that recorded no detail object still streams as failed."""
    # Review finding shown invalid: the router tests `failure is not None`, and every
    # writer stores `AttemptFailure.projection()`, which always has a `code`, so no
    # stored failure is message-only, and an empty view would still stream as failed.
    assert _attempt_failure(_attempt(failure=failure), VIEWER) == {"code": "failed"}


@pytest.mark.parametrize(
    "trial",
    [
        None,
        _trial(harbor_payload=None),
        _trial(harbor_payload="failed"),
        _trial(harbor_payload={}),
        _attempt(outcome="succeeded", failure={"code": "oom"}),
    ],
    ids=["no trial", "no payload", "payload not a dict", "no outcome", "succeeded"],
)
def test_an_attempt_that_did_not_fail_streams_no_failure(trial: Trial | None) -> None:
    """Only a recorded failed outcome closes the stream as failed."""
    assert _attempt_failure(trial, VIEWER) is None


async def test_the_attempt_failure_is_reread_by_trial_id() -> None:
    """Ingest can commit after resolve, so the failure is read from the row again."""
    trial = _attempt(failure={"code": "oom"})
    session = _db(get={Trial: trial})

    assert await current_attempt_failure(session, trial.trial_id, VIEWER) == {
        "code": "oom"
    }
    assert session.get.await_args.args == (Trial, trial.trial_id)


async def test_a_trial_that_is_gone_has_no_attempt_failure() -> None:
    """A trial deleted since resolve reports no failure."""
    assert (
        await current_attempt_failure(_db(get={Trial: None}), uuid4(), VIEWER) is None
    )


@pytest.mark.parametrize(("status", "state"), FINISHES)
def test_a_finished_job_closes_its_stream_from_the_trial_row(
    status: RunStatus, state: LiveStreamState
) -> None:
    """Nothing live is left, so the stream is the trial's row and ends at once."""
    job, trial = _stored_job(status=status), _attempt(failure={"code": "oom"})
    draft, task, requested = uuid4(), uuid4(), uuid4()

    resolved = _finished_from_database(job, trial, VIEWER, draft, task, requested)

    assert resolved is not None
    assert (resolved.meta.state, resolved.meta.trial_id) == (state, trial.trial_id)
    assert resolved.meta.stream_ref == make_stream_ref(job.job_id, TRIAL)
    assert (resolved.job_id, resolved.trial_name, resolved.trial_dir) == (
        job.job_id,
        TRIAL,
        None,
    )
    assert (resolved.draft_id, resolved.task_id, resolved.authorization_trial_id) == (
        draft,
        task,
        requested,
    )
    assert resolved.attempt_failure == {"code": "oom"}
    assert resolved.relay is not None and resolved.relay.trial_name == TRIAL
    assert isinstance(resolved.relay.reader, _NothingPushed)


def test_a_finished_trial_with_no_agent_streams_an_empty_agent_name() -> None:
    """The meta needs an agent name, and a trial that has none gets an empty one."""
    job = _stored_job(status=RunStatus.SUCCEEDED)

    resolved = _finished_from_database(
        job, _trial(agent_name=None), VIEWER, None, None, None
    )

    assert resolved is not None and resolved.meta.agent_name == ""


@pytest.mark.parametrize("status", [RunStatus.PENDING, RunStatus.RUNNING])
def test_a_job_that_is_still_running_has_no_finished_stream(status: RunStatus) -> None:
    """Only a terminal job closes from the database, not a pending or running one."""
    # Review finding shown invalid: RunStatus has five members and each is covered, the
    # terminal three by FINISHES; a list derived from `_TERMINAL_STATE` would let a
    # wrong table drop its own row from this check.
    job = _stored_job(status=status)

    assert _finished_from_database(job, _trial(), VIEWER, None, None, None) is None


@pytest.mark.parametrize(
    ("entry", "present"),
    [(None, False), ("missing", False), ("plain-file", False), ("run", True)],
)
def test_a_local_run_folder_is_present_only_while_it_is_a_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: str | None, present: bool
) -> None:
    """A lane with no folder, a missing path or a plain file holds no live output."""
    (tmp_path / "run").mkdir()
    (tmp_path / "plain-file").write_text("")
    found = tmp_path / entry if entry else None
    monkeypatch.setattr(trial_stream, "local_run_folder", lambda job: found)

    assert _local_output_present(_stored_job()) is present


async def test_a_job_with_no_relay_store_has_no_relay() -> None:
    """No store handed in means the lane has no relay to open."""
    assert await _open_relay(None, _stored_job(), TRIAL) is None


async def test_a_lane_that_has_no_relay_never_opens_one() -> None:
    """A local lane pushes nothing to a bucket, so no store is asked for."""
    opener = AsyncMock(side_effect=AssertionError("a local lane has no relay"))

    assert await _open_relay(opener, _stored_job(lane=LOCAL_LANE), TRIAL) is None


async def test_a_lane_whose_bucket_is_not_open_has_no_relay() -> None:
    """No bucket for the live phase means there is nothing to read."""
    assert await _open_relay(AsyncMock(return_value=None), _stored_job(), TRIAL) is None


async def test_a_relay_with_nothing_pushed_for_the_trial_is_closed_and_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shipped tree answers when the bucket holds nothing under this name."""
    store = _store()
    _reader_answering(monkeypatch, None)

    assert await _open_relay(_opener(store), _stored_job(), TRIAL) is None
    store.close.assert_awaited_once()


@pytest.mark.parametrize("error", [OSError("bucket down"), asyncio.CancelledError()])
async def test_a_relay_whose_meta_read_fails_is_closed_as_the_error_leaves(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """A failed or cancelled read does not leak the bucket client."""
    store = _store()
    _reader_answering(monkeypatch, error)

    with pytest.raises(type(error)):
        await _open_relay(_opener(store), _stored_job(), TRIAL)

    store.close.assert_awaited_once()


async def test_a_relay_with_a_pushed_meta_is_returned_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay streams from the job's bucket under the trial's pushed name."""
    job, store = _stored_job(), _store()
    pushed = _meta(job.job_id)
    _reader_answering(monkeypatch, pushed)

    opened = await _open_relay(_opener(store), job, TRIAL)

    assert opened is not None
    relay, meta = opened
    assert (meta, relay.store, relay.trial_name, relay.closed) == (
        pushed,
        store,
        TRIAL,
        False,
    )
    store.close.assert_not_awaited()


def _stored_tree(
    monkeypatch: pytest.MonkeyPatch,
    *,
    meta: LiveStreamMeta | bytes | None,
    steps: bytes | None = None,
    opens_for: tuple[UUID, str, str],
) -> Any:
    """A stored tree that opens only for the trial id, name and agent in *opens_for*."""
    artifacts = SimpleNamespace(aclose=AsyncMock(), opens=0)
    controls = {
        "meta.json": meta.model_dump_json().encode()
        if isinstance(meta, LiveStreamMeta)
        else meta,
        "steps.jsonl": steps,
    }

    async def opened(
        located: Any,
        *,
        trial_id: UUID,
        trial_name: str,
        agent_name: str,
        before_io: Any,
    ) -> Any:
        """The artifacts, only for the trial the stream names."""
        if (trial_id, trial_name, agent_name) != opens_for or before_io is None:
            return None
        artifacts.opens += 1
        return artifacts

    monkeypatch.setattr(trial_stream, "open_job_trial", opened)
    monkeypatch.setattr(
        trial_stream, "read_live_control", lambda _, name: controls[name]
    )
    return artifacts


LOCATED: Any = SimpleNamespace(local=None)
STEPS = b'{"step_id":1,"text":"a"}\n{"step_id":2,"text":"b"}\n'


async def test_a_stored_tree_that_is_not_there_has_no_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job whose tree cannot be opened holds nothing to replay."""
    job_id = uuid4()
    _stored_tree(monkeypatch, meta=_meta(job_id), opens_for=(uuid4(), TRIAL, ""))

    assert await _stored_stream(_db(), LOCATED, job_id, TRIAL, None, None) is None


async def test_a_stored_stream_is_the_trees_meta_and_its_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream bound to this trial replays from the tree, which is then closed."""
    job_id = uuid4()
    meta = _meta(job_id)
    artifacts = _stored_tree(
        monkeypatch, meta=meta, steps=STEPS, opens_for=(job_id, TRIAL, "")
    )

    stored = await _stored_stream(_db(), LOCATED, job_id, TRIAL, None, None)

    assert stored == (meta, [{"step_id": 1, "text": "a"}, {"step_id": 2, "text": "b"}])
    artifacts.aclose.assert_awaited_once()


async def test_a_stored_stream_opens_the_tree_for_the_ingested_trial_and_its_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A known trial opens by its own id and agent, not the job's id and no agent."""
    job_id, trial = uuid4(), _trial(agent_name="codex")
    meta = _meta(job_id)
    _stored_tree(monkeypatch, meta=meta, opens_for=(trial.trial_id, TRIAL, "codex"))

    stored = await _stored_stream(_db(), LOCATED, job_id, TRIAL, trial, None)

    assert stored == (meta, [])


async def test_a_stored_stream_with_no_step_file_replays_no_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tree whose steps file is absent still names the stream, with no steps."""
    job_id = uuid4()
    meta = _meta(job_id)
    _stored_tree(monkeypatch, meta=meta, opens_for=(job_id, TRIAL, ""))

    stored = await _stored_stream(_db(), LOCATED, job_id, TRIAL, None, None)

    assert stored == (meta, [])


async def test_a_stored_stream_for_a_trial_id_ref_is_the_tree_that_records_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial-id reference is served by the tree whose meta names that trial."""
    job_id, trial_id = uuid4(), uuid4()
    meta = _meta(job_id).model_copy(update={"trial_id": trial_id})
    _stored_tree(monkeypatch, meta=meta, opens_for=(job_id, TRIAL, ""))

    stored = await _stored_stream(_db(), LOCATED, job_id, TRIAL, None, trial_id)

    assert stored == (meta, [])


@pytest.mark.parametrize(
    "break_meta",
    [
        lambda meta: None,
        lambda meta: b"not json",
        lambda meta: meta.model_copy(
            update={"stream_ref": make_stream_ref(uuid4(), TRIAL)}
        ),
        lambda meta: meta.model_copy(update={"trial_name": "other__abc1234"}),
    ],
    ids=["no meta", "not json", "another job's stream", "another trial's name"],
)
async def test_a_stored_tree_that_does_not_name_this_stream_has_none(
    monkeypatch: pytest.MonkeyPatch, break_meta: Any
) -> None:
    """A tree whose meta is missing, corrupt or for another stream replays nothing."""
    job_id = uuid4()
    artifacts = _stored_tree(
        monkeypatch,
        meta=break_meta(_meta(job_id)),
        steps=STEPS,
        opens_for=(job_id, TRIAL, ""),
    )

    assert await _stored_stream(_db(), LOCATED, job_id, TRIAL, None, None) is None
    artifacts.aclose.assert_awaited_once()


@pytest.mark.parametrize("recorded", [uuid4(), None])
async def test_a_stored_tree_of_another_trial_has_no_stream_for_a_trial_id_ref(
    monkeypatch: pytest.MonkeyPatch, recorded: UUID | None
) -> None:
    """A trial-id reference is refused by a tree that records another or no trial."""
    job_id = uuid4()
    meta = _meta(job_id).model_copy(update={"trial_id": recorded})
    artifacts = _stored_tree(monkeypatch, meta=meta, opens_for=(job_id, TRIAL, ""))

    assert await _stored_stream(_db(), LOCATED, job_id, TRIAL, None, uuid4()) is None
    artifacts.aclose.assert_awaited_once()


DOCUMENT = {"steps": [{"step_id": 1, "message": "secret-token"}]}


def _sealed_tree(
    monkeypatch: pytest.MonkeyPatch,
    *,
    opens_for: dict[str, Any],
    document: Any = DOCUMENT,
    scrub: Any = None,
) -> Any:
    """Patch the final-trajectory collaborators; the tree opens only for *opens_for*."""
    artifacts = SimpleNamespace(
        aclose=AsyncMock(), trial_dir=Path("trial"), tree="tree"
    )
    stream_ref = opens_for.pop("stream_ref")

    async def credentials(session: Any, secrets: Any, job: Any) -> Any:
        """A scrubber that masks the run's secret token."""
        return (lambda text: text.replace("secret-token", "[redacted]")), "fingerprint"

    async def opened(session: Any, job: Any, **given: Any) -> Any:
        """The artifacts, only for exactly the trial, name, agent and phases asked."""
        wanted = {**opens_for, "before_io": session.close}
        return artifacts if given == wanted else None

    def sealed(tree: Any, *, stream_ref: str) -> Any:
        """The document, only for the stream ref built from the trial's own name."""
        return document if stream_ref == expected else None

    def scrubbed(source: Any, scrubber: Any) -> Any:
        """The source with the run's secrets masked, or the *scrub* failure."""
        if scrub is not None:
            raise scrub
        return {
            "steps": [{**s, "message": scrubber(s["message"])} for s in source["steps"]]
        }

    async def projected(
        session: Any, trial_id: Any, agent_name: Any, compute: Any, scrubber: Any
    ) -> Any:
        """A projection holding the trial id, agent, fold and scrubbed token."""
        return (trial_id, agent_name, compute(), scrubber("secret-token"))

    expected = stream_ref
    monkeypatch.setattr(trial_stream, "credential_scrubber", credentials)
    monkeypatch.setattr(trial_stream, "resolve_job_trial", opened)
    monkeypatch.setattr(trial_stream, "read_sealed_trajectory", sealed)
    monkeypatch.setattr(trial_stream, "scrub_structure", scrubbed)
    monkeypatch.setattr(trial_stream, "projected_transcript", projected)
    monkeypatch.setattr(
        trial_stream,
        "project_single_step_transcript",
        lambda trial_dir, agent, tree: ("projection", trial_dir, agent, tree),
    )
    return artifacts


def _never_ingested(job: JobSubmission) -> dict[str, Any]:
    """What a trial that was never ingested opens with: the agent tree, by job id."""
    return {
        "trial_id": job.job_id,
        "trial_name": TRIAL,
        "agent_name": "codex",
        "phases": (LIVE_RELAY_PHASE,),
        "stream_ref": make_stream_ref(job.job_id, TRIAL),
    }


async def _final(
    session: Any, resolved: ResolvedTrialStream, **kwargs: Any
) -> tuple[TrajectoryAvailability, Any, Any]:
    """`relay_final_trajectory` for *resolved* with no secrets to look up."""
    return await relay_final_trajectory(
        session, resolved, secrets=SimpleNamespace(), **kwargs
    )


async def test_a_never_ingested_trial_reads_its_final_document_from_the_agent_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The document is the agent tree's, scrubbed, with its projection and a commit."""
    job = _job()
    artifacts = _sealed_tree(monkeypatch, opens_for=_never_ingested(job))
    session = _db(get={JobSubmission: job})
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    availability, document, projection = await _final(session, resolved)

    assert availability is TrajectoryAvailability.PRESENT
    assert document == {"steps": [{"step_id": 1, "message": "[redacted]"}]}
    assert projection == (
        None,
        "codex",
        ("projection", Path("trial"), "codex", "tree"),
        "[redacted]",
    )
    session.commit.assert_awaited_once()
    artifacts.aclose.assert_awaited_once()


async def test_an_ingested_trial_reads_its_final_document_from_its_own_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ingested trial opens by its own id and name, in every phase."""
    job, trial = _job(), _trial(trial_name="widget__ingested")
    artifacts = _sealed_tree(
        monkeypatch,
        opens_for={
            "trial_id": trial.trial_id,
            "trial_name": "widget__ingested",
            "agent_name": "codex",
            "phases": None,
            "stream_ref": make_stream_ref(job.job_id, "widget__ingested"),
        },
    )
    session = _db(get={JobSubmission: job, Trial: trial})
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    availability, document, projection = await _final(
        session, resolved, trial_id=trial.trial_id
    )

    assert availability is TrajectoryAvailability.PRESENT
    assert document is not None and projection[0] == trial.trial_id
    artifacts.aclose.assert_awaited_once()


async def test_a_trial_id_with_no_row_reads_the_never_ingested_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial id whose row is gone reads like a trial that was never ingested."""
    job = _job()
    _sealed_tree(monkeypatch, opens_for=_never_ingested(job))
    session = _db(get={JobSubmission: job, Trial: None})
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    availability, _, _ = await _final(session, resolved, trial_id=uuid4())

    assert availability is TrajectoryAvailability.PRESENT


async def test_the_output_lease_goes_to_the_tree_it_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's lease options reach the resolver that opens the stored tree."""
    job = _job()
    _sealed_tree(
        monkeypatch, opens_for={**_never_ingested(job), "output_dir_copy": False}
    )
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    availability, _, _ = await _final(
        _db(get={JobSubmission: job}), resolved, output_dir_copy=False
    )

    assert availability is TrajectoryAvailability.PRESENT


@pytest.mark.parametrize("job_row", [None, "job"], ids=["no job", "no trial name"])
async def test_a_stream_with_no_job_or_trial_name_has_no_final_document(
    job_row: str | None,
) -> None:
    """Nothing can be opened for a job that is gone or a stream with no trial name."""
    job = _job()
    resolved = _resolved(job.job_id, trial_name=TRIAL if job_row is None else None)

    result = await _final(_db(get={JobSubmission: job if job_row else None}), resolved)

    assert result == (TrajectoryAvailability.ABSENT, None, None)


async def test_a_run_with_no_exact_scrubber_withholds_its_final_document(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No exact scrub means no document; the failure is logged and no tree is opened."""
    job = _job()

    async def broken(session: Any, secrets: Any, job: Any) -> Any:
        """A scrubber that cannot be built."""
        raise RuntimeError("vault down")

    async def never(*_: Any, **__: Any) -> Any:
        """A tree that must not be opened."""
        raise AssertionError("opened a tree with no scrubber")

    monkeypatch.setattr(trial_stream, "credential_scrubber", broken)
    monkeypatch.setattr(trial_stream, "resolve_job_trial", never)
    resolved = _resolved(job.job_id, trial_name=TRIAL)

    with caplog.at_level("WARNING"):
        result = await _final(_db(get={JobSubmission: job}), resolved)

    assert result == (TrajectoryAvailability.REFUSED, None, None)
    assert str(job.job_id) in caplog.text


@pytest.mark.parametrize(
    ("error", "availability"),
    [
        (LaneOutputUnavailable("bucket"), TrajectoryAvailability.REFUSED),
        (OSError("gone"), TrajectoryAvailability.ABSENT),
        (ValueError("bad name"), TrajectoryAvailability.ABSENT),
    ],
    ids=["lane output unavailable", "os error", "value error"],
)
async def test_a_tree_that_cannot_be_opened_is_refused_or_absent(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    availability: TrajectoryAvailability,
) -> None:
    """An unavailable lane output refuses the document; a bad path or name leaves
    it absent."""
    job = _job()
    _sealed_tree(monkeypatch, opens_for=_never_ingested(job))

    async def failing(*_: Any, **__: Any) -> Any:
        """A resolver that fails with *error*."""
        raise error

    monkeypatch.setattr(trial_stream, "resolve_job_trial", failing)
    resolved = _resolved(job.job_id, trial_name=TRIAL)

    result = await _final(_db(get={JobSubmission: job}), resolved)

    assert result == (availability, None, None)


async def test_a_trial_with_no_stored_tree_has_no_final_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tree that does not open for this trial leaves the document absent."""
    job = _job()
    _sealed_tree(monkeypatch, opens_for={**_never_ingested(job), "agent_name": "other"})
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    result = await _final(_db(get={JobSubmission: job}), resolved)

    assert result == (TrajectoryAvailability.ABSENT, None, None)


@pytest.mark.parametrize(
    ("document", "scrub", "availability"),
    [
        (None, None, TrajectoryAvailability.ABSENT),
        (DOCUMENT, RuntimeError("scrub failed"), TrajectoryAvailability.REFUSED),
        (["not", "a", "dict"], None, TrajectoryAvailability.REFUSED),
    ],
    ids=["no document", "scrub fails", "document is not an object"],
)
async def test_a_document_that_cannot_be_scrubbed_never_leaves_and_the_tree_closes(
    monkeypatch: pytest.MonkeyPatch,
    document: Any,
    scrub: Exception | None,
    availability: TrajectoryAvailability,
) -> None:
    """No content leaves for an absent, unscrubbable or malformed document."""
    job = _job()
    artifacts = _sealed_tree(
        monkeypatch, opens_for=_never_ingested(job), document=document, scrub=scrub
    )
    if isinstance(document, list):
        monkeypatch.setattr(trial_stream, "scrub_structure", lambda source, _: source)
    session = _db(get={JobSubmission: job})
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    result = await _final(session, resolved)

    assert result == (availability, None, None)
    session.commit.assert_not_awaited()
    artifacts.aclose.assert_awaited_once()


STORAGE: Any = object()
LANE_STORAGE: Any = object()


def _world(
    job: JobSubmission,
    trial: Trial | None = None,
    *,
    named: Trial | None = None,
    relayed: tuple[UUID, ...] = (),
) -> Any:
    """A session for *job* that holds the trial a UUID names, the trial found by
    name and the relayed trial ids."""
    return _db(
        get={JobSubmission: job, Trial: trial},
        scalar={**CLEAR, "job_submissions.status": job.status, "trials": named},
        scalars={"trials.trial_id": relayed},
    )


async def _resolve(
    session: Any, reference: str, *, store: Any = None
) -> ResolvedTrialStream | None:
    """`resolve_trial_stream` as the viewer, with a relay opener returning *store*."""
    return await resolve_trial_stream(
        session,
        VIEWER,
        reference,
        storage=STORAGE,
        lane_output_storage=LANE_STORAGE,
        live_relay_store=None if store is None else _opener(store),
    )


def _located(monkeypatch: pytest.MonkeyPatch, located: Any) -> None:
    """Locate the job's output as *located* for the test's storages and trial name."""

    async def reference(
        session: Any,
        job: Any,
        *,
        default_storage: Any,
        lane_output_storage: Any,
        trial_name: str,
        **_: Any,
    ) -> Any:
        """The output, only for the storages handed in and this trial's name."""
        asked = (default_storage, lane_output_storage, trial_name)
        return located if asked == (STORAGE, LANE_STORAGE, TRIAL) else None

    monkeypatch.setattr(trial_stream, "job_output_reference", reference)


def _folder(monkeypatch: pytest.MonkeyPatch, folder: Path | None) -> None:
    """Make every job's local run folder *folder*."""
    monkeypatch.setattr(trial_stream, "local_run_folder", lambda job: folder)


async def test_a_garbage_reference_resolves_to_nothing() -> None:
    """A garbage reference is refused before any row is read."""
    # Review finding shown invalid: `_db()` holds no rows, so any get, scalar or
    # scalars read raises KeyError and fails this test.
    assert await _resolve(_db(), "not-a-reference") is None


@pytest.mark.parametrize("row", [None, "no job"], ids=["no trial", "trial with no job"])
async def test_a_uuid_with_no_trial_or_no_job_resolves_to_nothing(
    row: str | None,
) -> None:
    """An unknown trial or one whose job is gone is refused alike."""
    trial = None if row is None else _trial(job_id=None)

    assert await _resolve(_db(get={Trial: trial}), str(uuid4())) is None


@pytest.mark.parametrize("case", ["no output dir", "no job"])
async def test_a_job_that_is_gone_or_has_no_output_folder_resolves_to_nothing(
    case: str,
) -> None:
    """A missing job, or one that never had an output folder, is refused."""
    job = _stored_job()
    job.output_dir = None
    stored = None if case == "no job" else job

    assert (
        await _resolve(
            _db(get={JobSubmission: stored}), make_stream_ref(uuid4(), TRIAL)
        )
        is None
    )


async def test_a_private_job_of_another_user_resolves_to_nothing() -> None:
    """A stranger gets the same refusal as a missing stream, and no bucket is opened."""
    job = _stored_job()
    job.submitted_by = "owner"
    job.harbor_job_config = {"owner_only": True}
    store = _store()

    resolved = await _resolve(
        _world(job), make_stream_ref(job.job_id, TRIAL), store=store
    )

    assert resolved is None
    store.close.assert_not_awaited()


async def test_a_pushed_stream_resolves_to_its_relay_with_the_ids_the_database_adds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay stays open, with the trial id and failure the database adds."""
    job, store = _stored_job(), _store()
    trial = _attempt(VIEWER.user_id, failure={"code": "oom", "message": "disk"})
    _reader_answering(monkeypatch, _meta(job.job_id))
    session = _world(job, trial, relayed=(trial.trial_id,))

    resolved = await _resolve(session, make_stream_ref(job.job_id, TRIAL), store=store)

    assert resolved is not None
    assert resolved.meta.trial_id == trial.trial_id
    assert resolved.meta.state is LiveStreamState.RUNNING
    assert (resolved.trial_dir, resolved.trial_name, resolved.task_id) == (
        None,
        TRIAL,
        job.task_id,
    )
    assert resolved.authorization_trial_id is None
    assert resolved.attempt_failure == {"code": "oom", "message": "disk"}
    assert resolved.relay is not None and resolved.relay.store is store
    store.close.assert_not_awaited()


@pytest.mark.parametrize(("status", "state"), FINISHES)
async def test_a_pushed_stream_of_a_finished_job_streams_the_jobs_final_state(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, state: LiveStreamState
) -> None:
    """The VM never sees the job end, so the database's status closes the stream."""
    job, store = _stored_job(status=status), _store()
    _reader_answering(monkeypatch, _meta(job.job_id))

    resolved = await _resolve(
        _world(job), make_stream_ref(job.job_id, TRIAL), store=store
    )

    assert resolved is not None and resolved.meta.state is state


async def test_a_pushed_stream_of_another_job_is_refused_and_its_relay_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bucket meta that names another job's stream is refused, closing the relay."""
    job, store = _stored_job(), _store()
    _reader_answering(monkeypatch, _meta(uuid4()))

    resolved = await _resolve(
        _world(job), make_stream_ref(job.job_id, TRIAL), store=store
    )

    assert resolved is None
    store.close.assert_awaited_once()


async def test_a_uuid_reference_streams_the_trial_it_names_from_the_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial-id reference is served by that trial's relay, authorized by its id."""
    job, store = _stored_job(), _store()
    trial = _trial(job_id=job.job_id, submitted_by=VIEWER.user_id)
    _reader_answering(monkeypatch, _meta(job.job_id))

    resolved = await _resolve(
        _world(job, trial, relayed=(trial.trial_id,)), str(trial.trial_id), store=store
    )

    assert resolved is not None
    assert resolved.authorization_trial_id == trial.trial_id
    assert resolved.meta.trial_id == trial.trial_id
    store.close.assert_not_awaited()


async def test_a_uuid_reference_the_relay_says_is_another_trial_is_refused_and_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pushed stream of a different trial is refused for a trial-id reference."""
    job, store = _stored_job(), _store()
    trial = _trial(job_id=job.job_id, submitted_by=VIEWER.user_id)
    _reader_answering(monkeypatch, _meta(job.job_id))

    resolved = await _resolve(
        _world(job, trial, relayed=(uuid4(),)), str(trial.trial_id), store=store
    )

    assert resolved is None
    store.close.assert_awaited_once()


async def test_a_uuid_reference_streams_the_agent_name_the_trial_was_ingested_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-VM trial's stream is read under the agent trial name its row recorded."""
    job, store = _stored_job(), _store()
    trial = _trial(
        job_id=job.job_id,
        submitted_by=VIEWER.user_id,
        harbor_payload={AGENT_TRIAL_NAME_KEY: "agent__abc1234"},
    )
    meta = _meta(job.job_id).model_copy(
        update={
            "trial_name": "agent__abc1234",
            "stream_ref": make_stream_ref(job.job_id, "agent__abc1234"),
        }
    )
    _reader_answering(monkeypatch, meta)

    resolved = await _resolve(
        _world(job, trial, relayed=(trial.trial_id,)), str(trial.trial_id), store=store
    )

    assert resolved is not None and resolved.trial_name == "agent__abc1234"


@pytest.mark.parametrize(("status", "state"), FINISHES)
async def test_a_batch_trial_with_nothing_pushed_closes_from_its_row(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, state: LiveStreamState
) -> None:
    """A finished batch job whose bucket holds nothing streams from its row at once."""
    job, store = _stored_job(status=status), _store()
    trial = _trial(submitted_by=VIEWER.user_id)
    _reader_answering(monkeypatch, None)

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL), store=store
    )

    assert resolved is not None
    assert (resolved.meta.state, resolved.meta.trial_id) == (state, trial.trial_id)
    store.close.assert_awaited_once()


async def test_a_local_trial_whose_folder_is_gone_closes_from_its_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A local lane whose folder is already shipped is read from the database."""
    job = _stored_job(status=RunStatus.SUCCEEDED, lane=LOCAL_LANE)
    trial = _trial(submitted_by=VIEWER.user_id)
    _folder(monkeypatch, tmp_path / "shipped")

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is not None
    assert resolved.meta.state is LiveStreamState.COMPLETE
    assert resolved.relay is not None


async def test_a_local_trial_whose_folder_is_still_here_reads_the_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A finished local job whose folder is still on this host is streamed from it."""
    job = _stored_job(status=RunStatus.SUCCEEDED, lane=LOCAL_LANE)
    _folder(monkeypatch, tmp_path)
    _located(monkeypatch, SimpleNamespace(local=tmp_path))
    meta = _meta(job.job_id)
    monkeypatch.setattr(
        trial_stream, "safe_trial_directory", lambda root, name: root / name
    )
    monkeypatch.setattr(trial_stream, "read_meta", lambda trial_dir: meta)

    named = _trial(submitted_by=VIEWER.user_id)

    resolved = await _resolve(
        _world(job, named=named), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is not None
    assert (resolved.trial_dir, resolved.run_folder) == (tmp_path / TRIAL, tmp_path)
    assert resolved.meta == meta and resolved.relay is None


async def test_a_batch_job_without_a_relay_opener_is_not_closed_from_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no relay opener a batch lane is not known empty, so no row closes it."""
    job = _stored_job(status=RunStatus.SUCCEEDED)
    trial = _trial(submitted_by=VIEWER.user_id)
    _located(monkeypatch, None)

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is None


async def test_a_running_batch_trial_with_nothing_pushed_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job that has not finished may still push, so its row does not close it."""
    job, store = _stored_job(status=RunStatus.RUNNING), _store()
    trial = _trial(submitted_by=VIEWER.user_id)
    _reader_answering(monkeypatch, None)
    _located(monkeypatch, LOCATED)
    _stored_tree(
        monkeypatch, meta=_meta(job.job_id), opens_for=(trial.trial_id, TRIAL, "codex")
    )

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL), store=store
    )

    assert resolved is not None and resolved.meta.state is LiveStreamState.RUNNING
    store.close.assert_awaited_once()


async def test_a_batch_trial_with_no_row_or_tree_resolves_to_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No push, no trial row and no stored tree: there is nothing to stream."""
    job, store = _stored_job(status=RunStatus.SUCCEEDED), _store()
    _reader_answering(monkeypatch, None)
    _located(monkeypatch, None)

    resolved = await _resolve(
        _world(job), make_stream_ref(job.job_id, TRIAL), store=store
    )

    assert resolved is None


async def test_a_stored_tree_is_replayed_once_with_the_trials_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finished trial's stored steps replay from its tree, ending in its failure."""
    job = _stored_job(status=RunStatus.FAILED)
    trial = _attempt(VIEWER.user_id, failure={"code": "oom", "message": "disk"})
    meta = _meta(job.job_id)
    _located(monkeypatch, LOCATED)
    artifacts = _stored_tree(
        monkeypatch,
        meta=meta,
        steps=STEPS,
        opens_for=(trial.trial_id, TRIAL, "codex"),
    )

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is not None and resolved.relay is not None
    steps, _ = await resolved.relay.reader.steps(TRIAL, after_sequence=0, after_step=0)
    assert [step["step_id"] for step in steps] == [1, 2]
    assert resolved.meta == meta
    assert resolved.attempt_failure == {"code": "oom", "message": "disk"}
    assert resolved.trial_dir is None
    assert artifacts.opens == 1
    artifacts.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "state"),
    [
        (RunStatus.SUCCEEDED, LiveStreamState.COMPLETE),
        (RunStatus.RUNNING, None),
    ],
    ids=["finished job", "running job"],
)
async def test_a_stored_tree_that_does_not_name_the_stream_falls_back_to_the_row(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, state: LiveStreamState | None
) -> None:
    """A tree that lacks the stream closes from the row once the job is over."""
    job = _stored_job(status=status)
    trial = _trial(submitted_by=VIEWER.user_id)
    _located(monkeypatch, LOCATED)
    _stored_tree(monkeypatch, meta=None, opens_for=(trial.trial_id, TRIAL, "codex"))

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert (resolved.meta.state if resolved else None) is state


async def test_a_stored_tree_with_no_trial_row_and_no_stream_resolves_to_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream the tree does not hold and the database has no trial for is refused."""
    job = _stored_job(status=RunStatus.SUCCEEDED)
    _located(monkeypatch, LOCATED)
    _stored_tree(monkeypatch, meta=None, opens_for=(job.job_id, TRIAL, ""))

    assert await _resolve(_world(job), make_stream_ref(job.job_id, TRIAL)) is None


async def test_a_job_with_no_stored_output_resolves_to_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job whose output cannot be located has no stream."""
    job = _stored_job(status=RunStatus.RUNNING)
    _located(monkeypatch, None)

    assert await _resolve(_world(job), make_stream_ref(job.job_id, TRIAL)) is None


@pytest.mark.parametrize("error", [OSError("gone"), ValueError("escapes")])
async def test_a_trial_folder_that_cannot_be_opened_safely_resolves_to_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception
) -> None:
    """A symlinked, escaping or unreadable trial folder is refused, not read."""
    job = _stored_job(status=RunStatus.RUNNING, lane=LOCAL_LANE)
    _located(monkeypatch, SimpleNamespace(local=tmp_path))

    def unsafe(root: Path, name: str) -> Path:
        """A folder check that fails with *error*."""
        raise error

    monkeypatch.setattr(trial_stream, "safe_trial_directory", unsafe)

    assert await _resolve(_world(job), make_stream_ref(job.job_id, TRIAL)) is None


@pytest.mark.parametrize(
    "answer",
    [
        lambda job_id: None,
        lambda job_id: _meta(uuid4()),
    ],
    ids=["no meta file", "meta of another job"],
)
async def test_a_trial_folder_whose_meta_does_not_name_the_stream_resolves_to_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: Any
) -> None:
    """A local folder is streamed only while its meta names this job and trial."""
    job = _stored_job(status=RunStatus.RUNNING, lane=LOCAL_LANE)
    _located(monkeypatch, SimpleNamespace(local=tmp_path))
    monkeypatch.setattr(trial_stream, "safe_trial_directory", lambda root, name: root)
    monkeypatch.setattr(trial_stream, "read_meta", lambda trial_dir: answer(job.job_id))

    assert await _resolve(_world(job), make_stream_ref(job.job_id, TRIAL)) is None


async def test_a_uuid_reference_the_folders_meta_says_is_another_trial_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A trial-id reference is refused by a folder whose meta records another trial."""
    job = _stored_job(status=RunStatus.RUNNING, lane=LOCAL_LANE)
    trial = _trial(job_id=job.job_id, submitted_by=VIEWER.user_id)
    meta = _meta(job.job_id).model_copy(update={"trial_id": uuid4()})
    _located(monkeypatch, SimpleNamespace(local=tmp_path))
    monkeypatch.setattr(trial_stream, "safe_trial_directory", lambda root, name: root)
    monkeypatch.setattr(trial_stream, "read_meta", lambda trial_dir: meta)

    assert await _resolve(_world(job, trial), str(trial.trial_id)) is None


async def test_a_trial_folder_streams_with_the_failure_of_the_trial_its_meta_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A folder's meta names its ingested trial, whose failure the stream carries."""
    job = _stored_job(status=RunStatus.RUNNING, lane=LOCAL_LANE)
    trial = _attempt(VIEWER.user_id, failure={"code": "oom", "message": "disk"})
    meta = _meta(job.job_id).model_copy(update={"trial_id": trial.trial_id})
    _located(monkeypatch, SimpleNamespace(local=tmp_path))
    _folder(monkeypatch, tmp_path)
    monkeypatch.setattr(trial_stream, "safe_trial_directory", lambda root, name: root)
    monkeypatch.setattr(trial_stream, "read_meta", lambda trial_dir: meta)

    resolved = await _resolve(_world(job, trial), make_stream_ref(job.job_id, TRIAL))

    assert resolved is not None
    assert resolved.attempt_failure == {"code": "oom", "message": "disk"}
    assert resolved.authorization_trial_id is None
