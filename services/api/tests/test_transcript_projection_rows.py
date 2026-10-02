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
    return ProjectedTranscriptRead(
        schema_version="ATIF-v1.7-preview",
        agent=ProjectedTranscriptAgent(
            name="goose", version=None, model_name=None, extra={}
        ),
        steps=[{"step_id": 1, "source": "agent", "message": message}],
    )


def _masking(text: str) -> str:
    return text.replace(RUN_SECRET, "[redacted:run]")


async def test_ingest_keeps_the_projection_with_the_runs_secrets_masked(
    session, users
) -> None:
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
    assert goose.transcript_projection is not None
    assert goose.transcript_projection.steps
    assert not by_name["oracle-trial"].transcript_projection_decided
