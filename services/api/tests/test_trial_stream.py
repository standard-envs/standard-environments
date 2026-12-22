from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from session_reads_support import _db
from trial_stream_support import (
    CLEAR,
    TRIAL,
    VIEWER,
    _job,
    _meta,
    _resolved,
)

from ge_api.db.tables import JobSubmission, Trial
from ge_api.routers.trials import _close_watch
from ge_api.services import trial_stream
from ge_api.services.authoring import AuthoringNotFound
from ge_api.services.results import AGENT_TRIAL_NAME_KEY
from ge_api.services.task_qa_commands import command_wakes
from ge_api.services.trial_stream import (
    RelayTrialStream,
    _live_name,
    _may_read_job_stream,
    _NothingPushed,
    _StoredSteps,
    _task_subjects,
    may_continue_trial_stream,
    open_trial_stream_wakes,
    relay_stream_meta,
    trial_stream_subjects,
)
from ge_api.services.worker_wakes import worker_wakes
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.live_trajectory import (
    LiveStreamState,
    TrajectoryAvailability,
    write_authoritative,
)
from ge_core.ports.identity import IdentityUnavailable, Principal, Role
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


FIRST_TRIAL, SECOND_TRIAL = uuid4(), uuid4()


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


async def test_trial_stream_wakes_unblocks_and_reports_shutdown() -> None:
    """Trial SSE wakes unblock promptly when server shutdown starts."""
    import asyncio

    shutdown = asyncio.Event()
    state = SimpleNamespace(
        trial_stream_authorization_listener=SimpleNamespace(connected=True),
        stream_shutdown=shutdown,
    )
    request = cast(Request, SimpleNamespace(app=SimpleNamespace(state=state)))
    with open_trial_stream_wakes(request, ("job:1",)) as wakes:
        assert not wakes.shutting_down()
        waiting = asyncio.create_task(wakes.until_woken())
        await asyncio.sleep(0)
        assert not waiting.done()
        shutdown.set()
        await asyncio.wait_for(waiting, 0.5)
        assert wakes.shutting_down()


def _stream_request(
    *,
    shutdown: asyncio.Event | None = None,
    is_disconnected: AsyncMock | None = None,
) -> Request:
    """Build a fake stream request carrying shutdown and disconnect hooks."""
    state = SimpleNamespace(
        trial_stream_authorization_listener=SimpleNamespace(connected=True),
        stream_shutdown=shutdown,
    )
    return cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(state=state),
            is_disconnected=is_disconnected or AsyncMock(return_value=False),
        ),
    )


async def test_until_woken_returns_false_on_timeout_and_true_on_wake() -> None:
    """Timeout returns False; a wake event returns True without leaving tasks."""
    with open_trial_stream_wakes(_stream_request(), ["job:wait"]) as wakes:
        assert await wakes.until_woken(timeout=0.01) is False
        wakes.data.set()
        assert await wakes.until_woken(timeout=5.0) is True
    assert not asyncio.all_tasks() - {asyncio.current_task()}


