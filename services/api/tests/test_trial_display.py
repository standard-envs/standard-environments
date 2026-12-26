"""Prepared trial transcripts: what a viewer is told while one is read or stale."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from row_shape_support import DIGEST, is_stored_digest, unset_required
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobSubmission,
    Trial,
    TrialDisplayChunk,
    TrialDisplayProjection,
)
from ge_api.services import trial_artifacts
from ge_api.services import trial_display as display
from ge_api.services.trace_metrics import source_revision
from ge_cli_core.scrubber import Scrubber
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

VIEWER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
FINISHED = datetime(2026, 12, 1, tzinfo=UTC)
PENDING = {
    "state": "pending",
    "revision": None,
    "metadata": None,
    "chunk_count": 0,
    "total_bytes": 0,
    "reason": None,
}
READY = {
    "state": "ready",
    "revision": "rev-1",
    "metadata": {"step_count": 2},
    "chunk_count": 2,
    "total_bytes": 40,
    "reason": None,
}
Loaded = tuple[Trial, JobSubmission]


class _First:
    """The result of an `execute` whose caller reads `.first()`."""

    def __init__(self, row: Loaded | None) -> None:
        """Hold the one row, or none."""
        self.row = row

    def first(self) -> Loaded | None:
        """The row, or None."""
        return self.row


def _loaded(
    *, finished: bool = True, output_dir: str | None = "gs://out/job"
) -> Loaded:
    """A trial and the job it ran in, shaped as ingest writes them."""
    job = JobSubmission(
        job_id=uuid4(),
        status=RunStatus.SUCCEEDED,
        output_dir=output_dir,
        submitted_by="owner",
    )
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name="task__abc",
        task_name="task",
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
        artifacts_digest=DIGEST,
        finished_at=FINISHED if finished else None,
        harbor_payload={"agent_result": {"n_output_tokens": 3}},
    )
    return trial, job


def test_the_loaded_trial_carries_every_column_ingest_writes() -> None:
    """The fixture sets each required `Trial` column, as ingest does."""
    trial, _ = _loaded()
    assert unset_required(trial) == []
    assert is_stored_digest(trial.artifacts_digest)


def _row(loaded: Loaded, **fields: Any) -> TrialDisplayProjection:
    """A saved projection of *loaded* on today's projector and scrub rules."""
    trial, job = loaded
    return TrialDisplayProjection(
        **{
            "trial_id": trial.trial_id,
            "artifact_path": display.DEFAULT_ARTIFACT,
            "revision": "rev-1",
            "source_revision": source_revision(trial, job),
            "projector_version": display.PROJECTOR_VERSION,
            "scrub_version": display.SCRUB_VERSION,
            "scrub_fingerprint": "fp",
            "state": "ready",
            "metadata_document": {"step_count": 2},
            "chunk_count": 2,
            "total_bytes": 40,
            "reason": None,
            **fields,
        }
    )


def _chunk(loaded: Loaded, index: int, **fields: Any) -> TrialDisplayChunk:
    """A stored chunk of *loaded*'s projection, keyed as the reader's filter binds."""
    return TrialDisplayChunk(
        **{
            "trial_id": loaded[0].trial_id,
            "artifact_path": display.DEFAULT_ARTIFACT,
            "revision": "rev-1",
            "chunk_index": index,
            "step_index": 0,
            "part_index": 0,
            "part_count": 1,
            "content": "",
            **fields,
        }
    )


def _job(loaded: Loaded, **fields: Any) -> DisplayProjectionJob:
    """A queued preparation for *loaded*'s trial, with the one subject key it needs."""
    return DisplayProjectionJob(
        **{
            "trial_id": loaded[0].trial_id,
            "error": None,
            "lease_id": None,
            "attempts": 0,
            **fields,
        }
    )


def test_a_queued_job_names_exactly_one_subject_as_the_table_requires() -> None:
    """The fixture's job has a trial key and no task key, as `one_subject` demands."""
    job = _job(_loaded())
    assert unset_required(job) == []
    assert (job.trial_id is None) != (job.task_id is None)


def test_a_stored_chunk_carries_every_column_the_table_requires() -> None:
    """The fixture sets each required `TrialDisplayChunk` column, as the writer does."""
    assert unset_required(_chunk(_loaded(), 0)) == []


def _session(
    loaded: Loaded | None = None,
    *,
    scalar: tuple[Any, ...] = (),
    get: tuple[Any, ...] = (),
    scalars: tuple[Any, ...] = (),
    has_team_members: bool = False,
) -> Any:
    """A session: the viewer's authorized row, then queued scalar, get and scalars."""
    queued = iter(scalar)

    async def route_scalar(query: Any) -> Any:
        """Answer `trial_team_members` EXISTS checks without consuming queued reads."""
        if "FROM trial_team_members" in str(query):
            return has_team_members
        return next(queued)

    return cast(
        AsyncSession,
        SimpleNamespace(
            execute=AsyncMock(return_value=_First(loaded)),
            scalar=AsyncMock(side_effect=route_scalar),
            get=AsyncMock(side_effect=list(get)),
            scalars=AsyncMock(side_effect=list(scalars)),
        ),
    )


