"""SN-U7b: a finished trial's transcript re-fold is decided at ingest and kept
as one row, so no page view parses the transcript again."""

from __future__ import annotations

from uuid import uuid4

from ge_api.db.tables import TrialTranscriptProjection
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_api.services.trial_artifacts import (
    ProjectedTranscriptAgent,
    ProjectedTranscriptRead,
)

RUN_SECRET = "run-registered-secret-7f3a"


def _result(trial_id) -> dict:
    """A goose trial as Harbor's `result.json` records it."""
    return {
        "id": str(trial_id),
        "task_name": "apex-agents/world226-bs-01",
        "trial_name": f"trial-{trial_id}",
        "task_id": {"path": "tasks/world226-bs-01"},
        "agent_info": {
            "name": "goose",
            "version": "1.48.0",
            "model_info": {"name": "openrouter/x:free", "provider": "openai"},
        },
        "agent_result": {"n_input_tokens": 9, "n_output_tokens": 9},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "exception_info": None,
    }


def _projection(message: str) -> ProjectedTranscriptRead:
    """A one-step goose projection saying *message*."""
    return ProjectedTranscriptRead(
        schema_version="ATIF-v1.7-preview",
        agent=ProjectedTranscriptAgent(
            name="goose", version=None, model_name=None, extra={}
        ),
        steps=[{"step_id": 1, "source": "agent", "message": message}],
    )


def _masking(text: str) -> str:
    """Mask the run's registered secret."""
    return text.replace(RUN_SECRET, "[redacted:run]")


async def test_ingest_keeps_the_projection_with_the_runs_secrets_masked(
    session, users
) -> None:
    """Ingest keeps the projection with the runs secrets masked."""
    trial_id = uuid4()

    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        scrub=_masking,
        _evidence=_TrialEvidence(
            authority="host_attested",
            transcript_projection=_projection(f"the key is {RUN_SECRET}"),
            transcript_projection_decided=True,
        ),
    )

    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None
    assert row.document["steps"][0]["message"] == "the key is [redacted:run]"


async def test_an_ineligible_trial_is_recorded_so_no_view_looks_again(
    session, users
) -> None:
    """An ineligible trial is recorded so no view looks again."""
    trial_id = uuid4()

    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="host_attested", transcript_projection_decided=True
        ),
    )

    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is None


async def test_a_re_ingest_keeps_the_first_projection(session, users) -> None:
    """A re ingest keeps the first projection."""
    trial_id = uuid4()
    for message in ("first", "second"):
        await ingest_trial_result(
            session,
            _result(trial_id),
            submitted_by="dev-admin",
            _evidence=_TrialEvidence(
                authority="host_attested",
                transcript_projection=_projection(message),
                transcript_projection_decided=True,
            ),
        )

    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document["steps"][0]["message"] == "first"


async def test_unattested_evidence_records_no_projection(session, users) -> None:
    """The projection is a sidecar: an authority that refuses sidecars keeps none."""
    trial_id = uuid4()

    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="absent",
            reason="trial_cancelled",
            transcript_projection=_projection("not recorded"),
            transcript_projection_decided=True,
        ),
    )

    assert await session.get(TrialTranscriptProjection, trial_id) is None


def test_the_ingest_reader_decides_the_projection_from_the_trial_tree(
    tmp_path,
) -> None:
    """The reader that ingest runs parses the transcript once, from the tree it
    already holds; only an eligible agent's trial is projected at all."""
    import json
    from pathlib import Path

    from ge_api.services.results import _read_trial_results

    transcript = (
        Path(__file__).parents[3]
        / "packages/ge-core/tests/fixtures/goose-1.49-stream.jsonl"
    ).read_text()
    for name, agent in (("goose-trial", "goose"), ("oracle-trial", "oracle")):
        trial = tmp_path / name
        (trial / "agent").mkdir(parents=True)
        (trial / "result.json").write_text(
            json.dumps({"id": str(uuid4()), "agent_info": {"name": agent}})
        )
        (trial / "agent" / f"{agent}.txt").write_text(transcript)
        (trial / "agent" / "trajectory.json").write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.2",
                    "steps": [{"step_id": 1, "source": "agent", "message": "x"}],
                }
            )
        )

    batch = _read_trial_results(tmp_path)

    by_name = {c.result_path.parent.name: c.evidence for c in batch.candidates}
    goose = by_name["goose-trial"]
    assert goose.transcript_projection_decided
    # The read keeps only how to fold: no trial's projection is held for the job.
    assert goose.transcript_projection is None
    assert goose.transcript_fold is not None
    folded = goose.transcript_fold()
    assert folded is not None and folded.steps
    assert not by_name["oracle-trial"].transcript_projection_decided


