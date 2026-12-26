"""Tests of a trial stream's attempt failure, relay store, stored-tree replay and
final trajectory."""

from __future__ import annotations

import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from session_reads_support import _db
from trial_stream_support import (
    FINISHES,
    LOCAL_LANE,
    LOCATED,
    REMOTE_LANE,
    STEPS,
    TRIAL,
    UNOWNED_FAILURE,
    VIEWER,
    _attempt,
    _failure,
    _job,
    _meta,
    _opener,
    _reader_answering,
    _resolved,
    _store,
    _stored_job,
    _stored_tree,
    _trial,
)

from ge_api.db.tables import JobSubmission, Trial
from ge_api.routers import trials as trials_router
from ge_api.services import trial_stream
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    JobOutputReference,
    LaneOutputUnavailable,
    live_trial_refs,
)
from ge_api.services.trial_stream import (
    ResolvedTrialStream,
    _attempt_failure,
    _finished_from_database,
    _local_output_present,
    _NothingPushed,
    _open_relay,
    _stored_stream,
    current_attempt_failure,
    relay_final_trajectory,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY
from ge_core.layer_manifest import put_run_tree
from ge_core.live_trajectory import (
    LiveStreamState,
    TrajectoryAvailability,
    make_stream_ref,
    write_meta,
)
from ge_core.ports.runner import RunStatus


def test_a_failed_attempt_streams_failed_and_hides_its_message_from_strangers() -> None:
    """Everyone sees the failure's code; only its owner sees the message."""
    trial = _attempt(failure=_failure("oom", "path /srv/x"))

    assert _attempt_failure(trial, VIEWER) == UNOWNED_FAILURE
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"] == "path /srv/x"


def test_the_owner_of_a_failed_attempt_sees_its_message() -> None:
    """The owner reads the bounded detail, as on the trial read."""
    failure = _failure("oom", "path /srv/x")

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
        _attempt(outcome="succeeded", failure=_failure()),
    ],
    ids=["no trial", "no payload", "payload not a dict", "no outcome", "succeeded"],
)
def test_an_attempt_that_did_not_fail_streams_no_failure(trial: Trial | None) -> None:
    """Only a recorded failed outcome closes the stream as failed."""
    assert _attempt_failure(trial, VIEWER) is None


async def test_the_attempt_failure_is_reread_by_trial_id() -> None:
    """Ingest can commit after resolve, so the failure is read from the row again."""
    trial = _attempt(failure=_failure())
    session = _db(get={Trial: trial})

    assert (
        await current_attempt_failure(session, trial.trial_id, VIEWER)
        == UNOWNED_FAILURE
    )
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
    job, trial = _stored_job(status=status), _attempt(failure=_failure())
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
    assert resolved.attempt_failure == UNOWNED_FAILURE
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


async def _shipped_run(tmp_path: Path) -> tuple[JobSubmission, JobOutputReference]:
    """A cancelled local run of two trials, one of them streamed, whose folder is in
    storage and gone from this host, as the worker leaves it."""
    job = _stored_job(status=RunStatus.CANCELLED, lane=LOCAL_LANE)
    folder = tmp_path / str(job.job_id)
    output = folder / "jobs" / str(job.job_id)
    (output / TRIAL).mkdir(parents=True)
    write_meta(output / TRIAL, _meta(job.job_id))
    (output / "other__abc1234" / "agent").mkdir(parents=True)
    (output / "other__abc1234" / "config.json").write_text("{}")
    job.output_dir = str(output)
    storage = LocalFileStorage(tmp_path / "blobs")
    stored = await put_run_tree(storage, folder)
    shutil.rmtree(folder)
    subpath = PurePosixPath("jobs") / str(job.job_id)
    return job, JobOutputReference(None, storage, stored.digest, subpath)


async def test_a_shipped_local_run_with_no_trial_row_still_names_its_stream(
    tmp_path: Path,
) -> None:
    """A run cancelled before a trial was stored keeps its text on the page: the job
    names the streamed trial from the stored folder (STA-1581)."""
    job, located = await _shipped_run(tmp_path)

    refs = await live_trial_refs(job, None, AsyncMock(return_value=located))

    assert refs == [make_stream_ref(job.job_id, TRIAL)]


