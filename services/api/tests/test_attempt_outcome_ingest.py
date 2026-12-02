"""Ticket 166: an agent phase that never reached a model is a failed attempt at
ingest, never a scored zero; the run group counts it as failed, not void."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    Trial,
    TrialReward,
    UserCredential,
)
from ge_api.services import results as results_service
from ge_api.services.results import ingest_job_result, ingest_trial_result
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AGENT_NO_MODEL_CALLS,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NOT_SCORED_MARK,
    TIMEOUT_ZERO_KEY,
)
from ge_core.harbor.provider_support import gateway_channel_for
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayProtocol, gateway_protocol_definition

FINISHED = {"started_at": "2026-09-03T17:32:58Z", "finished_at": "2026-09-03T17:33:38Z"}


def _trial_result(trial_id: UUID, *, usage: int, rewards: dict[str, float]) -> dict:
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
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": usage,
            "cost_usd": None,
        },
        "agent_execution": FINISHED,
        "verifier_result": {"rewards": rewards},
        "verifier_environment_mode": "separate",
        "exception_info": None,
        "started_at": "2026-09-03T17:32:47Z",
        "finished_at": "2026-09-03T17:38:46Z",
    }


async def _rows(
    session, trial_id: UUID
) -> list[tuple[str, float | None, str, str | None]]:
    rows = await session.execute(
        sa.select(
            TrialReward.dimension,
            TrialReward.value,
            TrialReward.status,
            TrialReward.kind,
        )
        .where(TrialReward.trial_id == trial_id)
        # Byte order, so lists sorted in Python match on any server collation.
        .order_by(TrialReward.dimension.collate("C"))
    )
    return [tuple(row) for row in rows]




def _multi_step_result(trial_id: UUID, failed_step: dict | None) -> dict:
    """Trial 3c1d5ae3's shape: a scored first step, then the step under test."""
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    step = {
        "agent_execution": FINISHED,
        "agent_result": {"n_input_tokens": 412, "n_output_tokens": 30},
        "verifier": {"started_at": "2026-09-03T17:34:00Z"},
    }
    result["step_results"] = [
        {
            **step,
            "step_name": "security",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1.0}},
        },
        {
            **step,
            "step_name": "tests",
            "exception_info": failed_step,
            "verifier_result": {"rewards": {"reward": 0.0}},
        },
    ]
    return result






































NOT_SCORED_CODEX = (
    "[verifier] seeded codex login cache from CODEX_AUTH_JSON\n"
    "  | ValueError: Agent CLI 'codex' exited with code 1: Reading additional input\n"
    "  | ERROR: Your access token could not be refreshed. "
    "Please log out and sign in again.\n"
    "[verifier] NOT SCORED: rewardkit exited 1\n"
)














def test_a_no_answer_counts_only_after_agent_output() -> None:
    """The read's flag follows `answered_or_worked`: output tokens make the 0 count."""
    from ge_api.services.trial_policy import no_answer_counts
    from ge_core.harbor.attempt_outcome import NO_ANSWER, SCORE_REASON_KEY

    blank = {SCORE_REASON_KEY: NO_ANSWER}
    assert no_answer_counts(blank, 7970)
    assert not no_answer_counts(blank, 0)
    assert not no_answer_counts(blank, None)
    assert not no_answer_counts({}, 7970)


def test_a_no_answer_counts_on_a_steps_reported_output() -> None:
    """A step's output count shows the agent worked when another step's gap leaves the
    trial's total NULL, the same evidence `answered_or_worked` reads."""
    from ge_api.services.trial_policy import no_answer_counts
    from ge_core.harbor.attempt_outcome import NO_ANSWER, SCORE_REASON_KEY

    stepped = {
        SCORE_REASON_KEY: NO_ANSWER,
        "step_results": [
            {"step_name": "security", "agent_result": {"n_output_tokens": 13105}},
            {"step_name": "tests", "agent_result": {"n_output_tokens": None}},
        ],
    }
    assert no_answer_counts(stepped, None)
    silent = {**stepped, "step_results": [{"agent_result": {"n_output_tokens": 0}}]}
    assert not no_answer_counts(silent, None)






def test_gateway_usage_is_owned_by_a_single_trial_only() -> None:
    """Review C2: with rounds ≥ 2 the job-level usage landed on every trial and
    cost multiplied; a multi-trial job keeps it at the job level."""
    from ge_api.services.results import _per_trial_gateway_usage
    from ge_core.ports.gateway_route import GatewayUsage

    usage = GatewayUsage(
        requests=2, prompt_tokens=10, completion_tokens=5, spend_usd=1.25
    )
    assert _per_trial_gateway_usage(usage, 1) is usage
    assert _per_trial_gateway_usage(usage, 2) is None
    assert _per_trial_gateway_usage(None, 1) is None
























def _ingest_agent_error(trial_id: UUID, error: dict, *, split_batch: bool, **usage):
    """A graded trial whose agent raised *error*, as each lane hands it to ingest: on
    one machine in the trial, on the split Batch lane in the agent VM's record."""
    from ge_api.services.results import _TrialEvidence

    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = None if split_batch else error
    agent_result = {**result["agent_result"], **usage}
    result["agent_result"] = agent_result
    evidence = _TrialEvidence(
        authority="batch_attested" if split_batch else "host_attested",
        # The agent VM's record carries its own execution and usage beside the error.
        agent_record=(
            {
                "exception_info": error,
                "agent_execution": result["agent_execution"],
                "agent_result": agent_result,
            }
            if split_batch
            else None
        ),
    )
    return result, evidence














#: Claude Code's usage for a reply it refused (trial f8adda3f): billed, no tokens.
_BILLED_WITHOUT_TOKENS = {
    "n_input_tokens": 0,
    "n_cache_tokens": 0,
    "n_output_tokens": 0,
    "model_usage": {
        "<synthetic>": {
            "cost_usd": None,
            "n_cache_tokens": 0,
            "n_input_tokens": 0,
            "n_output_tokens": 0,
        }
    },
}












def _zero_marks(payload: dict) -> list[str]:
    """Every SE mark of an ingested 0 (`_ge_*_zero`), whichever error wrote it."""
    return sorted(k for k in payload if k.startswith("_ge_") and k.endswith("_zero"))




