def test_a_trial_is_finished_when_it_has_a_finish_time_or_its_run_ended() -> None:
    """A finish time, or any terminal run status, finishes it; a live run does not."""
    trial, job = _loaded()
    job.status = RunStatus.RUNNING
    assert display.trial_is_finished(trial, job) is True
    trial.finished_at = None
    assert display.trial_is_finished(trial, job) is False
    job.status = RunStatus.PENDING
    assert display.trial_is_finished(trial, job) is False
    for ended in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
        job.status = ended
        assert display.trial_is_finished(trial, job) is True


def test_a_step_artifact_names_its_step_only_on_the_exact_trajectory_path() -> None:
    """Only `steps/<one name>/agent/trajectory.json` names a step."""
    assert display.artifact_step_name("steps/solve/agent/trajectory.json") == "solve"
    for path in (
        "steps/solve/agent/other.json",
        "steps/../agent/trajectory.json",
        "steps//agent/trajectory.json",
        "other/solve/agent/trajectory.json",
        "steps/solve/agent/trajectory.json/more",
        "agent/trajectory.json",
    ):
        assert display.artifact_step_name(path) is None


def test_only_the_combined_root_and_per_step_trajectories_are_playback_paths() -> None:
    """The combined, root and per-step trajectories are playable; others are not."""
    for path in (
        "agent/trajectory.json",
        "agent/root-trajectory.json",
        "steps/solve/agent/trajectory.json",
    ):
        assert display.valid_artifact_path(path) is True
    for path in ("agent/other.json", "steps/../agent/trajectory.json", ""):
        assert display.valid_artifact_path(path) is False


def test_the_display_revision_follows_each_input_and_nothing_else() -> None:
    """Same inputs, one revision; a changed source, path or scrub gives another."""
    base = display.display_revision("source", "agent/trajectory.json", "fp")
    assert display.display_revision("source", "agent/trajectory.json", "fp") == base
    assert len(base) == 64
    assert display.display_revision("other", "agent/trajectory.json", "fp") != base
    assert (
        display.display_revision("source", "agent/root-trajectory.json", "fp") != base
    )
    assert display.display_revision("source", "agent/trajectory.json", "other") != base


def test_text_splits_at_the_chunk_size_without_breaking_a_character() -> None:
    """A cut that would land inside a multi-byte character backs up to its start."""
    half = display.CHUNK_BYTES // 2
    parts = display.utf8_fragments("a" + "é" * half)
    assert parts == ["a" + "é" * (half - 1), "é"]
    assert display.utf8_fragments("short") == ["short"]
    assert display.utf8_fragments("") == [""]


@pytest.mark.parametrize("document", [{}, {"steps": None}, {"steps": "text"}])
def test_a_trajectory_whose_steps_are_not_a_list_is_invalid(
    document: dict[str, Any],
) -> None:
    """A document with no list of steps cannot be played, so none is chunked."""
    with pytest.raises(ValueError, match="invalid_trajectory"):
        display.playback_chunks(document, lambda text: text)


def test_a_missing_row_reads_pending_and_a_row_reads_as_saved() -> None:
    """No row is pending with nothing; a ready row carries its metadata and sizes."""
    trial_loaded = _loaded()
    assert display.projection_response(None) == PENDING
    assert display.projection_response(_row(trial_loaded, revision="rev-9")) == {
        "state": "ready",
        "revision": "rev-9",
        "metadata": {"step_count": 2},
        "chunk_count": 2,
        "total_bytes": 40,
        "reason": None,
    }


def test_a_state_given_to_the_response_hides_metadata_unless_it_is_ready() -> None:
    """A failed state shows the reason, not the metadata; ready keeps the metadata."""
    failed = _row(_loaded(), state="pending", reason="boom")
    shown = display.projection_response(failed, state="failed")
    assert (shown["state"], shown["metadata"], shown["reason"]) == (
        "failed",
        None,
        "boom",
    )
    assert display.projection_response(failed, state="ready")["metadata"] == {
        "step_count": 2
    }


def test_a_display_is_current_only_for_this_source_and_these_rule_versions() -> None:
    """A row for another source, projector version or scrub version is not current."""
    loaded = _loaded()
    assert display.current_display(None, *loaded) is False
    assert display.current_display(_row(loaded), *loaded) is True
    assert (
        display.current_display(_row(loaded, source_revision="old"), *loaded) is False
    )
    assert display.current_display(_row(loaded, projector_version=1), *loaded) is False
    assert display.current_display(_row(loaded, scrub_version=1), *loaded) is False


