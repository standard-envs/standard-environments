"""STA-571 PR 2b: failed team checkout before grading is a trial error, not 0.0."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import cli_run_import, results
from ge_api.services.cli_run_artifacts import _completed_grade_attempt_failure
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    VERIFY_CHECKOUT_FAILED,
)
from ge_core.ports.runner import RunStatus

_CHECKOUT_ERR = (
    "RuntimeError: export: checkout of main into /app failed with exit 1; "
    "stdout: (empty); stderr: RuntimeError: git rev-parse failed: "
    "fatal: Needed a single revision"
)


def _team_trial(
    root: Path,
    payload: dict[str, Any],
    ledger_rows: list[dict[str, Any]] | None,
) -> Path:
    """Write one team trial directory with *payload* and optional ledger rows."""
    trial = root / "hello-team__t1"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(json.dumps(payload))
    if ledger_rows is not None:
        (trial / "sandbox-ledger.jsonl").write_text(
            "\n".join(json.dumps(row) for row in ledger_rows) + "\n"
        )
    return trial


def _scored_zero_payload(**fields: Any) -> dict[str, Any]:
    """A finished team trial whose verifier wrote 0.0 against a stale workdir."""
    return {
        "id": str(uuid4()),
        "task_name": "acme/hello-team",
        "trial_name": "hello-team__t1",
        "agent_info": {"name": "multi-agent-harness-team", "version": "0.1.0"},
        "agent_result": {"n_input_tokens": 120, "n_output_tokens": 40},
        "verifier_result": {"rewards": {"reward": 0.0}},
        "exception_info": None,
        "finished_at": "2026-12-09T16:35:45Z",
        **fields,
    }


def test_reader_extracts_team_checkout_failure_and_skips_clean_or_cancelled(
    tmp_path: Path,
) -> None:
    """Reader extracts checkout failure and skips clean or cancelled trials."""
    failed_root = tmp_path / "failed"
    _team_trial(
        failed_root,
        _scored_zero_payload(),
        [
            {
                "ts": "2026-12-09T16:35:00+00:00",
                "event": "verify_checkout_failed",
                "when": "before_verifier",
                "error": _CHECKOUT_ERR,
            },
            {
                "ts": "2026-12-09T16:35:05+00:00",
                "event": "verifier_without_checkout",
                "workdir": "/app",
            },
        ],
    )
    [failed] = results._read_trial_results(failed_root).candidates
    assert failed.evidence.team_checkout_failure == _CHECKOUT_ERR

    clean_root = tmp_path / "clean"
    _team_trial(
        clean_root,
        _scored_zero_payload(),
        [
            {
                "ts": "2026-12-09T16:31:26.218520+00:00",
                "team_repo_seed": {
                    "workdir": "/app",
                    "seed": "0d9d0e09da3b8193bcdfb214d58c143699464571",
                    "files": 2,
                    "nested_repos_skipped": [],
                },
            },
            {
                "ts": "2026-12-09T16:35:15.290465+00:00",
                "verify_checkout": {
                    "workdir": "/app",
                    "commit": "a8901b8594fc3e3d07f9439d2590778fb5895037",
                    "aside": (
                        "/var/lib/multi-agent-harness/workdir-aside/20261209T163514"
                    ),
                },
            },
        ],
    )
    [clean] = results._read_trial_results(clean_root).candidates
    assert clean.evidence.team_checkout_failure is None

    cancelled_root = tmp_path / "cancelled"
    _team_trial(
        cancelled_root,
        _scored_zero_payload(
            exception_info={"exception_type": "CancelledError", "exception_message": ""}
        ),
        [
            {
                "ts": "2026-12-09T16:35:00+00:00",
                "event": "verifier_without_checkout",
                "workdir": "/app",
            }
        ],
    )
    [cancelled] = results._read_trial_results(cancelled_root).candidates
    assert cancelled.evidence.team_checkout_failure is None


class _CapturedTrialWrite(Exception):
    """Stop mocked trial write once PostgreSQL insert parameters are captured."""


async def _stored_failure(
    monkeypatch: pytest.MonkeyPatch,
    evidence: results._TrialEvidence,
    trial: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the stored attempt failure dict for *trial* with *evidence*, or None."""
    params: dict[str, Any] = {}

    async def capture(statement: Any) -> None:
        """Capture trial insert params and abort before DB execution."""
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
            trial or _scored_zero_payload(),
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


