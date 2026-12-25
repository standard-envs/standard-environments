"""Tests of `resolve_trial_stream`: reference parsing, lanes, the relay, folder and
database fallbacks."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from session_reads_support import _db
from trial_stream_support import (
    CLEAR,
    FINISHES,
    LOCAL_LANE,
    LOCATED,
    STEPS,
    TRIAL,
    VIEWER,
    _attempt,
    _failure,
    _meta,
    _opener,
    _reader_answering,
    _store,
    _stored_job,
    _stored_tree,
    _trial,
)

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services import trial_stream
from ge_api.services.results import AGENT_TRIAL_NAME_KEY
from ge_api.services.run_outputs import LaneOutputUnavailable
from ge_api.services.trial_stream import (
    ResolvedTrialStream,
    resolve_trial_stream,
)
from ge_core.live_trajectory import (
    LiveStreamState,
    make_stream_ref,
)
from ge_core.ports.runner import RunStatus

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
    name (a row of *job*) and the relayed trial ids."""
    # Review finding shown invalid: the job and name filters of `_trial_named` stay
    # unpinned, as in `_db`, since pinning them needs a database or a SQL-text assert.
    if named is not None:
        named.job_id = job.job_id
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
    trial = _attempt(VIEWER.user_id, failure=_failure())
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
    assert resolved.attempt_failure == _failure()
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
    """A local lane whose folder and stored copy are gone is read from the database."""
    job = _stored_job(status=RunStatus.SUCCEEDED, lane=LOCAL_LANE)
    trial = _trial(submitted_by=VIEWER.user_id)
    _folder(monkeypatch, tmp_path / "shipped")
    _located(monkeypatch, SimpleNamespace(local=tmp_path / "shipped"))

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is not None
    assert resolved.meta.state is LiveStreamState.COMPLETE
    assert resolved.relay is not None


@pytest.mark.parametrize(("status", "state"), FINISHES)
async def test_a_shipped_local_trial_replays_the_steps_of_its_stored_tree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: RunStatus,
    state: LiveStreamState,
) -> None:
    """A finished local run with a trial row keeps the text it streamed (STA-1581)."""
    job = _stored_job(status=status, lane=LOCAL_LANE)
    trial = _trial(submitted_by=VIEWER.user_id)
    meta = _meta(job.job_id).model_copy(
        update={"state": state, "trial_id": trial.trial_id}
    )
    _folder(monkeypatch, tmp_path / "shipped")
    _located(monkeypatch, LOCATED)
    _stored_tree(
        monkeypatch, meta=meta, steps=STEPS, opens_for=(trial.trial_id, TRIAL, "codex")
    )

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is not None and resolved.relay is not None
    steps, _ = await resolved.relay.reader.steps(TRIAL, after_sequence=0, after_step=0)
    assert [step["step_id"] for step in steps] == [1, 2]
    assert (resolved.meta.state, resolved.meta.trial_id) == (state, trial.trial_id)


async def test_a_shipped_local_trial_whose_bucket_is_out_closes_from_its_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unreadable stored tree still ends the stream of a trial with a row."""
    job = _stored_job(status=RunStatus.SUCCEEDED, lane=LOCAL_LANE)
    trial = _trial(submitted_by=VIEWER.user_id)
    _folder(monkeypatch, tmp_path / "shipped")
    _located(monkeypatch, LOCATED)
    monkeypatch.setattr(
        trial_stream,
        "open_job_trial",
        AsyncMock(side_effect=LaneOutputUnavailable("bucket down")),
    )

    resolved = await _resolve(
        _world(job, named=trial), make_stream_ref(job.job_id, TRIAL)
    )

    assert resolved is not None
    assert (resolved.meta.state, resolved.meta.trial_id) == (
        LiveStreamState.COMPLETE,
        trial.trial_id,
    )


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
    trial = _attempt(VIEWER.user_id, failure=_failure())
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
    assert resolved.attempt_failure == _failure()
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
    trial = _attempt(VIEWER.user_id, failure=_failure())
    meta = _meta(job.job_id).model_copy(update={"trial_id": trial.trial_id})
    _located(monkeypatch, SimpleNamespace(local=tmp_path))
    _folder(monkeypatch, tmp_path)
    monkeypatch.setattr(trial_stream, "safe_trial_directory", lambda root, name: root)
    monkeypatch.setattr(trial_stream, "read_meta", lambda trial_dir: meta)

    resolved = await _resolve(_world(job, trial), make_stream_ref(job.job_id, TRIAL))

    assert resolved is not None
    assert resolved.attempt_failure == _failure()
    assert resolved.authorization_trial_id is None