def test_a_saved_ready_transcript_is_kept_whatever_its_source_but_not_old_rules() -> (
    None
):
    """Ready, with metadata, on today's rules is kept even for an old source."""
    loaded = _loaded()
    assert display.preserved_ready_display(None) is False
    assert display.preserved_ready_display(_row(loaded, source_revision="old")) is True
    assert display.preserved_ready_display(_row(loaded, state="failed")) is False
    assert (
        display.preserved_ready_display(_row(loaded, metadata_document=None)) is False
    )
    assert display.preserved_ready_display(_row(loaded, projector_version=1)) is False
    assert display.preserved_ready_display(_row(loaded, scrub_version=1)) is False


async def test_preparation_counts_as_queued_only_when_the_insert_returned_a_job() -> (
    None
):
    """An insert that conflicts is not queued, by trial or task, plain or retry."""
    session = _session(scalar=(uuid4(), None, uuid4(), None, uuid4()))
    ask = display.enqueue_display
    assert await ask(session, trial_id=uuid4()) is True
    assert await ask(session, trial_id=uuid4()) is False
    assert await ask(session, trial_id=uuid4(), retry_failed=True) is True
    assert await ask(session, trial_id=uuid4(), retry_failed=True) is False
    assert await ask(session, task_id=uuid4()) is True


async def test_a_viewer_who_may_not_see_the_trial_reads_nothing_of_its_display() -> (
    None
):
    """With no authorized trial, nothing is read and nothing is queued."""
    session = _session(None)
    assert await display.read_display(session, VIEWER, uuid4(), "p") is None
    session.scalar.assert_not_awaited()


def _display_scalar_count(session: Any) -> int:
    """Count `session.scalar` reads excluding `trial_team_members` EXISTS probes."""
    return sum(
        1
        for call in session.scalar.await_args_list
        if "FROM trial_team_members" not in str(call.args[0])
    )


async def test_a_current_display_is_returned_as_saved_without_queueing_anything() -> (
    None
):
    """A row for this source and these rules is the answer."""
    loaded = _loaded()
    row = _row(loaded)
    session = _session(loaded, scalar=(row,))
    shown = await display.read_display(
        session, VIEWER, loaded[0].trial_id, row.artifact_path
    )
    assert shown == READY
    assert _display_scalar_count(session) == 1


async def test_a_saved_ready_display_for_an_old_source_is_still_returned() -> None:
    """An old source's ready copy stays readable, and no new preparation is queued."""
    loaded = _loaded()
    row = _row(loaded, source_revision="old")
    session = _session(loaded, scalar=(row,))
    shown = await display.read_display(
        session, VIEWER, loaded[0].trial_id, row.artifact_path
    )
    assert shown is not None and shown["state"] == "ready"
    assert _display_scalar_count(session) == 1
    session.get.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "lease", "attempts", "state", "reason"),
    [
        ("boom", None, display.MAX_PREPARATION_ATTEMPTS, "failed", "boom"),
        ("boom", None, display.MAX_PREPARATION_ATTEMPTS - 1, "pending", None),
        ("boom", uuid4(), display.MAX_PREPARATION_ATTEMPTS, "pending", None),
        (None, None, display.MAX_PREPARATION_ATTEMPTS, "pending", None),
    ],
)
async def test_a_step_still_being_prepared_fails_only_after_its_attempts_are_spent(
    error: str | None, lease: UUID | None, attempts: int, state: str, reason: str | None
) -> None:
    """A step fails only when its job has an error, no lease and no attempts left."""
    loaded = _loaded()
    job = _job(loaded, error=error, lease_id=lease, attempts=attempts)
    session = _session(loaded, scalar=(None, job), get=(_row(loaded),))
    shown = await display.read_display(session, VIEWER, loaded[0].trial_id, "steps/a")
    assert shown is not None
    assert (shown["state"], shown["reason"]) == (state, reason)
    assert _display_scalar_count(session) == 2


async def test_a_step_nobody_is_preparing_is_unavailable_while_its_root_is_kept() -> (
    None
):
    """With a saved root but no job, a missing step is absent, never pending forever."""
    loaded = _loaded()
    root = _row(loaded, source_revision="old")
    session = _session(loaded, scalar=(None, None), get=(root,))
    shown = await display.read_display(session, VIEWER, loaded[0].trial_id, "steps/a")
    assert shown is not None
    assert (shown["state"], shown["reason"]) == ("unavailable", "artifact_absent")


@pytest.mark.parametrize("preparing", [True, False])
async def test_a_failed_root_fails_its_steps_with_its_own_reason(
    preparing: bool,
) -> None:
    """A failed root fails every missing step with its reason, queued job or not."""
    loaded = _loaded()
    root = _row(loaded, state="failed", reason="display_limit", metadata_document=None)
    job = _job(loaded)
    session = _session(loaded, scalar=(None, job if preparing else None), get=(root,))
    shown = await display.read_display(session, VIEWER, loaded[0].trial_id, "steps/a")
    assert shown is not None
    assert (shown["state"], shown["reason"]) == ("failed", "display_limit")