async def test_a_cancelled_fold_keeps_its_slot_until_the_thread_finishes() -> None:
    """Cancelling the caller cannot free a projection slot while its fold still runs."""
    import asyncio
    import threading

    import pytest

    from ge_api.services.transcript_projection import (
        PROJECTION_SLOTS,
        run_in_projection_slot,
    )

    entered, release = threading.Event(), threading.Event()

    def fold() -> None:
        """Run until the test releases it."""
        entered.set()
        release.wait(timeout=5)

    free_before = PROJECTION_SLOTS._value
    task = asyncio.create_task(run_in_projection_slot(fold))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert PROJECTION_SLOTS._value == free_before - 1  # still held by the fold
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert PROJECTION_SLOTS._value == free_before


async def test_ingest_folds_a_deferred_projection_when_it_records_the_trial(
    session, users
) -> None:
    """A fold kept by the reader runs as its trial is recorded, then is masked."""
    trial_id = uuid4()
    folds: list[int] = []

    def fold() -> ProjectedTranscriptRead:
        """Fold once, recording the call."""
        folds.append(1)
        return _projection(f"the key is {RUN_SECRET}")

    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        scrub=_masking,
        _evidence=_TrialEvidence(
            authority="host_attested",
            transcript_fold=fold,
            transcript_projection_decided=True,
        ),
    )

    assert folds == [1]
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None
    assert row.document["steps"][0]["message"] == "the key is [redacted:run]"


async def test_a_later_projection_replaces_a_not_eligible_row(session, users) -> None:
    """Review (layer 4): a NULL row records a decision, never a lock; a later
    ingest that does project the trial stores its document."""
    trial_id = uuid4()
    for projection in (None, _projection("projected")):
        await ingest_trial_result(
            session,
            _result(trial_id),
            submitted_by="dev-admin",
            _evidence=_TrialEvidence(
                authority="host_attested",
                transcript_projection=projection,
                transcript_projection_decided=True,
            ),
        )

    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None
    assert row.document["steps"][0]["message"] == "projected"


async def test_a_bucket_outage_while_projecting_leaves_no_row(
    session, users, tmp_path
) -> None:
    """Review (layer 4): a failed read is an outage, not "nothing to project", so
    no row is kept and the next view projects the trial."""
    import json
    from pathlib import Path, PurePosixPath

    import pytest

    from ge_api.services.run_outputs import LaneOutputUnavailable, StoredTree
    from ge_api.services.transcript_projection import projected_transcript
    from ge_api.services.trial_artifacts import project_single_step_transcript
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    trial = tmp_path / "tree" / "jobs" / "j1" / "t1"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "goose.txt").write_text(
        (
            Path(__file__).parents[3]
            / "packages/ge-core/tests/fixtures/goose-1.49-stream.jsonl"
        ).read_text()
    )
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.2",
                "steps": [{"step_id": 1, "source": "agent", "message": "x"}],
            }
        )
    )

    class FailingReads(LocalFileStorage):
        """The lane bucket, with every object read failing like an outage."""

        def open_reader(self, digest, *, expected_size, chunk_bytes=1024 * 1024):
            """Fail on the first ranged read, as a dropped connection does."""
            inner = super().open_reader(
                digest, expected_size=expected_size, chunk_bytes=chunk_bytes
            )

            def broken(*_args):
                """The bucket is unreachable."""
                raise ConnectionError("bucket unreachable")

            inner._fetch = broken  # type: ignore[attr-defined]
            return inner

    healthy = LocalFileStorage(tmp_path / "bucket")
    shipped = await healthy.put_dir_layered(tmp_path / "tree")
    entries = decode_layer_manifest(await read_layer_manifest(healthy, shipped.digest))
    by_path = {entry.path: entry for entry in entries}
    trial_dir = PurePosixPath("jobs/j1/t1")

    def view(storage: LocalFileStorage):
        """One page view of the trial's projection, read from *storage*."""
        tree = StoredTree(storage, by_path)
        return projected_transcript(
            session,
            trial_id,
            "goose",
            lambda: project_single_step_transcript(trial_dir, "goose", tree),
        )

    with pytest.raises(LaneOutputUnavailable):
        await view(FailingReads(tmp_path / "bucket"))
    assert await session.get(TrialTranscriptProjection, trial_id) is None

    projected = await view(healthy)
    assert projected is not None and projected.steps
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None