async def test_keepalive_emits_heartbeats_and_preserves_extra_future(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quiet ticks yield `: heartbeat` frames while leaving `also` intact."""
    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.01)
    with open_trial_stream_wakes(_stream_request(), ["job:wait"]) as wakes:
        also = asyncio.get_running_loop().create_future()
        frames = aiter(wakes.keepalive(also))
        beats = [await asyncio.wait_for(anext(frames), 1.0) for _ in range(3)]
        assert beats == [": heartbeat\n\n"] * 3
        assert not also.cancelled()
        assert not also.done()

        also.set_result("changed")
        rest = [beat async for beat in frames]
        assert rest == []
        assert also.result() == "changed"
    assert not asyncio.all_tasks() - {asyncio.current_task()}


@pytest.mark.parametrize("fired", ["data", "hint", "also", "shutdown"])
async def test_keepalive_returns_immediately_when_woken_without_heartbeat(
    monkeypatch: pytest.MonkeyPatch, fired: str
) -> None:
    """Any wake stops keepalive immediately with no trailing heartbeat frame."""
    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 5.0)
    shutdown = asyncio.Event()
    with open_trial_stream_wakes(
        _stream_request(shutdown=shutdown), ["job:wait"]
    ) as wakes:
        also = asyncio.get_running_loop().create_future()

        async def _collect() -> list[str]:
            """Drain keepalive frames until the wake closes it."""
            return [beat async for beat in wakes.keepalive(also)]

        task = asyncio.create_task(_collect())
        await asyncio.sleep(0)
        assert not task.done()
        {
            "data": wakes.data.set,
            "hint": wakes.hint.set,
            "also": lambda: also.set_result(None),
            "shutdown": shutdown.set,
        }[fired]()
        assert await asyncio.wait_for(task, 0.5) == []
    assert not asyncio.all_tasks() - {asyncio.current_task()}


@pytest.mark.parametrize("fired", ["data", "hint", "also", "shutdown"])
async def test_keepalive_wake_between_wait_and_beat_is_not_lost_or_delayed(
    monkeypatch: pytest.MonkeyPatch, fired: str
) -> None:
    """A wake arriving as timeout returns ends keepalive with no beat and stays set."""
    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.01)
    shutdown = asyncio.Event()
    with open_trial_stream_wakes(
        _stream_request(shutdown=shutdown), ["job:wait"]
    ) as wakes:
        also = asyncio.get_running_loop().create_future()

        async def _timeout_then_wake(
            _self: trial_stream.TrialStreamWakes,
            *_also: asyncio.Future[Any],
            timeout: float | None = None,
        ) -> bool:
            """Simulate a wake firing right as the wait reports timeout."""
            assert timeout is not None and 0 < timeout <= 0.01
            {
                "data": wakes.data.set,
                "hint": wakes.hint.set,
                "also": lambda: also.set_result("ready"),
                "shutdown": shutdown.set,
            }[fired]()
            return False

        monkeypatch.setattr(
            trial_stream.TrialStreamWakes, "until_woken", _timeout_then_wake
        )
        beats = [beat async for beat in wakes.keepalive(also)]
        assert beats == []
        assert {
            "data": wakes.data.is_set(),
            "hint": wakes.hint.is_set(),
            "also": also.done() and not also.cancelled(),
            "shutdown": wakes.shutting_down(),
        }[fired]
    assert not asyncio.all_tasks() - {asyncio.current_task()}


async def test_keepalive_stops_on_disconnect_without_extra_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnect stops keepalive immediately, before or after a heartbeat."""
    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.01)
    disconnected_mid_wait = AsyncMock(side_effect=[False, True])
    with open_trial_stream_wakes(
        _stream_request(is_disconnected=disconnected_mid_wait), ["job:wait"]
    ) as wakes:
        assert [beat async for beat in wakes.keepalive()] == []

    disconnected_after_beat = AsyncMock(side_effect=[False, False, True])
    with open_trial_stream_wakes(
        _stream_request(is_disconnected=disconnected_after_beat), ["job:wait"]
    ) as wakes:
        assert [beat async for beat in wakes.keepalive()] == [": heartbeat\n\n"]
    assert not asyncio.all_tasks() - {asyncio.current_task()}


async def test_keepalive_keeps_deadline_across_non_advancing_wakes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated non-advancing wakes must not starve the heartbeat past its interval."""
    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.04)
    loop = asyncio.get_running_loop()
    with open_trial_stream_wakes(_stream_request(), ["job:wait"]) as wakes:
        beats: list[str] = []
        deadline = loop.time() + 0.12
        while loop.time() < deadline:
            wakes.data.clear()
            timer = loop.call_later(0.015, wakes.data.set)
            try:
                async for frame in wakes.keepalive():
                    beats.append(frame)
            finally:
                timer.cancel()
        assert beats
        assert all(frame == ": heartbeat\n\n" for frame in beats)
    assert not asyncio.all_tasks() - {asyncio.current_task()}


async def test_keepalive_emits_overdue_beat_without_dropping_pending_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overdue beat fires before returning immediately with the wake still set."""
    monkeypatch.setattr(trial_stream, "HEARTBEAT_SECONDS", 0.01)
    with open_trial_stream_wakes(_stream_request(), ["job:wait"]) as wakes:
        await asyncio.sleep(0.02)
        wakes.data.set()
        beats = [frame async for frame in wakes.keepalive()]
        assert beats == [": heartbeat\n\n"]
        assert wakes.data.is_set()
    assert not asyncio.all_tasks() - {asyncio.current_task()}