async def test_with_no_row_or_root_preparation_is_queued_and_reads_pending() -> None:
    """Nothing saved for the trial queues its preparation and answers pending."""
    loaded = _loaded()
    session = _session(loaded, scalar=(None, uuid4()), get=(None,))
    shown = await display.read_display(
        session, VIEWER, loaded[0].trial_id, display.DEFAULT_ARTIFACT
    )
    assert shown == PENDING
    assert _display_scalar_count(session) == 2


async def test_a_row_on_old_rules_is_requeued_and_reads_pending() -> None:
    """A row from an older projector is neither current nor kept: it is queued again."""
    loaded = _loaded()
    old = _row(loaded, projector_version=1)
    session = _session(loaded, scalar=(old, uuid4()), get=(None,))
    shown = await display.read_display(
        session, VIEWER, loaded[0].trial_id, old.artifact_path
    )
    assert shown == PENDING
    assert _display_scalar_count(session) == 2


async def test_a_page_for_a_viewer_who_may_not_see_the_trial_is_empty() -> None:
    """No authorized trial means no page at all."""
    session = _session(None)
    assert (
        await display.read_chunks(session, VIEWER, uuid4(), "p", "rev-1", 0, 10) is None
    )
    session.scalars.assert_not_awaited()


async def test_a_page_is_empty_with_its_state_until_the_display_is_ready() -> None:
    """A failed display answers its state with no chunks, and reads no chunk rows."""
    loaded = _loaded()
    row = _row(loaded, state="failed", reason="display_limit", metadata_document=None)
    session = _session(loaded, scalar=(row,))
    page = await display.read_chunks(
        session, VIEWER, loaded[0].trial_id, row.artifact_path, "rev-1", 0, 10
    )
    assert page == {
        "state": "failed",
        "revision": "rev-1",
        "chunks": [],
        "next_offset": None,
    }
    session.scalars.assert_not_awaited()


async def test_a_page_asked_for_another_revision_reads_pending_and_no_chunks() -> None:
    """A reader holding an old revision is told to wait for the new one."""
    loaded = _loaded()
    row = _row(loaded, revision="rev-2")
    session = _session(loaded, scalar=(row,))
    page = await display.read_chunks(
        session, VIEWER, loaded[0].trial_id, row.artifact_path, "rev-1", 0, 10
    )
    assert page == {
        "state": "pending",
        "revision": "rev-2",
        "chunks": [],
        "next_offset": None,
    }
    session.scalars.assert_not_awaited()


@pytest.mark.parametrize(
    ("offset", "returned", "next_offset"), [(0, 2, 2), (3, 2, None), (0, 0, None)]
)
async def test_a_page_points_at_the_next_chunk_only_while_more_remain(
    offset: int, returned: int, next_offset: int | None
) -> None:
    """The next offset follows the rows read; none at the end or on an empty page."""
    loaded = _loaded()
    row = _row(loaded, chunk_count=5)
    chunks = [
        _chunk(loaded, offset + i, part_index=i, part_count=2, content=f"c{i}")
        for i in range(returned)
    ]
    session = _session(loaded, scalar=(row,), scalars=(chunks,))
    page = await display.read_chunks(
        session, VIEWER, loaded[0].trial_id, row.artifact_path, "rev-1", offset, 2
    )
    assert page is not None
    assert page["next_offset"] == next_offset
    assert page["chunks"] == [
        {
            "chunk_index": offset + i,
            "step_index": 0,
            "part_index": i,
            "part_count": 2,
            "content": f"c{i}",
        }
        for i in range(returned)
    ]


async def test_a_retry_by_a_viewer_who_may_not_see_the_trial_does_nothing() -> None:
    """No authorized trial means no retry and no read of the row."""
    session = _session(None)
    assert await display.retry_display(session, VIEWER, uuid4(), "p") is None
    session.get.assert_not_awaited()


async def test_a_retry_of_a_current_ready_display_returns_it_and_queues_nothing() -> (
    None
):
    """A transcript that is ready and current needs no retry."""
    loaded = _loaded()
    row = _row(loaded)
    session = _session(loaded, get=(row,))
    shown = await display.retry_display(
        session, VIEWER, loaded[0].trial_id, row.artifact_path
    )
    assert shown == READY
    assert _display_scalar_count(session) == 0


async def test_a_retry_that_queued_nothing_answers_what_is_saved_if_it_is_current() -> (
    None
):
    """When another retry is already queued, a current failed row shows as it is."""
    loaded = _loaded()
    row = _row(loaded, state="failed", reason="boom", metadata_document=None)
    session = _session(loaded, scalar=(None,), get=(row,))
    shown = await display.retry_display(
        session, VIEWER, loaded[0].trial_id, row.artifact_path
    )
    assert shown is not None
    assert (shown["state"], shown["reason"], shown["revision"]) == (
        "failed",
        "boom",
        "rev-1",
    )
    assert row.state == "failed"


