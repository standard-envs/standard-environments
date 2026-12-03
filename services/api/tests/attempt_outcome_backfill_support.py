"""Stored trials and resolved trees as ingest left them, for the attempt-outcome
backfill tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from ge_api.db.tables import Trial
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.models.market import CredentialSource

FINISHED = {"started_at": "2026-09-03T17:32:58Z", "finished_at": "2026-09-03T17:33:38Z"}

#: What the grader stored for a trial whose agent produced nothing to judge.
NO_ANSWER_DETAILS = {
    "reward": {
        "score": 0.0,
        "criteria": [],
        "note": "no agent output; judge not invoked",
    }
}


def _trial(
    *,
    usage: int = 0,
    extra: dict[str, Any] | None = None,
    trial_id: UUID | None = None,
    job_id: UUID | None = None,
) -> Trial:
    """A finished trial scored 0 whose agent used *usage* tokens, *extra* keys added."""
    payload = {
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": usage,
            "cost_usd": None,
        },
        "agent_execution": FINISHED,
        "verifier_result": {"rewards": {"reward": 0.0}},
        **(extra or {}),
    }
    return Trial(
        trial_id=trial_id or uuid4(),
        job_id=job_id or uuid4(),
        trial_name="legacy",
        task_name="apex-agents/world226-bs-01",
        agent_name="goose",
        model_name="openrouter/x:free",
        model_provider="openai",
        submitted_by="dev-admin",
        credential_source=CredentialSource.UNKNOWN,
        n_input_tokens=usage,
        n_output_tokens=usage,
        started_at=datetime(2026, 9, 3, 17, 32, tzinfo=UTC),
        harbor_payload=payload,
    )


def _refused(authority: str = "host_attested") -> dict[str, Any]:
    """The payload keys of a trial scored 0 after the agent refused the task."""
    return {
        "_ge_evidence_authority": authority,
        "finished_at": FINISHED["finished_at"],
        "exception_info": {"exception_type": "AgentSafetyRefusalError"},
    }


def _resolved(*, stored: bool = True) -> ResolvedTrialArtifacts:
    """A trial's resolved tree, the stored one when *stored*, else this host's; its
    bucket client is `reference`."""
    reference = SimpleNamespace(close=AsyncMock())
    return ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("/output/job/trial"),
        PurePosixPath("/output/job"),
        "goose",
        tree=object() if stored else None,  # type: ignore[arg-type]
        reference=reference,  # type: ignore[arg-type]
    )