@pytest.mark.parametrize(
    "stored",
    [
        AsyncMock(return_value=None),
        AsyncMock(return_value=JobOutputReference(Path("gone"), None)),
        AsyncMock(side_effect=LaneOutputUnavailable("bucket down")),
    ],
    ids=["no output", "no stored copy", "bucket out"],
)
async def test_a_shipped_local_run_with_no_readable_copy_names_no_stream(
    tmp_path: Path, stored: Any
) -> None:
    """A stored folder that cannot be read never fails the job's read."""
    job, _ = await _shipped_run(tmp_path)

    assert await live_trial_refs(job, None, stored) == []


async def test_a_local_run_whose_folder_is_here_never_opens_storage(
    tmp_path: Path,
) -> None:
    """A run that is still going costs no storage read on each job read."""
    job, _ = await _shipped_run(tmp_path)
    Path(str(job.output_dir)).mkdir(parents=True)
    stored = AsyncMock()

    assert await live_trial_refs(job, None, stored) == []
    stored.assert_not_awaited()


@pytest.mark.parametrize(
    ("status", "lane"),
    [
        (RunStatus.PENDING, LOCAL_LANE),
        (RunStatus.RUNNING, LOCAL_LANE),
        (RunStatus.RUNNING, REMOTE_LANE),
        (RunStatus.FAILED, REMOTE_LANE),
    ],
)
async def test_only_an_ended_local_run_is_looked_up_in_storage(
    tmp_path: Path, status: RunStatus, lane: str
) -> None:
    """A run with no folder here yet, or one of a batch lane, whose bucket already
    lists its streams, costs no storage read on each job read."""
    job, _ = await _shipped_run(tmp_path)
    job.status, job.environment = status, lane
    stored = AsyncMock()

    assert await live_trial_refs(job, None, stored) == []
    stored.assert_not_awaited()


@pytest.mark.parametrize(("status", "state"), FINISHES)
async def test_a_folder_that_goes_mid_stream_closes_with_the_jobs_own_end(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus, state: LiveStreamState
) -> None:
    """The stored stream may not be sealed, so the job's row says how it ended."""
    job = _stored_job(status=status, lane=LOCAL_LANE)
    replayed = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)
    monkeypatch.setattr(
        trials_router, "resolve_trial_stream", AsyncMock(return_value=replayed)
    )

    @asynccontextmanager
    async def sessions() -> Any:
        """A session that knows only the job's status."""
        yield _db(
            scalar={"job_submissions.status": status}, scalars={"trials.trial_id": []}
        )

    [closing] = await trials_router._shipped_closing_events(
        sessions, VIEWER, make_stream_ref(job.job_id, TRIAL), None, {}
    ) or [""]

    event, data = closing.strip().split("\n")
    assert event == f"event: {state.value}"
    assert json.loads(data.removeprefix("data: "))["state"] == state.value


async def test_final_trajectory_read_queues_on_projection_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STA-1583: `relay_final_trajectory` waits on PROJECTION_SLOTS before reading."""
    import asyncio

    from ge_api.services import transcript_projection

    slots = asyncio.Semaphore(0)
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    job = _job()
    artifacts = _sealed_tree(monkeypatch, opens_for=_never_ingested(job))
    read_called = False
    real_sealed = trial_stream.read_sealed_trajectory

    def tracking_sealed(*args: Any, **kwargs: Any) -> Any:
        """Record when the trajectory read actually begins."""
        nonlocal read_called
        read_called = True
        return real_sealed(*args, **kwargs)

    monkeypatch.setattr(trial_stream, "read_sealed_trajectory", tracking_sealed)
    session = _db(get={JobSubmission: job})
    resolved = _resolved(job.job_id, meta=_meta(job.job_id), trial_name=TRIAL)

    task = asyncio.create_task(_final(session, resolved))
    await asyncio.sleep(0.02)
    assert not task.done()
    assert not read_called
    session.close.assert_awaited_once()

    slots.release()
    availability, document, _ = await task
    assert read_called
    assert availability is TrajectoryAvailability.PRESENT
    assert document == {"steps": [{"step_id": 1, "message": "[redacted]"}]}
    artifacts.aclose.assert_awaited_once()