async def test_a_retry_that_queued_nothing_for_a_stale_row_answers_pending() -> None:
    """A stale or absent row, with nothing queued, reads as pending."""
    loaded = _loaded()
    stale = _row(loaded, source_revision="old", state="failed", metadata_document=None)
    session = _session(loaded, scalar=(None,), get=(stale,))
    shown = await display.retry_display(
        session, VIEWER, loaded[0].trial_id, stale.artifact_path
    )
    assert shown == PENDING


async def test_a_queued_retry_resets_a_failed_row_and_clears_its_reason() -> None:
    """A retry that was queued puts the unready row back to pending, reason cleared."""
    loaded = _loaded()
    row = _row(loaded, state="failed", reason="boom", metadata_document=None)
    session = _session(loaded, scalar=(uuid4(),), get=(row,))
    shown = await display.retry_display(
        session, VIEWER, loaded[0].trial_id, row.artifact_path
    )
    assert shown == PENDING
    assert (row.state, row.reason) == ("pending", None)


async def test_a_queued_retry_leaves_a_ready_row_ready() -> None:
    """A ready copy on an old source stays readable while its replacement is built."""
    loaded = _loaded()
    row = _row(loaded, source_revision="old")
    session = _session(loaded, scalar=(uuid4(),), get=(row,))
    shown = await display.retry_display(
        session, VIEWER, loaded[0].trial_id, row.artifact_path
    )
    assert shown == PENDING
    assert (row.state, row.reason) == ("ready", None)


async def test_saving_a_display_for_an_unknown_trial_does_nothing() -> None:
    """A trial that is gone or purged has nothing to prepare."""
    session = _session(None)
    await display.save_trial_display(session, uuid4(), cast(Any, None))
    session.scalar.assert_not_awaited()


async def test_saving_a_display_for_a_trial_still_running_does_nothing() -> None:
    """A trial with no finish time in a live run is prepared when it finishes."""
    trial, job = _loaded(finished=False)
    job.status = RunStatus.RUNNING
    session = _session((trial, job))
    await display.save_trial_display(session, trial.trial_id, cast(Any, None))
    session.scalar.assert_not_awaited()


async def test_saving_a_display_fails_when_the_run_is_gone_so_no_scrubber_exists() -> (
    None
):
    """With no job to build its scrubber from, saving raises, never saves unscrubbed."""
    loaded = _loaded()
    session = _session(loaded, scalar=(1,), get=(None,))
    with pytest.raises(OSError, match="credential_scrubber_unavailable"):
        await display.save_trial_display(session, loaded[0].trial_id, cast(Any, None))


@pytest.fixture
def scrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's credential scrubber built from no secrets."""

    async def build(
        session: object, secrets: object, job: object
    ) -> tuple[Scrubber, str]:
        """An empty scrubber and its fingerprint."""
        return Scrubber(), "fp"

    monkeypatch.setattr(display, "credential_scrubber", build)


async def test_a_trial_whose_files_are_gone_keeps_its_current_saved_display(
    scrubbed: None,
) -> None:
    """With the retained files gone, a ready display for this source is left alone."""
    loaded = _loaded(output_dir=None)
    job = loaded[1]
    session = _session(loaded, scalar=(1, loaded[0].trial_id), get=(job, job))
    await display.save_trial_display(session, loaded[0].trial_id, cast(Any, None))
    assert _display_scalar_count(session) == 2
    assert session.execute.await_count == 1


async def test_a_trial_whose_files_are_gone_with_no_current_display_fails_to_save(
    scrubbed: None,
) -> None:
    """With the retained files gone and nothing current saved, saving raises."""
    loaded = _loaded(output_dir=None)
    job = loaded[1]
    session = _session(loaded, scalar=(1, None), get=(job, job))
    with pytest.raises(OSError, match="retained_artifacts_unavailable"):
        await display.save_trial_display(session, loaded[0].trial_id, cast(Any, None))


