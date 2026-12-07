"""STA-170 P4: ingest records a lost artifact copy as the agent phase's failure."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import cli_run_import, results
from ge_api.services.cli_run_artifacts import _completed_grade_attempt_failure
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.harbor.evidence import EvidenceReason, FilesystemEvidence
from ge_core.ports.runner import RunStatus

_CONVENTION = {
    "source": "/logs/artifacts",
    "destination": "artifacts/logs/artifacts",
    "type": "directory",
    "status": "ok",
    "service": None,
    "exclude": [],
    "provenance": 1,
}
_FAILED_APP = {
    "source": "/app",
    "destination": "artifacts/app",
    "type": "directory",
    "status": "failed",
    "service": None,
    "exclude": ["node_modules", "__pycache__"],
    "provenance": 1,
}


def _graded_in_place_trial(root: Path, payload: dict[str, Any]) -> None:
    """One trial dir: *payload* as result.json and a failed `/app` copy row."""
    trial = root / "widget__lost"
    (trial / "artifacts").mkdir(parents=True)
    (trial / "result.json").write_text(json.dumps(payload))
    (trial / "artifacts" / "manifest.json").write_text(
        json.dumps([_CONVENTION, _FAILED_APP])
    )


def _payload(**fields: Any) -> dict[str, Any]:
    """A finished trial whose agent recorded output, with *fields* overriding."""
    return {
        "id": str(uuid4()),
        "task_name": "acme/widget",
        "trial_name": "widget__lost",
        "agent_info": {"name": "codex", "version": "1"},
        "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
        "verifier_result": None,
        "exception_info": None,
        **fields,
    }


def _lost(root: Path) -> bool:
    """What the reader records for the one trial under *root*."""
    [candidate] = results._read_trial_results(root).candidates
    return candidate.evidence.collection_lost


def test_the_reader_records_a_lost_copy_on_an_unscored_trial(tmp_path: Path) -> None:
    """A finished trial with no reward whose manifest holds a failed copy is lost."""
    _graded_in_place_trial(tmp_path, _payload())

    assert _lost(tmp_path) is True


def test_a_verifier_exception_beside_a_lost_copy_keeps_its_own_cause(
    tmp_path: Path,
) -> None:
    """A trial graded in place whose verifier raised keeps that cause (ruling, P4)."""
    raised = {"exception_type": "VerifierTimeoutError", "exception_message": "slow"}
    _graded_in_place_trial(tmp_path, _payload(exception_info=raised))

    assert _lost(tmp_path) is False


def test_a_scored_trial_with_a_lost_copy_keeps_its_score(tmp_path: Path) -> None:
    """A reward the verifier wrote counts whatever the manifest says."""
    _graded_in_place_trial(
        tmp_path, _payload(verifier_result={"rewards": {"reward": 0.5}})
    )

    assert _lost(tmp_path) is False


def test_a_step_reward_beside_a_lost_copy_keeps_its_score(tmp_path: Path) -> None:
    """A multi-step trial scored only in a step is not lost (review on #3359)."""
    step = {
        "step_name": "build",
        "agent_result": {"n_input_tokens": 10, "n_output_tokens": 5},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "exception_info": None,
    }
    _graded_in_place_trial(tmp_path, _payload(step_results=[step]))

    assert _lost(tmp_path) is False


class _CapturedTrialWrite(Exception):
    """Stop the mocked trial write once PostgreSQL's parameters are available."""


async def _stored_failure(
    monkeypatch: pytest.MonkeyPatch,
    evidence: results._TrialEvidence,
    trial: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The attempt failure ingest stores for a bare finished trial with *evidence*."""
    params: dict[str, Any] = {}

    async def capture(statement: Any) -> None:
        """Capture the trial upsert's parameters, then stop."""
        assert isinstance(statement, sa.Insert) and statement.table.name == "trials"
        params.update(statement.compile(dialect=postgresql.dialect()).params)
        raise _CapturedTrialWrite

    writer: Any = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                Mock(one_or_none=Mock(return_value=None)),
                Mock(one_or_none=Mock(return_value=None)),
            ]
        ),
        scalar=AsyncMock(side_effect=capture),
    )
    monkeypatch.setattr(results, "_intern_agent", AsyncMock(return_value=None))
    monkeypatch.setattr(results, "_intern_model", AsyncMock(return_value=None))
    with pytest.raises(_CapturedTrialWrite):
        await results.ingest_trial_result(
            writer,
            trial or {"id": str(uuid4())},
            job_id=uuid4(),
            _evidence=evidence,
            _quality_run=None,
            _judge_env={},
            _gateway_quantizations=(None, None),
            _uses_gateway_route=False,
            _agent_route=(None, False),
            _agent_credential_provider=None,
            _judge_credential_source=None,
            _judge_credential_provider=None,
            _judge_credential_exposed=False,
            _judge_isolation_unproven=False,
            _judge_model_exposed=False,
        )
    payload = params["harbor_payload"]
    if payload.get(ATTEMPT_OUTCOME_KEY) != "failed":
        return None
    return payload[ATTEMPT_FAILURE_KEY]


