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