class _Readers:
    """Stands in for the trajectory file readers and records how each was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install readers that find nothing until a document is set."""
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.sealed: dict[str, Any] | None = None
        self.root: dict[str, Any] | None = None
        self.step: dict[str, Any] | None = None
        self.folded: dict[str, Any] | None = None
        self.eligible = False
        monkeypatch.setattr(display, "read_sealed_trajectory", self._sealed)
        monkeypatch.setattr(display, "read_trajectory_metrics_source", self._step)
        monkeypatch.setattr(display, "projection_eligible", lambda agent: self.eligible)
        monkeypatch.setattr(display, "read_single_step_transcript_source", self._fold)
        monkeypatch.setattr(trial_artifacts, "read_root_trajectory_source", self._root)

    def _sealed(self, resolved: object, **kwargs: Any) -> dict[str, Any] | None:
        """The combined trajectory."""
        self.calls.append(("sealed", kwargs))
        return self.sealed

    def _root(self, resolved: object, **kwargs: Any) -> Any:
        """The explicit root trajectory, as a source with a document."""
        self.calls.append(("root", kwargs))
        return None if self.root is None else SimpleNamespace(document=self.root)

    def _step(self, resolved: object, **kwargs: Any) -> Any:
        """One step's trajectory, as a source with a document."""
        self.calls.append(("step", kwargs))
        return None if self.step is None else SimpleNamespace(document=self.step)

    def _fold(self, folder: Path, agent: str, tree: object, **kwargs: Any) -> Any:
        """The single-step transcript folded from the agent's own log."""
        self.calls.append(("fold", {"folder": folder, **kwargs}))
        return self.folded


RESOLVED = cast(
    Any, SimpleNamespace(trial_dir=Path("/trial"), agent_name="codex", tree="tree")
)
TWO_STEPS = {"agent": {"name": "codex"}, "steps": [{"n": 1}, {"n": 2}]}


def _scrub(value: str) -> str:
    """A scrubber that masks nothing."""
    return value


def test_the_combined_trajectory_is_read_and_cut_into_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default path reads the sealed trajectory; each step becomes its own chunk."""
    readers = _Readers(monkeypatch)
    readers.sealed = TWO_STEPS
    metadata, chunks, total = cast(
        Any, display.extract_playback(RESOLVED, display.DEFAULT_ARTIFACT, _scrub)
    )
    assert metadata == {"agent": {"name": "codex"}, "step_count": 2}
    assert [(c["step_index"], c["content"]) for c in chunks] == [
        (0, '{"n":1}'),
        (1, '{"n":2}'),
    ]
    assert total == len('{"n":1}') + len('{"n":2}')
    assert [name for name, _ in readers.calls] == ["sealed"]


def test_the_root_trajectory_path_reads_the_root_source_and_none_when_it_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root path reads its own source; with no source and no fold, nothing."""
    readers = _Readers(monkeypatch)
    readers.root = TWO_STEPS
    found = display.extract_playback(RESOLVED, "agent/root-trajectory.json", _scrub)
    assert found is not None and found[0]["step_count"] == 2
    readers.root = None
    assert (
        display.extract_playback(RESOLVED, "agent/root-trajectory.json", _scrub) is None
    )
    assert {name for name, _ in readers.calls} == {"root"}


def test_a_step_path_reads_only_that_steps_trajectory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A per-step path asks the metrics source for that one step."""
    readers = _Readers(monkeypatch)
    readers.step = {"steps": [{"n": 1}]}
    found = display.extract_playback(
        RESOLVED, "steps/solve/agent/trajectory.json", _scrub
    )
    assert found is not None and found[0]["step_count"] == 1
    [(name, kwargs)] = readers.calls
    assert (name, kwargs["step_names"]) == ("step", ["solve"])


def test_a_trial_with_no_trajectory_and_no_transcript_to_fold_has_no_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing read and an agent with no native transcript gives no playback."""
    readers = _Readers(monkeypatch)
    assert display.extract_playback(RESOLVED, display.DEFAULT_ARTIFACT, _scrub) is None
    assert readers.calls == [("sealed", {"max_bytes": display.MAX_PLAYBACK_BYTES})]


def test_a_single_step_trajectory_takes_the_agents_native_transcript_over_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The folded transcript replaces the steps and fills gaps, never with None."""
    readers = _Readers(monkeypatch)
    readers.eligible = True
    readers.sealed = {"agent": {"name": "keep"}, "steps": [{"old": 1}]}
    readers.folded = {"steps": [{"new": 1}], "agent": None, "model": "m"}
    metadata, chunks, _ = cast(
        Any, display.extract_playback(RESOLVED, display.DEFAULT_ARTIFACT, _scrub)
    )
    assert metadata == {"agent": {"name": "keep"}, "model": "m", "step_count": 1}
    assert [c["content"] for c in chunks] == ['{"new":1}']
    assert readers.calls[-1][1]["folder"] == Path("/trial")


def test_a_step_trajectory_folds_from_that_steps_own_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a step path the transcript is read from that step's own folder."""
    readers = _Readers(monkeypatch)
    readers.eligible = True
    readers.step = {"steps": [{"old": 1}]}
    readers.folded = {"steps": [{"new": 1}]}
    display.extract_playback(RESOLVED, "steps/solve/agent/trajectory.json", _scrub)
    assert readers.calls[-1][1]["folder"] == Path("/trial/steps/solve")