@pytest.mark.parametrize(
    ("reason", "before"),
    [
        ("batch_grader_incomplete", "verifier_not_scored"),
        ("batch_phase_not_succeeded", None),
    ],
)
async def test_a_lost_copy_fails_the_agent_phase_where_the_grader_could_not_score(
    monkeypatch: pytest.MonkeyPatch, reason: EvidenceReason, before: str | None
) -> None:
    """Packed and full-loss Batch trials whose copy was lost fail the agent phase as
    `artifact_collection_failed`, so Retry is offered instead of Regrade."""
    kept = await _stored_failure(monkeypatch, results._TrialEvidence(reason=reason))
    lost = await _stored_failure(
        monkeypatch, results._TrialEvidence(reason=reason, collection_lost=True)
    )

    assert (kept or {}).get("code") == before
    assert lost is not None
    assert (lost["phase"], lost["code"], lost["retryable"]) == (
        "agent",
        "artifact_collection_failed",
        False,
    )
    assert "artifact" in lost["message"]


async def test_an_incomplete_grader_with_no_stdout_stores_its_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ingest passes the trial exception through when the grader printed nothing."""
    failure = await _stored_failure(
        monkeypatch,
        results._TrialEvidence(reason="batch_grader_incomplete"),
        trial={
            "id": str(uuid4()),
            "exception_info": {
                "exception_type": "VerifierTimeoutError",
                "exception_message": "timed out after 600 seconds",
            },
        },
    )
    assert failure is not None
    assert failure["message"] == (
        "batch grader did not score: VerifierTimeoutError: timed out after 600 seconds"
    )


async def test_a_not_scored_verifier_beside_a_lost_copy_keeps_its_own_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verifier that said NOT SCORED recorded a reason first, so it is kept."""
    evidence = results._TrialEvidence(
        collection_lost=True, verifier_stdout="[verifier] NOT SCORED: judge failed\n"
    )

    failure = await _stored_failure(monkeypatch, evidence)

    assert failure is not None and failure["code"] == "verifier_not_scored"


async def test_a_grader_refusal_beside_a_lost_copy_keeps_its_own_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grader whose details say it did not score recorded a reason first, so that
    cause is kept (`classify_grader_refusal` runs before the lost copy, #3359)."""
    evidence = results._TrialEvidence(
        collection_lost=True,
        reward_details={"quality/score": {"unscored": "1 of 1 checks errored"}},
    )

    failure = await _stored_failure(monkeypatch, evidence)

    assert failure is not None
    assert (failure["phase"], failure["code"]) == ("verifier", "verifier_not_scored")
    assert failure["message"] == "1 of 1 checks errored"


def test_an_imported_run_whose_copy_was_lost_imports_failed() -> None:
    """CLI import status fails a lost copy with no agent error, as live ingest does."""
    payload = _payload(finished_at="2026-12-03T12:00:00Z")

    kept = cli_run_import._status(payload, evidence=results._TrialEvidence())
    lost = cli_run_import._status(
        payload, evidence=results._TrialEvidence(collection_lost=True)
    )

    assert (kept, lost) == (RunStatus.SUCCEEDED, RunStatus.FAILED)


def test_grade_admission_names_a_lost_copy_as_the_failed_attempt() -> None:
    """Admin grade admission refuses a lost copy as live ingest classifies it."""
    candidate: Any = SimpleNamespace(
        result=_payload(), evidence=results._TrialEvidence(collection_lost=True)
    )

    failure = _completed_grade_attempt_failure(candidate, graded_error=False)

    assert failure is not None and failure.code == "artifact_collection_failed"


@pytest.mark.parametrize(("phase", "lost"), [("agent", True), ("grader", False)])
def test_only_an_agent_tree_judges_a_batch_trial_by_its_own_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, lost: bool
) -> None:
    """A settled agent tree holds its own copy; a grader whose agent phase is
    unresolved holds none, so its folder names no lost copy (local review)."""
    job = tmp_path / "job"
    root = job / phase / "jobs" / "j1"
    payload = _payload()
    _graded_in_place_trial(root, payload)
    monkeypatch.setattr(results, "batch_job_dir", lambda _: job)
    for name in ("agent_phase_window", "agent_phase_result", "agent_phase_trial_dir"):
        monkeypatch.setattr(results, name, lambda _: None)
    reason = FilesystemEvidence("invalid", "batch_source_trial_mismatch", False)
    monkeypatch.setattr(
        results, "inspect_batch_runs", lambda *a, **k: {UUID(payload["id"]): reason}
    )

    assert _lost(root) is lost