async def test_ingest_marks_failed_team_checkout_as_trial_error_not_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 0.0 reward with failed team checkout ingests as `verify_checkout_failed`."""
    scored = await _stored_failure(monkeypatch, results._TrialEvidence())
    assert scored is None

    failed = await _stored_failure(
        monkeypatch,
        results._TrialEvidence(team_checkout_failure=_CHECKOUT_ERR),
    )
    assert failed is not None
    assert (failed["phase"], failed["code"], failed["retryable"]) == (
        "verifier",
        VERIFY_CHECKOUT_FAILED,
        True,
    )
    assert failed["message"] == _CHECKOUT_ERR


async def test_grader_refusal_outranks_team_checkout_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit grader refusal keeps `verifier_not_scored` over checkout failure."""
    failure = await _stored_failure(
        monkeypatch,
        results._TrialEvidence(
            team_checkout_failure=_CHECKOUT_ERR,
            reward_details={"quality/score": {"unscored": "judge crashed"}},
        ),
    )
    assert failure is not None
    assert failure["code"] == "verifier_not_scored"


def test_cli_import_and_grade_admission_match_ingest_for_checkout_failure() -> None:
    """CLI import status and admin grade admission both fail `team_checkout_failure`."""
    clean_ev = results._TrialEvidence()
    failed_ev = results._TrialEvidence(team_checkout_failure=_CHECKOUT_ERR)

    normal = _scored_zero_payload()
    assert cli_run_import._status(normal, evidence=clean_ev) is RunStatus.SUCCEEDED
    assert cli_run_import._status(normal, evidence=failed_ev) is RunStatus.FAILED

    timed_out = _scored_zero_payload(
        exception_info={"exception_type": "AgentTimeoutError", "exception_message": "t"}
    )
    assert cli_run_import._status(timed_out, evidence=clean_ev) is RunStatus.SUCCEEDED
    assert cli_run_import._status(timed_out, evidence=failed_ev) is RunStatus.FAILED

    candidate: Any = SimpleNamespace(result=normal, evidence=failed_ev)
    admitted = _completed_grade_attempt_failure(candidate, graded_error=False)
    assert admitted is not None
    assert (admitted.phase, admitted.code, admitted.retryable) == (
        "verifier",
        VERIFY_CHECKOUT_FAILED,
        True,
    )


def test_batch_regrade_reader_reads_ledger_from_agent_phase_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Batch grader-only regrade reads `sandbox-ledger.jsonl` from its agent phase."""
    from uuid import UUID

    from ge_core.harbor.evidence import FilesystemEvidence

    job = tmp_path / "job"
    root = job / "grader" / "jobs" / "j1"
    payload = _scored_zero_payload()
    grader = root / "hello-team__g1"
    grader.mkdir(parents=True)
    (grader / "result.json").write_text(json.dumps(payload))

    agent_trial = job / "agent" / "jobs" / "j0" / "hello-team__a1"
    agent_trial.mkdir(parents=True)
    (agent_trial / "sandbox-ledger.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-12-09T16:35:00+00:00",
                "event": "verify_checkout_failed",
                "when": "before_verifier",
                "error": _CHECKOUT_ERR,
            }
        )
        + "\n"
    )
    monkeypatch.setattr(results, "batch_job_dir", lambda _: job)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(
        results,
        "agent_phase_result",
        lambda _: _scored_zero_payload(verifier_result=None),
    )
    monkeypatch.setattr(results, "agent_phase_trial_dir", lambda _: agent_trial)
    ev = FilesystemEvidence("batch_attested", None, False)
    monkeypatch.setattr(
        results, "inspect_batch_runs", lambda *a, **k: {UUID(payload["id"]): ev}
    )

    [candidate] = results._read_trial_results(root).candidates
    assert candidate.evidence.team_checkout_failure == _CHECKOUT_ERR