def test_a_multi_step_trajectory_is_never_folded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a single-step document is replaced by the native transcript."""
    readers = _Readers(monkeypatch)
    readers.eligible = True
    readers.sealed = TWO_STEPS
    readers.folded = {"steps": [{"new": 1}]}
    found = display.extract_playback(RESOLVED, display.DEFAULT_ARTIFACT, _scrub)
    assert found is not None and found[0]["step_count"] == 2
    assert [name for name, _ in readers.calls] == ["sealed"]


def test_a_missing_trajectory_is_rebuilt_from_the_native_transcript_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no trajectory but a native transcript, the transcript is the document."""
    readers = _Readers(monkeypatch)
    readers.eligible = True
    readers.folded = {"steps": [{"new": 1}], "model": "m"}
    metadata, chunks, _ = cast(
        Any, display.extract_playback(RESOLVED, display.DEFAULT_ARTIFACT, _scrub)
    )
    assert metadata == {"model": "m", "step_count": 1}
    assert len(chunks) == 1


def test_a_single_step_trajectory_with_no_native_transcript_keeps_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the fold finds nothing, the document's own steps are played."""
    readers = _Readers(monkeypatch)
    readers.eligible = True
    readers.sealed = {"steps": [{"old": 1}]}
    found = display.extract_playback(RESOLVED, display.DEFAULT_ARTIFACT, _scrub)
    assert found is not None
    assert [c["content"] for c in found[1]] == ['{"old":1}']


def test_team_playback_uses_only_the_selected_seat(tmp_path: Path) -> None:
    """Choose a member from the artifact list and scrub that member's own trace."""
    import json

    directory = tmp_path / "trial"
    for member in ("lead", "peer"):
        folder = directory / "agent" / member
        folder.mkdir(parents=True)
        (folder / "trajectory.json").write_text(
            json.dumps(
                {"agent": {"name": member}, "steps": [{"message": "private-word"}]}
            )
        )
    trial = trial_artifacts.ResolvedTrialArtifacts(
        uuid4(), directory, tmp_path, "team-harness"
    )
    path = "agent/peer/trajectory.json"
    assert display.valid_artifact_path(path)
    assert not display.valid_artifact_path("agent/../trajectory.json")
    assert path in trial_artifacts.trajectory_paths(trial)
    result = display.extract_playback(
        trial, path, lambda s: s.replace("private-word", "masked")
    )
    assert result is not None
    assert result[0]["agent"]["name"] == "peer"
    assert "masked" in str(result[1])
    assert "private-word" not in str(result[1])
    assert (
        display.extract_playback(trial, "agent/absent/trajectory.json", _scrub) is None
    )


async def test_old_team_root_queues_member_playback_and_backfill():
    """A pre-member root remains readable but cannot rule out retained member files."""
    from ge_api.services import display_preparation

    trial, job = _loaded()
    trial.agent_name = "team-harness"
    old = _row((trial, job), projector_version=2)
    view = _session((trial, job), scalar=(None, None), get=(old,))
    shown = await display.read_display(
        view, VIEWER, trial.trial_id, "agent/lead/trajectory.json"
    )
    assert shown == PENDING
    page = _session((trial, job), scalar=(uuid4(),), get=(job, old))
    page.scalars = AsyncMock(return_value=[trial])
    await display_preparation.backfill_display_jobs(page, kind="trial")
    page.scalar.assert_awaited_once()

    current = _row((trial, job), source_revision=display.source_revision(trial, job))
    missing = _session((trial, job), scalar=(None, None), get=(current,))
    result = await display.read_display(
        missing, VIEWER, trial.trial_id, "agent/absent/trajectory.json"
    )
    assert result and result["reason"] == "artifact_absent"


def test_a_step_seats_playback_is_that_seats_own_trace(tmp_path: Path) -> None:
    """Each step's trace of a seat is prepared and scrubbed on its own."""
    import json

    directory = tmp_path / "trial"
    for step in ("one", "two"):
        folder = directory / "steps" / step / "agent" / "lead"
        folder.mkdir(parents=True)
        document = {"agent": {"name": "codex"}, "steps": [{"message": f"key {step}"}]}
        (folder / "trajectory.json").write_text(json.dumps(document))
    trial = trial_artifacts.ResolvedTrialArtifacts(
        uuid4(), directory, tmp_path, "team-harness"
    )
    path = "steps/two/agent/lead/trajectory.json"
    assert display.valid_artifact_path(path)
    assert not display.valid_artifact_path("steps/../agent/lead/trajectory.json")
    assert not display.valid_artifact_path("steps/two/agent/../trajectory.json")
    result = display.extract_playback(trial, path, lambda s: s.replace("key", "masked"))
    assert result is not None
    assert [chunk["content"] for chunk in result[1]] == ['{"message":"masked two"}']


