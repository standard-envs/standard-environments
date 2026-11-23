"""Stored regrades of a legacy parent: the count comes from the parent's job."""

from __future__ import annotations

from uuid import UUID, uuid4

from test_attempt_outcome_ingest import FINISHED, _rows, _trial_result

from ge_api.db.tables import Job, JobGatewayRoute, JobSubmission, Trial
from ge_api.services.results import ingest_trial_result
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GATEWAY_USAGE_KEY,
)
from ge_core.harbor.regrade_policy import SOURCE_AGENT_OUTCOME_UNKNOWN
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayUsage


async def _ingest_stored_regrade(
    session, users, *, sibling_trials: int
) -> tuple[UUID, UUID]:
    """Ingest a parent job of one zero-counter trial with answered job-scoped calls,
    plus *sibling_trials* more trials, then a stored-trial regrade of that parent."""
    from ge_api.services.results import _TrialEvidence

    parent_trial_id = uuid4()
    parent_job_id = uuid4()
    regrade_trial_id = uuid4()
    regrade_job_id = uuid4()

    session.add(
        JobSubmission(
            job_id=parent_job_id,
            submitted_by=users["contributor"],
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"parent-route-{parent_job_id}",
                model="anthropic/claude-sonnet-5",
                secret_ref=f"secret:parent-route:{parent_job_id}",
                token_id=f"gateway-token-{parent_job_id}",
            ),
        )
    )
    await session.flush()
    session.add(
        Job(
            job_id=parent_job_id,
            harbor_payload={},
            n_total_trials=1 + sibling_trials,
        )
    )
    await session.flush()
    # The job's gateway usage reaches every trial, as the job-level ingest passes it on.
    job_usage = GatewayUsage(
        requests=3, prompt_tokens=0, completion_tokens=0, spend_usd=0.0
    )
    await ingest_trial_result(
        session,
        _trial_result(parent_trial_id, usage=0, rewards={"reward": 1.0}),
        job_id=parent_job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_OAUTH,
        _gateway_usage=job_usage,
    )
    for _ in range(sibling_trials):
        await ingest_trial_result(
            session,
            _trial_result(uuid4(), usage=412, rewards={"reward": 0.0}),
            job_id=parent_job_id,
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_OAUTH,
            _gateway_usage=job_usage,
        )

    # Legacy shape: source_agent_job_id and source_agent_provenance stay null, as
    # migrations 20260922 and 20261120 left existing rows (added without backfill).
    session.add(
        JobSubmission(
            job_id=regrade_job_id,
            submitted_by=users["contributor"],
            harbor_job_config={},
            retry_of_trial_id=parent_trial_id,
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"regrade-{regrade_job_id}",
                model="judge-model",
                judge_model_quantization="Q8_0",
                secret_ref=f"secret:regrade:{regrade_job_id}",
            ),
        )
    )
    await session.flush()
    session.add(Job(job_id=regrade_job_id, harbor_payload={}))
    await session.flush()

    agent_record = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
            "cost_usd": None,
        },
        "agent_execution": FINISHED,
        "exception_info": None,
    }
    await ingest_trial_result(
        session,
        _trial_result(regrade_trial_id, usage=0, rewards={"reward": 1.0}),
        job_id=regrade_job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_OAUTH,
        _judge_credential_source=CredentialSource.BYO_OAUTH,
        _evidence=_TrialEvidence(agent_record=agent_record),
    )
    return parent_trial_id, regrade_trial_id


async def test_stored_regrade_of_a_zero_counter_parent_stays_scored(
    session, users
) -> None:
    """A stored regrade names only its retry parent, whose counters are zero.
    The parent job's answered calls prove the agent ran, so the grade stays scored."""
    parent_trial_id, regrade_trial_id = await _ingest_stored_regrade(
        session, users, sibling_trials=0
    )
    parent = await session.get(Trial, parent_trial_id)
    assert parent is not None
    assert parent.harbor_payload[GATEWAY_USAGE_KEY]["requests"] == 3
    assert parent.harbor_payload["agent_result"]["n_input_tokens"] == 0
    assert parent.harbor_payload["agent_result"]["n_output_tokens"] == 0

    trial = await session.get(Trial, regrade_trial_id)
    assert trial is not None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, regrade_trial_id) == [("reward", 1.0, "scored", None)]


async def test_stored_regrade_of_a_multi_trial_parent_is_withheld(
    session, users
) -> None:
    """A parent job with two trials shares its answered calls across both, so they
    prove nothing about the regraded trial: the grade is withheld, not scored."""
    _, regrade_trial_id = await _ingest_stored_regrade(session, users, sibling_trials=1)
    trial = await session.get(Trial, regrade_trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["code"] == SOURCE_AGENT_OUTCOME_UNKNOWN
    statuses = {status for _, _, status, _ in await _rows(session, regrade_trial_id)}
    assert statuses == {"errored"}
