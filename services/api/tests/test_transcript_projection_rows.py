"""A finished trial's transcript re-fold is kept as one row: the live stream's
close or the first view stores it, and ingest never folds it."""

from __future__ import annotations

from uuid import uuid4

from ge_api.db.tables import TrialTranscriptProjection
from ge_api.services.results import _TrialEvidence, ingest_trial_result
from ge_api.services.trial_artifacts import (
    ProjectedTranscriptAgent,
    ProjectedTranscriptRead,
)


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


def test_the_ingest_reader_schedules_no_transcript_fold(tmp_path) -> None:
    """The stream parses a transcript as it runs; ingest never re-folds it after."""
    import json
    from dataclasses import fields
    from pathlib import Path

    from ge_api.services.results import _read_trial_results

    transcript = (
        Path(__file__).parents[3]
        / "packages/ge-core/tests/fixtures/goose-1.49-stream.jsonl"
    ).read_text()
    trial = tmp_path / "goose-trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps({"id": str(uuid4()), "agent_info": {"name": "goose"}})
    )
    (trial / "agent" / "goose.txt").write_text(transcript)

    [candidate] = _read_trial_results(tmp_path).candidates
    assert not [f.name for f in fields(candidate.evidence) if "transcript" in f.name]


async def test_a_later_projection_replaces_a_not_eligible_row(session, users) -> None:
    """A NULL row records a decision, never a lock: a later projection replaces it."""
    from ge_api.services.transcript_projection import record_projection

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    for projection in (None, _projection("projected")):
        await record_projection(session, trial_id, projection)

    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None
    assert row.document["steps"][0]["message"] == "projected"


async def test_a_fold_is_masked_with_the_runs_credentials_before_it_is_kept(
    session, users
) -> None:
    """An opaque registered credential the agent echoed never reaches the row."""
    from ge_api.services.transcript_projection import projected_transcript
    from ge_core.scrubber import Scrubber

    secret = "opaqueVendorCredential-7f3a9c"
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )

    projected = await projected_transcript(
        session,
        trial_id,
        "goose",
        lambda: _projection(f"the key is {secret}"),
        Scrubber([secret]),
    )

    assert projected is not None and secret not in projected.model_dump_json()
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and secret not in str(row.document)


async def test_masking_runs_off_the_event_loop_for_folds_and_stored_rows(
    session, users, monkeypatch
) -> None:
    """A 40 MiB projection's scrub must not stall the API's event loop."""
    import threading

    from ge_api.services import transcript_projection
    from ge_core.scrubber import Scrubber

    loop_thread = threading.get_ident()
    threads: list[int] = []
    real = transcript_projection.masked_projection

    def recording(projected, scrubber):
        """Record the thread each mask runs on."""
        threads.append(threading.get_ident())
        return real(projected, scrubber)

    monkeypatch.setattr(transcript_projection, "masked_projection", recording)
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    for _view in range(2):  # the fold, then the stored row
        await transcript_projection.projected_transcript(
            session, trial_id, "goose", lambda: _projection("x"), Scrubber()
        )

    assert len(threads) == 2 and loop_thread not in threads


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
    from ge_core.scrubber import Scrubber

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
            Scrubber(),
        )

    with pytest.raises(LaneOutputUnavailable):
        await view(FailingReads(tmp_path / "bucket"))
    assert await session.get(TrialTranscriptProjection, trial_id) is None

    projected = await view(healthy)
    assert projected is not None and projected.steps
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None


async def test_an_older_projection_version_is_recomputed_and_replaced(
    session, users
) -> None:
    """A stored row from an older fold is a cache miss; the next read recomputes it."""
    from ge_api.services.transcript_projection import (
        TRANSCRIPT_PROJECTION_VERSION,
        projected_transcript,
        record_projection,
    )
    from ge_core.scrubber import Scrubber

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    await record_projection(session, trial_id, _projection("old fold"))
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None
    row.version = 1
    await session.commit()

    projected = await projected_transcript(
        session, trial_id, "goose", lambda: _projection("new fold"), Scrubber([])
    )

    assert projected is not None and projected.steps[0]["message"] == "new fold"
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None
    await session.refresh(row)
    assert row.version == TRANSCRIPT_PROJECTION_VERSION
    assert row.document["steps"][0]["message"] == "new fold"


async def test_a_stale_row_survives_a_stream_refresh_with_no_projectable_source(
    session, users
) -> None:
    """The stream helper keeps the old document when a new fold cannot be computed."""
    from ge_api.services.transcript_projection import (
        projected_transcript,
        record_projection,
    )
    from ge_core.scrubber import Scrubber

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    await record_projection(session, trial_id, _projection("kept old fold"))
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None
    row.version = 1
    await session.commit()

    projected = await projected_transcript(
        session, trial_id, "goose", lambda: None, Scrubber([])
    )

    assert projected is not None and projected.steps[0]["message"] == "kept old fold"
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is not None


async def test_a_null_projection_never_replaces_a_stored_document(
    session, users
) -> None:
    """The conflict guard treats JSON null as no document, not an overwrite."""
    from ge_api.services.transcript_projection import record_projection

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    await record_projection(session, trial_id, _projection("kept"))
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None
    row.version = 1
    await session.commit()
    await record_projection(session, trial_id, None)
    await session.refresh(row)
    assert row.document is not None
    assert row.document["steps"][0]["message"] == "kept"
    assert row.version == 1


async def test_an_old_negative_row_advances_on_a_new_negative(session, users) -> None:
    """A migrated null row is refreshed to the current version, not left stale."""
    from ge_api.services.transcript_projection import (
        TRANSCRIPT_PROJECTION_VERSION,
        record_projection,
    )

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _result(trial_id),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    await record_projection(session, trial_id, None)
    row = await session.get(TrialTranscriptProjection, trial_id)
    assert row is not None and row.document is None
    row.version = 1
    await session.commit()
    await record_projection(session, trial_id, None)
    await session.refresh(row)
    assert row.version == TRANSCRIPT_PROJECTION_VERSION
    assert row.document is None