async def test_only_a_team_with_steps_is_prepared_again():
    """A trial prepared before step seats were found is revisited when it is opened,
    and no other trial's saved page goes stale."""

    def prepared_before(loaded: Loaded) -> str:
        """The revision every team trial was saved under until now."""
        revision = f"team-members-v1:{source_revision(*loaded)}"
        return hashlib.sha256(revision.encode()).hexdigest()

    trial, job = _loaded()
    trial.agent_name = "team-harness"
    assert display.source_revision(trial, job) == prepared_before((trial, job))
    trial.agent_name = "codex"
    trial.harbor_payload = {"step_results": [{"step_name": "one"}]}
    assert display.source_revision(trial, job) == source_revision(trial, job)

    trial.agent_name = "team-harness"
    saved = prepared_before((trial, job))
    root = _row((trial, job), source_revision=saved, state="unavailable")
    view = _session((trial, job), scalar=(None, None), get=(root,))
    shown = await display.read_display(
        view, VIEWER, trial.trial_id, "steps/one/agent/lead/trajectory.json"
    )
    assert shown == PENDING
    queued = view.scalar.await_args_list[-1].args[0]
    assert queued.table.name == "display_projection_jobs"


async def test_custom_launcher_playback_follows_persisted_members_not_raw_payload(
    tmp_path: Path,
) -> None:
    """Playback enables seat traces only when `TrialTeamMember` rows exist."""
    import json

    trial, job = _loaded()
    trial.agent_name = "custom-swarm"
    # Sidecar distrust: raw payload has team seats, 0 persisted rows.
    trial.harbor_payload = {
        "agent_result": {"metadata": {"team": {"seats": {"alpha": {"cli": "codex"}}}}}
    }
    plain_rev = display.source_revision(trial, job, is_team=False)
    root_plain = _row((trial, job), source_revision=plain_rev, state="ready")
    distrusted_view = _session(
        (trial, job),
        scalar=(None, None),
        get=(root_plain,),
        has_team_members=False,
    )
    distrusted = await display.read_display(
        distrusted_view, VIEWER, trial.trial_id, "agent/alpha/trajectory.json"
    )
    assert distrusted is not None and distrusted["reason"] == "artifact_absent"

    # Regrade without explicit payload, but persisted TrialTeamMember rows exist.
    trial.harbor_payload = {"config": {"source_trial": {"path": "jobs/src/t0"}}}
    regrade_view = _session(
        (trial, job),
        scalar=(None, None),
        get=(root_plain,),
        has_team_members=True,
    )
    assert (
        await display.read_display(
            regrade_view, VIEWER, trial.trial_id, "agent/alpha/trajectory.json"
        )
        == PENDING
    )
    queued = regrade_view.scalar.await_args_list[-1].args[0]
    assert queued.table.name == "display_projection_jobs"

    # Same agent across multiple steps keeps each step's playback distinct.
    directory = tmp_path / "trial"
    for step in ("plan", "build"):
        folder = directory / "steps" / step / "agent" / "alpha"
        folder.mkdir(parents=True)
        (folder / "trajectory.json").write_text(
            json.dumps(
                {"agent": {"name": "codex"}, "steps": [{"message": f"step-{step}"}]}
            )
        )
    resolved_on = trial_artifacts.ResolvedTrialArtifacts(
        uuid4(), directory, tmp_path, "custom-swarm", team_members_enabled=True
    )
    resolved_off = trial_artifacts.ResolvedTrialArtifacts(
        uuid4(), directory, tmp_path, "custom-swarm", team_members_enabled=False
    )
    plan_pb = display.extract_playback(
        resolved_on, "steps/plan/agent/alpha/trajectory.json", _scrub
    )
    build_pb = display.extract_playback(
        resolved_on, "steps/build/agent/alpha/trajectory.json", _scrub
    )
    assert plan_pb is not None and [c["content"] for c in plan_pb[1]] == [
        '{"message":"step-plan"}'
    ]
    assert build_pb is not None and [c["content"] for c in build_pb[1]] == [
        '{"message":"step-build"}'
    ]
    assert (
        display.extract_playback(
            resolved_off, "steps/plan/agent/alpha/trajectory.json", _scrub
        )
        is None
    )

    # Display backfill batches TrialTeamMember lookup for non-team-harness trials.
    from ge_api.services import display_preparation

    plain_trial, plain_job = _loaded()
    custom_trial, custom_job = _loaded()
    custom_trial.agent_name = "custom-swarm"
    plain_cached = _row((plain_trial, plain_job))
    custom_stale = _row((custom_trial, custom_job))
    page = _session(
        scalar=(uuid4(),),
        get=(plain_job, plain_cached, custom_job, custom_stale),
        scalars=([plain_trial, custom_trial], [custom_trial.trial_id]),
    )
    count, last = await display_preparation.backfill_display_jobs(page, kind="trial")
    assert (count, last) == (2, custom_trial.trial_id)
    assert page.scalars.await_count == 2
    assert page.scalar.await_count == 1
    enqueued = page.scalar.await_args_list[0].args[0].compile().params
    assert enqueued["trial_id"] == custom_trial.trial_id