def _route_request(
    *, headers: dict[str, str] | None = None, shutdown: asyncio.Event | None = None
) -> tuple[Request, Any]:
    """Build a request and fake async sessionmaker for `routers.trials.stream_trial`."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _sessionmaker():
        """Yield a dummy session."""
        yield SimpleNamespace(close=AsyncMock())

    state = SimpleNamespace(
        trial_stream_authorization_listener=SimpleNamespace(connected=True),
        stream_shutdown=shutdown,
        sessionmaker=_sessionmaker,
    )
    req = cast(
        Request,
        SimpleNamespace(
            app=SimpleNamespace(state=state),
            headers=headers or {},
            is_disconnected=AsyncMock(return_value=False),
        ),
    )
    return req, _sessionmaker


async def test_reauthenticate_stream_validates_headers_and_fails_closed() -> None:
    """Helper checks saved headers, rejects mismatch/unavailability, and falls back."""
    fresh = Principal(user_id=VIEWER.user_id, role=Role.CONTRIBUTOR)
    other = Principal(user_id="other-user", role=Role.CONTRIBUTOR)
    seen: list[dict[str, str]] = []

    async def _auth(headers: dict[str, str]) -> Principal | None:
        """Record headers and return *fresh*."""
        seen.append(dict(headers))
        return fresh

    async def _other(_headers: dict[str, str]) -> Principal | None:
        """Return a different user."""
        return other

    async def _none(_headers: dict[str, str]) -> Principal | None:
        """Return no principal."""
        return None

    async def _down(_headers: dict[str, str]) -> Principal | None:
        """Raise IdentityUnavailable."""
        raise IdentityUnavailable("down")

    fn = trial_stream.reauthenticate_stream
    saved = {"authorization": "Bearer ge-sk-key"}
    assert (
        await fn(SimpleNamespace(authenticate_for_stream=_auth), saved, VIEWER.user_id)
        is fresh
    )
    assert seen == [saved]
    assert await fn(SimpleNamespace(authenticate=_auth), saved, VIEWER.user_id) is fresh
    assert (
        await fn(SimpleNamespace(authenticate_for_stream=_other), saved, VIEWER.user_id)
        is None
    )
    assert (
        await fn(SimpleNamespace(authenticate_for_stream=_none), saved, VIEWER.user_id)
        is None
    )
    assert (
        await fn(SimpleNamespace(authenticate_for_stream=_down), saved, VIEWER.user_id)
        is None
    )


@pytest.mark.parametrize("mode", ["revoked", "unavailable", "valid", "closing"])
async def test_relay_trial_stream_rechecks_sign_in_after_quiet_wait(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Relay stream rechecks the saved key in identity before sending after a wait."""
    from ge_api.routers import trials as trials_router

    job = uuid4()
    initial_meta = _meta(job)
    fresh = Principal(user_id=VIEWER.user_id, role=Role.ADMIN)
    auth_mode = ["ok"]
    seen_headers: list[dict[str, str]] = []
    auth_principals: list[Principal] = []
    subject_principals: list[Principal] = []
    closing_principals: list[Principal] = []

    class _FakeReader:
        """Minimal relay reader returning queued steps and metadata."""

        stalled_at = None
        restarted = False

        def __init__(self) -> None:
            """Start with no queued steps."""
            self.current_meta = initial_meta
            self.queued: list[dict[str, Any]] = []
            self.seq = 0

        async def meta(self, _trial: str) -> Any:
            """Return current meta."""
            return self.current_meta

        async def steps(
            self, _trial: str, *, after_sequence: int = 0, after_step: int = 0
        ) -> tuple[list[dict[str, Any]], int]:
            """Return steps newer than *after_step*."""
            if not self.queued:
                return [], self.seq
            self.seq += 1
            out = [s for s in self.queued if s["step_id"] > after_step]
            self.queued = []
            return out, self.seq

    reader = _FakeReader()
    relay = RelayTrialStream(
        store=cast(NamedObjectStore, SimpleNamespace(close=AsyncMock())),
        reader=cast(Any, reader),
        trial_name=TRIAL,
    )
    resolved = _resolved(job_id=job, relay=relay, meta=initial_meta)

    async def _auth(headers: dict[str, str]) -> Principal | None:
        """Return initial viewer, then simulate revoke, outage, or fresh principal."""
        seen_headers.append(dict(headers))
        if auth_mode[0] == "ok":
            return VIEWER
        if auth_mode[0] == "revoked":
            return None
        if auth_mode[0] == "unavailable":
            raise IdentityUnavailable("down")
        return fresh

    async def _may_continue(_session: Any, who: Principal, _res: Any) -> bool:
        """Record the principal passed to access checks."""
        auth_principals.append(who)
        return True

    async def _subjects(_session: Any, who: Principal, _res: Any) -> set[str]:
        """Record the principal passed to subject scoping."""
        subject_principals.append(who)
        return {f"user:{who.user_id}", f"job:{job}"}

    async def _relay_meta(_session: Any, _job: UUID, _trial: str, pushed: Any) -> Any:
        """Echo *pushed* metadata."""
        return pushed

    async def _closing_failure(
        _meta_arg: Any, _res: Any, _sm: Any, who: Principal
    ) -> None:
        """Record the principal passed to `_closing_failure`."""
        closing_principals.append(who)
        return None

    async def _final_traj(*_args: Any, **_kwargs: Any) -> tuple[Any, Any, Any]:
        """Return no final trajectory."""
        return TrajectoryAvailability.ABSENT, None, None

    monkeypatch.setattr(
        trials_router, "resolve_trial_stream", AsyncMock(return_value=resolved)
    )
    monkeypatch.setattr(trials_router, "may_continue_trial_stream", _may_continue)
    monkeypatch.setattr(trials_router, "trial_stream_subjects", _subjects)
    monkeypatch.setattr(trials_router, "relay_stream_meta", _relay_meta)
    monkeypatch.setattr(trials_router, "_closing_failure", _closing_failure)
    monkeypatch.setattr(trials_router, "relay_final_trajectory", _final_traj)

    shutdown = asyncio.Event()
    req, _ = _route_request(
        headers={"authorization": "Bearer ge-sk-relay"}, shutdown=shutdown
    )
    services = cast(
        Any,
        SimpleNamespace(
            identity=SimpleNamespace(authenticate_for_stream=_auth),
            secrets=SimpleNamespace(),
        ),
    )
    resp = await trials_router.stream_trial(
        req,
        VIEWER,
        cast(Any, SimpleNamespace(close=AsyncMock())),
        services,
        cast(Any, None),
        cast(Any, None),
        cast(Any, None),
        TRIAL,
    )
    it = aiter(resp.body_iterator)
    first = await asyncio.wait_for(anext(it), 1.0)
    assert "event: state" in first

    async def _collect_rest() -> list[str]:
        """Drain remaining frames until the stream closes."""
        return [
            frame.decode("utf-8") if isinstance(frame, bytes) else str(frame)
            async for frame in it
        ]

    waiting = asyncio.create_task(_collect_rest())
    await asyncio.sleep(0)
    if mode in ("revoked", "unavailable"):
        auth_mode[0] = mode
        reader.queued.append({"step_id": 1, "source": "agent", "message": "secret"})
        worker_wakes.receive(None, 0, "ge_worker_queues", f"job:{job}")
        await asyncio.sleep(0.05)
        shutdown.set()
        rest = await asyncio.wait_for(waiting, 1.0)
        assert rest == []
        assert seen_headers and all(
            h.get("authorization") == "Bearer ge-sk-relay" for h in seen_headers
        )
    elif mode == "valid":
        auth_mode[0] = "fresh"
        reader.queued.append({"step_id": 1, "source": "agent", "message": "ok"})
        worker_wakes.receive(None, 0, "ge_worker_queues", f"job:{job}")
        await asyncio.sleep(0.05)
        shutdown.set()
        rest = await asyncio.wait_for(waiting, 1.0)
        assert any("event: step" in frame for frame in rest)
        assert auth_principals[-1] is fresh
        assert subject_principals[-1] is VIEWER
    else:
        auth_mode[0] = "fresh"
        reader.current_meta = _meta(job).model_copy(
            update={"state": LiveStreamState.COMPLETE, "last_step_id": 0}
        )
        worker_wakes.receive(None, 0, "ge_worker_queues", f"job:{job}")
        rest = await asyncio.wait_for(waiting, 1.0)
        assert any("event: complete" in frame for frame in rest)
        assert closing_principals == [fresh]
    assert all(h.get("authorization") == "Bearer ge-sk-relay" for h in seen_headers)