def test_a_batch_grader_judges_the_copy_by_its_resolved_agent_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused regrade's grader folder has no manifest of its own, so a linked
    agent phase's failed copy names the grader trial lost (review on #3359)."""
    job = tmp_path / "job"
    root = job / "grader" / "jobs" / "j1"
    refused = {
        "exception_type": "RegradeError",
        "exception_message": "/app: collection failed in the source trial",
    }
    payload = _payload(exception_info=refused)
    grader = root / "widget__lost"
    grader.mkdir(parents=True)
    (grader / "result.json").write_text(json.dumps(payload))
    agent_trial = job / "agent" / "jobs" / "j0" / "widget__lost"
    (agent_trial / "artifacts").mkdir(parents=True)
    (agent_trial / "artifacts" / "manifest.json").write_text(
        json.dumps([_CONVENTION, _FAILED_APP])
    )
    monkeypatch.setattr(results, "batch_job_dir", lambda _: job)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(results, "agent_phase_result", lambda _: _payload())
    monkeypatch.setattr(results, "agent_phase_trial_dir", lambda _: agent_trial)
    reason = FilesystemEvidence("invalid", "batch_grader_incomplete", False)
    monkeypatch.setattr(
        results, "inspect_batch_runs", lambda *a, **k: {UUID(payload["id"]): reason}
    )

    assert _lost(root) is True


@pytest.mark.parametrize(
    "reason",
    [
        FilesystemEvidence("absent", "trial_cancelled", False),
        FilesystemEvidence("invalid", "batch_phase_not_succeeded", False),
    ],
    ids=["receipt-read", "cancelled-phase-refused-first"],
)
def test_a_cancelled_batch_grader_is_not_judged_by_its_agent_phase_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: FilesystemEvidence
) -> None:
    """Cancellation owns a cancelled trial's outcome, whichever reason the inspector
    gives it, so Retry failed never reruns cancelled work (review on #3359)."""
    job = tmp_path / "job"
    root = job / "grader" / "jobs" / "j1"
    cancelled = {"exception_type": "CancelledError", "exception_message": ""}
    payload = _payload(exception_info=cancelled)
    grader = root / "widget__lost"
    grader.mkdir(parents=True)
    (grader / "result.json").write_text(json.dumps(payload))
    agent_trial = job / "agent" / "jobs" / "j0" / "widget__lost"
    (agent_trial / "artifacts").mkdir(parents=True)
    (agent_trial / "artifacts" / "manifest.json").write_text(
        json.dumps([_CONVENTION, _FAILED_APP])
    )
    monkeypatch.setattr(results, "batch_job_dir", lambda _: job)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(results, "agent_phase_result", lambda _: _payload())
    monkeypatch.setattr(results, "agent_phase_trial_dir", lambda _: agent_trial)
    monkeypatch.setattr(
        results, "inspect_batch_runs", lambda *a, **k: {UUID(payload["id"]): reason}
    )

    assert _lost(root) is False