@pytest.mark.parametrize(
    "mode",
    ["step_revoked", "step_unavailable", "step_valid", "gone_revoked", "gone_valid"],
)
async def test_local_trial_stream_rechecks_sign_in_on_wake_and_folder_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Local stream rechecks the saved key on wakes and before shipped closing."""
    import shutil

    from ge_api.routers import trials as trials_router
    from ge_core.live_trajectory import append_step, write_meta

    job = uuid4()
    trial_dir = tmp_path / TRIAL
    trial_dir.mkdir(parents=True)
    initial_meta = _meta(job)
    write_meta(trial_dir, initial_meta)
    resolved = _resolved(job_id=job, trial_dir=trial_dir, meta=initial_meta)

    fresh = Principal(user_id=VIEWER.user_id, role=Role.ADMIN)
    auth_mode = ["ok"]
    seen_headers: list[dict[str, str]] = []
    auth_principals: list[Principal] = []
    shipped_principals: list[Principal] = []

    async def _auth(headers: dict[str, str]) -> Principal | None:
        """Return viewer, then simulate revoke, outage, or fresh principal."""
        seen_headers.append(dict(headers))
        if auth_mode[0] == "ok":
            return VIEWER
        if auth_mode[0] == "revoked":
            return None
        if auth_mode[0] == "unavailable":
            raise IdentityUnavailable("down")
        return fresh

    async def _may_continue(_session: Any, who: Principal, _res: Any) -> bool:
        """Record the principal passed to access checks and allow access."""
        auth_principals.append(who)
        return True

    async def _subjects(_session: Any, who: Principal, _res: Any) -> set[str]:
        """Return minimal subject set."""
        return {f"user:{who.user_id}", f"job:{job}"}

    async def _shipped(_sm: Any, who: Principal, *_args: Any) -> list[str]:
        """Record the principal passed to `_shipped_closing_events`."""
        shipped_principals.append(who)
        return ['event: complete\ndata: {"state":"complete"}\n\n']

    async def _idle_watch(_td: Path, _rf: Any, stop: asyncio.Event):
        """Hold open until *stop* fires without touching OS watchers."""
        await stop.wait()
        if False:
            yield set()

    monkeypatch.setattr(
        trials_router, "resolve_trial_stream", AsyncMock(return_value=resolved)
    )
    monkeypatch.setattr(trials_router, "may_continue_trial_stream", _may_continue)
    monkeypatch.setattr(trials_router, "trial_stream_subjects", _subjects)
    monkeypatch.setattr(trials_router, "_shipped_closing_events", _shipped)
    monkeypatch.setattr(trials_router, "_trial_folder_watch", _idle_watch)

    shutdown = asyncio.Event()
    req, _ = _route_request(
        headers={"authorization": "Bearer ge-sk-local"}, shutdown=shutdown
    )
    services = cast(
        Any,
        SimpleNamespace(
            identity=SimpleNamespace(authenticate_for_stream=_auth),
            secrets=SimpleNamespace(),
        ),
    )
    resp = await trials_router.stream_trial(
        req,
        VIEWER,
        cast(Any, SimpleNamespace(close=AsyncMock())),
        services,
        cast(Any, None),
        cast(Any, None),
        cast(Any, None),
        TRIAL,
    )
    it = aiter(resp.body_iterator)
    first = await asyncio.wait_for(anext(it), 1.0)
    assert "event: state" in first

    async def _collect_rest() -> list[str]:
        """Drain remaining frames until the stream closes."""
        return [
            frame.decode("utf-8") if isinstance(frame, bytes) else str(frame)
            async for frame in it
        ]

    waiting = asyncio.create_task(_collect_rest())
    await asyncio.sleep(0.05)

    if mode in ("step_revoked", "step_unavailable", "step_valid"):
        auth_mode[0] = (
            "revoked"
            if mode == "step_revoked"
            else "unavailable"
            if mode == "step_unavailable"
            else "fresh"
        )
        next_meta = _meta(job).model_copy(update={"last_step_id": 1})
        append_step(trial_dir, {"step_id": 1, "source": "agent", "message": "hi"})
        write_meta(trial_dir, next_meta)
        worker_wakes.receive(None, 0, "ge_worker_queues", f"job:{job}")
        if mode == "step_valid":
            await asyncio.sleep(0.05)
            shutdown.set()
            rest = await asyncio.wait_for(waiting, 1.0)
            assert any("event: step" in frame for frame in rest)
            assert auth_principals[-1] is fresh
        else:
            await asyncio.sleep(0.05)
            shutdown.set()
            rest = await asyncio.wait_for(waiting, 1.0)
            assert rest == []
            assert seen_headers and all(
                h.get("authorization") == "Bearer ge-sk-local" for h in seen_headers
            )
    else:
        auth_mode[0] = "revoked" if mode == "gone_revoked" else "fresh"
        shutil.rmtree(trial_dir)
        worker_wakes.receive(None, 0, "ge_worker_queues", f"job:{job}")
        rest = await asyncio.wait_for(waiting, 1.0)
        if mode == "gone_revoked":
            assert rest == []
            assert shipped_principals == []
        else:
            assert shipped_principals == [fresh]
            assert any("event: complete" in frame for frame in rest)
    assert all(h.get("authorization") == "Bearer ge-sk-local" for h in seen_headers)
