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


async def test_zero_usage_ingests_as_a_failed_attempt_with_errored_rewards(
    session, users
) -> None:
    """Live 2026-09-03: the verifier scored an empty answer 0; that 0 must not be
    a score, and the failure must be structured and visible."""
    trial_id = uuid4()
    n_rewards, _ = await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"reward": 0.0, "mean_score": 0.0}),
        submitted_by="dev-admin",
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None and trial.exception_type is None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["phase"] == "agent" and failure["code"] == AGENT_NO_MODEL_CALLS
    assert failure["retryable"] is True
    # The verifier's numbers are retained in the document, not as scores.
    assert trial.harbor_payload["verifier_result"]["rewards"]["reward"] == 0.0
    assert n_rewards == 2
    assert await _rows(session, trial_id) == [
        ("mean_score", None, "errored", "agent_failed"),
        ("reward", None, "errored", "agent_failed"),
    ]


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


async def test_a_step_that_crashed_in_agent_setup_ingests_as_a_failed_attempt(
    session, users
) -> None:
    """Principal, 2026-10-14: an infrastructure failure in any step is not a 0."""
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _multi_step_result(
            trial_id,
            {
                "exception_type": "NonZeroAgentExitCodeError",
                "exception_message": "rm: cannot remove hooks.json: Permission denied",
            },
        ),
        submitted_by="dev-admin",
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["phase"] == "agent"
    assert failure["message"].startswith("step tests:")
    assert {status for _, _, status, _ in await _rows(session, trial_id)} == {"errored"}


async def test_clean_steps_with_a_real_zero_stay_scored(session, users) -> None:
    """An 8-step run whose steps all ran keeps its 0 as a score."""
    trial_id = uuid4()
    await ingest_trial_result(
        session, _multi_step_result(trial_id, None), submitted_by="dev-admin"
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload


async def test_a_real_zero_from_an_agent_that_called_the_model_stays_scored(
    session, users
) -> None:
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=412, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]


async def test_canonical_model_identity_preserves_the_funding_provider(
    session, users
) -> None:
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=412, rewards={"reward": 1.0}),
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        _canonical_model_name="cheaperinference/gpt-4.1-nano",
        _canonical_model_provider="cheaperinference",
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.model_name == "cheaperinference/gpt-4.1-nano"
    assert trial.model_provider == "cheaperinference"
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["model_name"] == "gpt-4.1-nano"


async def test_evaluation_identity_keeps_first_persisted_funding_source(
    session, users
) -> None:
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_OAUTH,
    )
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.credential_source is CredentialSource.BYO_OAUTH
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["credential_source"] == "byo_oauth"


@pytest.mark.parametrize("via_job_ingest", [True, False])
async def test_task_default_judge_without_credential_has_live_evaluation_config(
    session, users, via_job_ingest
) -> None:
    trial_id = uuid4()
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            harbor_job_config={},
        )
    )
    await session.flush()

    trial_result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    if via_job_ingest:
        await ingest_job_result(
            session,
            job_id,
            {"id": str(uuid4()), "trial_results": [trial_result]},
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_API_KEY,
        )
    else:
        session.add(Job(job_id=job_id, harbor_payload={}))
        await session.flush()
        await ingest_trial_result(
            session,
            trial_result,
            job_id=job_id,
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_API_KEY,
        )

    trial = await session.get(Trial, trial_id)
    assert trial is not None and trial.evaluation_config is not None
    assert trial.evaluation_config["judge"]["backend"] == "task_default"
    assert "credential_source" not in trial.evaluation_config["judge"]


@pytest.mark.parametrize("via_job_ingest", [True, False])
async def test_task_default_judge_binding_provider_is_in_live_identity(
    session, users, via_job_ingest
) -> None:
    trial_id = uuid4()
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            harbor_job_config={},
        )
    )
    credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label=f"judge-{job_id}",
        secret_ref=f"test:judge-{job_id}",
        fingerprint=uuid4().hex,
        hint="task default judge",
    )
    session.add(credential)
    await session.flush()
    session.add(
        JobCredential(
            job_id=job_id,
            role=CredentialRole.JUDGE,
            credential_id=credential.credential_id,
        )
    )
    await session.flush()

    trial_result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    if via_job_ingest:
        await ingest_job_result(
            session,
            job_id,
            {"id": str(uuid4()), "trial_results": [trial_result]},
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_API_KEY,
        )
    else:
        session.add(Job(job_id=job_id, harbor_payload={}))
        await session.flush()
        await ingest_trial_result(
            session,
            trial_result,
            job_id=job_id,
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_API_KEY,
        )

    trial = await session.get(Trial, trial_id)
    assert trial is not None and trial.evaluation_config is not None
    assert trial.evaluation_config["judge"]["credential_provider"] == "anthropic"


async def test_direct_ingest_uses_gateway_route_with_byo_agent_credential(
    session, users
) -> None:
    job_id = uuid4()
    trial_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"byo-route-{job_id}",
                model="anthropic/claude-sonnet-5",
                secret_ref=f"secret:byo-route:{job_id}",
            ),
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, harbor_payload={}))
    await session.flush()

    agent_channel = gateway_channel_for("claude-code")
    agent_env = agent_channel.runtime_env(key="unused", base_url="https://gateway.test")
    agent_env[agent_channel.api_key_env] = f"${{{agent_channel.api_key_env}}}"
    verifier_channel = gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE)
    verifier_env = verifier_channel.runtime_env(
        key="unused", base_url="https://gateway.test"
    )
    verifier_env[verifier_channel.api_key_env] = f"${{{verifier_channel.api_key_env}}}"
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = {
        "name": "claude-code",
        "version": "1.2.3",
        "model_info": {"provider": "anthropic", "name": "claude-sonnet-5"},
    }
    result["config"] = {
        "agent": {
            "name": "claude-code",
            "model_name": "anthropic/claude-sonnet-5",
            "env": agent_env,
        },
        "verifier": {"env": verifier_env},
    }

    await ingest_trial_result(
        session,
        result,
        job_id=job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_API_KEY,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None and trial.evaluation_config is not None


async def test_live_ingest_excludes_shared_gateway_key_with_distinct_judge_model(
    session, users
) -> None:
    job_id = uuid4()
    trial_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            harbor_job_config={"agents": [{"name": "claude-code"}]},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"shared-route-{job_id}",
                model="anthropic/claude-sonnet-5",
                judge_model="anthropic/claude-opus-5",
                secret_ref=f"secret:shared-route:{job_id}",
            ),
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, harbor_payload={}))
    await session.flush()

    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=412, rewards={"reward": 1.0}),
        job_id=job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_API_KEY,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.evaluation_config is None
    assert trial.evaluation_config_digest is None


@pytest.mark.parametrize("credentials_shared", [True, False])
@pytest.mark.parametrize("via_job_ingest", [True, False])
@pytest.mark.parametrize("submitted_before_isolation", [True, False])
async def test_gcp_role_channels_keep_agent_and_judge_credentials_comparable(
    session, users, via_job_ingest, credentials_shared, submitted_before_isolation
) -> None:
    trial_id = uuid4()
    job_id = uuid4()
    agent_credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"agent-{job_id}",
        secret_ref=f"test:agent-{job_id}",
        fingerprint=uuid4().hex,
        hint="agent credential",
    )
    judge_credential = (
        agent_credential
        if credentials_shared
        else UserCredential(
            user_id=users["contributor"],
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label=f"judge-{job_id}",
            secret_ref=f"test:judge-{job_id}",
            fingerprint=uuid4().hex,
            hint="distinct judge credential",
        )
    )
    session.add(agent_credential)
    if judge_credential is not agent_credential:
        session.add(judge_credential)
    await session.flush()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            environment="gcpbatch",
            submitted_at=datetime(
                2026,
                9,
                21 if submitted_before_isolation else 22,
                tzinfo=UTC,
            ),
            harbor_job_config={"agents": [{"name": "claude-code"}]},
        )
    )
    session.add_all(
        [
            JobCredential(
                job_id=job_id,
                role=CredentialRole.AGENT,
                credential_id=agent_credential.credential_id,
            ),
            JobCredential(
                job_id=job_id,
                role=CredentialRole.JUDGE,
                credential_id=judge_credential.credential_id,
            ),
        ]
    )
    session.add_all(
        [
            JobEnv(job_id=job_id, name="REWARDKIT_JUDGE", value="claude-code"),
            JobEnv(
                job_id=job_id,
                name="REWARDKIT_MODEL",
                value="claude-haiku-4-5-20251001",
            ),
        ]
    )
    await session.flush()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = {
        "name": "claude-code",
        "version": "2.1.266",
        "model_info": {"name": "claude-sonnet-5", "provider": "anthropic"},
    }
    result["config"] = {
        "agent": {
            "name": "claude-code",
            "model_name": "anthropic/claude-sonnet-5",
            "kwargs": {"reasoning_effort": "xhigh"},
        }
    }

    if via_job_ingest:
        await ingest_job_result(
            session,
            job_id,
            {"id": str(uuid4()), "trial_results": [result]},
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_OAUTH,
            credential_id=agent_credential.credential_id,
        )
    else:
        session.add(Job(job_id=job_id, harbor_payload={}))
        await session.flush()
        await ingest_trial_result(
            session,
            result,
            job_id=job_id,
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_OAUTH,
            credential_id=agent_credential.credential_id,
        )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    comparable = credentials_shared or not submitted_before_isolation
    if comparable:
        assert trial.evaluation_config is not None
        assert trial.evaluation_config["judge"]["model"] == (
            "claude-haiku-4-5-20251001"
        )
        assert trial.evaluation_config_digest is not None
    else:
        assert trial.evaluation_config is None
        assert trial.evaluation_config_digest is None


@pytest.mark.parametrize("via_job_ingest", [True, False])
@pytest.mark.parametrize("agent_credential_from_source", [True, False])
async def test_live_ingest_accepts_masked_runner_owned_antigravity_oauth_path(
    session, users, via_job_ingest, agent_credential_from_source
) -> None:
    job_id = uuid4()
    source_job_id = uuid4() if agent_credential_from_source else None
    trial_id = uuid4()
    agent_credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"agent-{job_id}",
        secret_ref=f"test:agent-{job_id}",
        fingerprint=uuid4().hex,
        hint="agent credential",
    )
    judge_credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"judge-{job_id}",
        secret_ref=f"test:judge-{job_id}",
        fingerprint=uuid4().hex,
        hint="judge credential",
    )
    session.add_all([agent_credential, judge_credential])
    await session.flush()
    if source_job_id is not None:
        session.add(
            JobSubmission(
                job_id=source_job_id,
                submitted_by=users["contributor"],
                environment="gcpbatch",
                harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
            )
        )
        await session.flush()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            environment="gcpbatch",
            source_agent_job_id=source_job_id,
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    )
    session.add_all(
        [
            JobCredential(
                job_id=source_job_id or job_id,
                role=CredentialRole.AGENT,
                credential_id=agent_credential.credential_id,
            ),
            JobCredential(
                job_id=job_id,
                role=CredentialRole.JUDGE,
                credential_id=judge_credential.credential_id,
            ),
            JobEnv(job_id=job_id, name="REWARDKIT_JUDGE", value="claude-code"),
            JobEnv(
                job_id=job_id,
                name="REWARDKIT_MODEL",
                value="claude-haiku-4-5-20251001",
            ),
        ]
    )
    await session.flush()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = {
        "name": "antigravity-cli",
        "version": "1.1.28",
        "model_info": {
            "name": "gemini-3.8-flash-high",
            "provider": "antigravity",
        },
    }
    result["config"] = {
        "agent": {
            "name": "antigravity-cli",
            "model_name": "antigravity/gemini-3.8-flash-high",
            "env": {"AGY_AUTH_JSON_PATH": "/wor****son"},
            "kwargs": {},
        }
    }

    if via_job_ingest:
        await ingest_job_result(
            session,
            job_id,
            {"id": str(uuid4()), "trial_results": [result]},
            submitted_by=users["contributor"],
            credential_id=agent_credential.credential_id,
            credential_source=CredentialSource.BYO_OAUTH,
        )
    else:
        session.add(Job(job_id=job_id, harbor_payload={}))
        await session.flush()
        await ingest_trial_result(
            session,
            result,
            job_id=job_id,
            submitted_by=users["contributor"],
            credential_id=agent_credential.credential_id,
            credential_source=CredentialSource.BYO_OAUTH,
        )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["model_name"] == "gemini-3.8-flash-high"
    assert trial.evaluation_config["judge"]["model"] == ("claude-haiku-4-5-20251001")
    assert trial.evaluation_config_digest is not None


async def test_live_ingest_names_a_regrade_whose_source_run_cannot_be_proven(
    session, users
) -> None:
    """A regrade of an imported trial, with no source agent job, stores no record and
    names `regrade_source_unproven` at ingest (Actions review)."""
    from test_evaluation_config_backfill import _trial

    original = _trial()
    session.add(original)
    await session.flush()
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            harbor_job_config={"agents": [{"name": "codex"}]},
            retry_of_trial_id=original.trial_id,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, harbor_payload={}))
    await session.flush()
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = original.harbor_payload["agent_info"]
    result["config"] = original.harbor_payload["config"]

    await ingest_trial_result(
        session,
        result,
        job_id=job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_API_KEY,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.evaluation_config is None
    assert trial.evaluation_config_digest is None
    assert trial.evaluation_config_unrecorded == "regrade_source_unproven"


async def test_regrade_by_an_api_key_judge_proves_its_config_under_the_agents_sign_in(
    session, users
) -> None:
    """Production regrade 9bc9cbb2 (2026-11-03): its job carries the API-key judge's
    source, yet its agy agent signed in on the source job, which the config states."""
    source_job_id, job_id, root_id, trial_id = uuid4(), uuid4(), uuid4(), uuid4()
    agent_credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"agent-{job_id}",
        secret_ref=f"test:agent-{job_id}",
        fingerprint=uuid4().hex,
        hint="agent credential",
    )
    judge_credential = UserCredential(
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label=f"judge-{job_id}",
        secret_ref=f"test:judge-{job_id}",
        fingerprint=uuid4().hex,
        hint="judge credential",
    )
    session.add_all([agent_credential, judge_credential])
    session.add(
        JobSubmission(
            job_id=source_job_id,
            submitted_by=users["contributor"],
            environment="gcpbatch",
            credential_source=CredentialSource.BYO_OAUTH,
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    )
    await session.flush()
    session.add(Job(job_id=source_job_id, harbor_payload={}))
    await session.flush()
    session.add(
        Trial(
            trial_id=root_id,
            job_id=source_job_id,
            trial_name="root",
            task_name="org/task",
            agent_name="antigravity-cli",
            model_name="gemini-3.8-flash",
            model_provider="antigravity",
            submitted_by=users["contributor"],
            credential_source=CredentialSource.BYO_OAUTH,
            harbor_payload={},
        )
    )
    await session.flush()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            environment="gcpbatch",
            credential_source=CredentialSource.BYO_API_KEY,
            retry_of_trial_id=root_id,
            source_agent_job_id=source_job_id,
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    )
    session.add_all(
        [
            JobCredential(
                job_id=source_job_id,
                role=CredentialRole.AGENT,
                credential_id=agent_credential.credential_id,
            ),
            JobCredential(
                job_id=job_id,
                role=CredentialRole.JUDGE,
                credential_id=judge_credential.credential_id,
            ),
            JobEnv(job_id=job_id, name="REWARDKIT_JUDGE", value="claude-code"),
            JobEnv(job_id=job_id, name="REWARDKIT_MODEL", value="claude-haiku-5-5"),
        ]
    )
    await session.flush()
    session.add(Job(job_id=job_id, harbor_payload={}))
    await session.flush()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["agent_info"] = {
        "name": "antigravity-cli",
        "version": "1.1.28",
        "model_info": {"name": "gemini-3.8-flash", "provider": "antigravity"},
    }
    result["config"] = {
        "agent": {
            "name": "antigravity-cli",
            "model_name": "antigravity/gemini-3.8-flash",
            "env": {
                "AGY_AUTH_JSON_PATH": "/wor****son",
                "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
            },
            "kwargs": {},
        }
    }

    await ingest_trial_result(
        session,
        result,
        job_id=job_id,
        submitted_by=users["contributor"],
        credential_id=judge_credential.credential_id,
        credential_source=CredentialSource.BYO_API_KEY,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.credential_source is CredentialSource.BYO_API_KEY
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["credential_source"] == "byo_oauth"
    assert trial.evaluation_config_digest is not None


async def test_funding_source_recomputation_preserves_self_hosted_quantization(
    session, users, monkeypatch
) -> None:
    trial_id = uuid4()
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"]["name"] = "kimi-code"
    result["agent_info"]["model_info"] = {"name": alias, "provider": None}
    result["config"] = {"agent": {"model_name": alias, "kwargs": {}}}
    captured: list[dict[str, object]] = []

    def capture_evaluation_config(_payload, **kwargs):
        captured.append(dict(kwargs))
        return {"credential_source": kwargs["credential_source"].value}, (
            "sha256:" + "0" * 64
        )

    monkeypatch.setattr(
        results_service, "evaluate_configuration", capture_evaluation_config
    )

    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_OAUTH,
        _gateway_quantizations=("Q4_K_M", None),
    )
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        _gateway_quantizations=("Q4_K_M", None),
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.credential_source is CredentialSource.BYO_OAUTH
    assert captured[-1]["credential_source"] is CredentialSource.BYO_OAUTH
    assert captured[-1]["model_quantization"] == "Q4_K_M"


@pytest.mark.parametrize("replacement_has_gateway_route", [True, False])
async def test_regrade_keeps_source_agent_quantization_and_uses_replacement_judge(
    session, users, monkeypatch, replacement_has_gateway_route
) -> None:
    trial_id = uuid4()
    source_job_id = uuid4()
    regrade_job_id = uuid4()
    alias = "sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"
    captured_quantizations = []

    def capture_evaluation_config(_payload, **kwargs):
        quantizations = {
            "model_quantization": kwargs["model_quantization"],
            "judge_model_quantization": kwargs["judge_model_quantization"],
        }
        captured_quantizations.append(quantizations)
        return quantizations, "sha256:" + "0" * 64

    monkeypatch.setattr(
        results_service, "evaluate_configuration", capture_evaluation_config
    )
    source = JobSubmission(
        job_id=source_job_id,
        submitted_by=users["contributor"],
        harbor_job_config={},
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.test",
            key_alias=f"source-{source_job_id}",
            model=alias,
            model_quantization="Q4_K_M",
            secret_ref=f"secret:source:{source_job_id}",
        ),
    )
    session.add(source)
    await session.flush()
    session.add(Job(job_id=source_job_id, harbor_payload={}))
    await session.flush()

    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"]["name"] = "kimi-code"
    result["agent_info"]["model_info"] = {"name": alias, "provider": None}
    result["config"] = {"agent": {"model_name": alias, "kwargs": {}}}
    await ingest_trial_result(
        session,
        result,
        job_id=source_job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_OAUTH,
    )

    replacement = JobSubmission(
        job_id=regrade_job_id,
        submitted_by=users["contributor"],
        harbor_job_config={},
        retry_of_trial_id=trial_id,
        source_agent_job_id=source_job_id,
        gateway_route=(
            JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"regrade-{regrade_job_id}",
                model="judge-model",
                judge_model_quantization="Q8_0",
                secret_ref=f"secret:regrade:{regrade_job_id}",
            )
            if replacement_has_gateway_route
            else None
        ),
    )
    session.add(replacement)
    await session.flush()
    session.add(Job(job_id=regrade_job_id, harbor_payload={}))
    await session.flush()

    await ingest_trial_result(
        session,
        result,
        job_id=regrade_job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_OAUTH,
        _judge_credential_source=CredentialSource.BYO_OAUTH,
    )
    await ingest_trial_result(
        session,
        result,
        job_id=regrade_job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_OAUTH,
        _judge_credential_source=CredentialSource.BYO_OAUTH,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None and trial.evaluation_config is not None
    assert trial.evaluation_config["model_quantization"] == "Q4_K_M"
    assert trial.evaluation_config["judge_model_quantization"] == (
        "Q8_0" if replacement_has_gateway_route else None
    )
    assert captured_quantizations[-1] == trial.evaluation_config


async def test_cached_absent_judge_credential_is_not_queried_again(
    session, users, monkeypatch
) -> None:
    trial_id = uuid4()
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by=users["contributor"],
            harbor_job_config={},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, harbor_payload={}))
    await session.flush()
    original_scalar = AsyncSession.scalar

    async def scalar_without_judge_lookup(self, statement, *args, **kwargs):
        assert "FROM job_credentials" not in str(statement)
        return await original_scalar(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", scalar_without_judge_lookup)
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=412, rewards={"reward": 1.0}),
        job_id=job_id,
        submitted_by=users["contributor"],
        credential_source=CredentialSource.BYO_API_KEY,
        _judge_env={},
        _gateway_quantizations=(None, None),
        _judge_credential_source=None,
    )


async def test_untrusted_trajectory_steps_cannot_clear_no_model_call_failure(
    session, users
) -> None:
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"reward": 1.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(agent_model_calls=3),
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
    assert await _rows(session, trial_id) == [
        ("reward", None, "errored", "agent_failed")
    ]


async def test_a_raw_attempt_outcome_in_the_harbor_document_is_not_authority(
    session, users
) -> None:
    """Only the platform writes `_ge_attempt_*`; a document claiming failure
    with real usage is ingested as the scored trial it is."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=9, rewards={"reward": 1.0})
    result[ATTEMPT_OUTCOME_KEY] = "failed"
    result[ATTEMPT_FAILURE_KEY] = {
        "phase": "agent",
        "code": "forged",
        "retryable": True,
    }
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert ATTEMPT_FAILURE_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 1.0, "scored", None)]


NOT_SCORED_CODEX = (
    "[verifier] seeded codex login cache from CODEX_AUTH_JSON\n"
    "  | ValueError: Agent CLI 'codex' exited with code 1: Reading additional input\n"
    "  | ERROR: Your access token could not be refreshed. "
    "Please log out and sign in again.\n"
    "[verifier] NOT SCORED: rewardkit exited 1\n"
)


async def test_a_judge_that_could_not_grade_ingests_as_a_verifier_failure(
    session, users
) -> None:
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=1200, rewards={})
    result["verifier_result"] = None
    result["exception_info"] = {
        "exception_type": "RewardFileNotFoundError",
        "exception_message": "No reward file found at .../verifier/reward.txt",
        "occurred_at": "2026-09-03T21:04:16Z",
    }

    n_rewards, _ = await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(verifier_stdout=NOT_SCORED_CODEX),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert n_rewards == 0
    assert trial.harbor_payload["_ge_attempt_outcome"] == "failed"
    failure = trial.harbor_payload["_ge_attempt_failure"]
    assert failure["phase"] == "verifier"
    assert failure["code"] == "judge_credential_unusable"
    assert failure["retryable"] is False
    assert "access token could not be refreshed" in failure["message"]


async def test_gateway_usage_fills_counters_a_harness_left_at_zero(
    session, users
) -> None:
    from ge_core.ports.gateway_route import GatewayUsage

    trial_id = uuid4()
    usage = GatewayUsage(
        requests=29, prompt_tokens=2306656, completion_tokens=55778, spend_usd=0.0
    )

    n_rewards, _ = await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
        _gateway_usage=usage,
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert n_rewards == 1
    assert "_ge_attempt_outcome" not in trial.harbor_payload
    assert (trial.n_input_tokens, trial.n_output_tokens) == (2306656, 55778)
    assert trial.cost_usd is None
    assert trial.harbor_payload["_ge_gateway_usage"] == {
        "requests": 29,
        "prompt_tokens": 2306656,
        "completion_tokens": 55778,
        "spend_usd": 0.0,
        "failed_requests": 0,
        "scope": "job",
    }


async def test_a_gateway_that_saw_no_requests_fails_the_attempt(session, users) -> None:
    from ge_core.ports.gateway_route import GatewayUsage

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=1500, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
        _gateway_usage=GatewayUsage(0, 0, 0, 0.0),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload["_ge_attempt_outcome"] == "failed"
    assert trial.harbor_payload["_ge_attempt_failure"]["code"] == "agent_no_model_calls"


async def test_a_regrade_whose_agent_vm_never_started_fails_the_agent_phase(
    session, users
) -> None:
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=0, rewards={})
    result["verifier_result"] = None
    result["exception_info"] = {
        "exception_type": "RegradeError",
        "exception_message": "cannot regrade source trial: collection failed",
    }
    agent_record = {
        "exception_info": {
            "exception_type": "RuntimeError",
            "exception_message": (
                "Docker compose command failed. Image apex-accounting-env:0.1.0 "
                "Error pull access denied for apex-accounting-env"
            ),
        }
    }

    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(agent_record=agent_record),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    failure = trial.harbor_payload["_ge_attempt_failure"]
    assert (failure["phase"], failure["code"]) == (
        "agent",
        "environment_image_unavailable",
    )
    assert failure["retryable"] is False


async def test_a_regrade_whose_source_agent_made_no_model_calls_fails_the_agent_phase(
    session, users
) -> None:
    """The grader payload shows model usage (it's the grading call, not the
    source agent's), so the agent phase must be classified from agent_record."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=999, rewards={"reward": 0.0})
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
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(agent_record=agent_record),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload["_ge_attempt_outcome"] == "failed"
    failure = trial.harbor_payload["_ge_attempt_failure"]
    assert (failure["phase"], failure["code"]) == ("agent", AGENT_NO_MODEL_CALLS)
    assert failure["retryable"] is True


async def test_a_zero_the_verifier_never_judged_is_scored_with_a_no_answer_reason(
    session, users
) -> None:
    """goose hit its output limit and answered nothing; rewardkit wrote
    `note: no agent output; judge not invoked` (2026-09-03). The attempt is a
    scored zero, and the reason travels with it."""
    from ge_api.services.results import _TrialEvidence
    from ge_api.services.trial_projection import trial_read
    from ge_core.harbor.attempt_outcome import NO_ANSWER, SCORE_REASON_KEY
    from ge_core.ports.identity import Principal, Role

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=7_498_504, rewards={"mean_score": 0.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            reward_details={
                "mean_score": {
                    "score": 0.0,
                    "kind": "deterministic",
                    "criteria": [],
                    "note": "no agent output; judge not invoked",
                }
            },
            reward_details_present=True,
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert trial.harbor_payload[SCORE_REASON_KEY] == NO_ANSWER
    assert await _rows(session, trial_id) == [("mean_score", 0.0, "scored", None)]
    read = trial_read(
        trial, Principal(user_id="dev-admin", role=Role.ADMIN), scored=False
    )
    assert read.score_reason == NO_ANSWER
    assert read.no_answer_counts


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


async def test_a_failed_attempt_with_an_aggregate_error_sidecar_ingests(
    session, users
) -> None:
    """Review C3: the scored→errored rewrite met the aggregate sidecar guard and
    raised "duplicate reward dimension has conflicting values"; the sidecar is
    redundant once the attempt failure already owns the dimension."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    n_rewards, _ = await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            reward_errors={
                "reward": {
                    "status": "errored",
                    "error": "judge skipped: no agent output",
                    "kind": "aggregate",
                }
            }
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert n_rewards == 1
    assert await _rows(session, trial_id) == [
        ("reward", None, "errored", "agent_failed")
    ]


async def test_the_agent_record_failure_detail_is_scrubbed(session, users) -> None:
    """Review: classify_agent_record's message was the one failure detail that
    bypassed scrub(); a VM exception echoing a token must not reach the row."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    token = "sk-ant-api03-" + "q" * 60
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=1200, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            agent_record={
                "exception_info": {
                    "exception_type": "RuntimeError",
                    "exception_message": f"docker: pull failed with key {token}",
                }
            }
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    message = trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"]
    assert token not in message and "RuntimeError" in message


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


async def test_a_multi_trial_gateway_job_keeps_its_zero_counter_trials_scored(
    session, users
) -> None:
    """Codex review: cost stays at the job level, but the gateway's request
    count is still the evidence that the job reached a model."""
    from ge_core.ports.gateway_route import GatewayUsage

    trial_id = uuid4()
    usage = GatewayUsage(
        requests=29, prompt_tokens=2306656, completion_tokens=55778, spend_usd=1.25
    )

    n_rewards, _ = await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
        _gateway_usage=usage,
        _trials_in_job=3,
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert n_rewards == 1
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert trial.cost_usd is None
    assert trial.n_input_tokens != 2306656
    assert trial.harbor_payload["_ge_gateway_usage"]["scope"] == "job"


async def test_a_gateway_whose_every_request_failed_fails_the_attempt(
    session, users
) -> None:
    """Codex review: a refused request reached no model; four failures and no
    success is not evidence of a model call."""
    from ge_core.ports.gateway_route import GatewayUsage

    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"reward": 0.0}),
        submitted_by="dev-admin",
        _gateway_usage=GatewayUsage(4, 0, 0, 0.0, failed_requests=4),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS


async def test_a_batch_grader_attested_incomplete_ingests_as_a_verifier_failure(
    session, users
) -> None:
    """166: a Batch regrade whose grader wrote NOT SCORED with no verifier
    result is attested `batch_grader_incomplete`; sidecars are gated off for
    `invalid` authority, so the attestation itself must carry the failure."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=1200, rewards={})
    result["verifier_result"] = None

    n_rewards, _ = await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(reason="batch_grader_incomplete", authority="invalid"),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert n_rewards == 0
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["phase"] == "verifier"
    assert failure["code"] == "verifier_not_scored"
    assert failure["retryable"] is True


async def test_a_batch_grader_refused_a_judge_model_names_it_and_is_not_retryable(
    session, users
) -> None:
    """Job fc49424d (2026-09-15): the grader VM's judge CLI was refused its model.
    The attestation carries the provider's own words and says as-is retry fails."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=1200, rewards={})
    result["verifier_result"] = None
    stdout = (
        "[verifier] grading\n"
        "    | ValueError: Agent CLI 'codex' exited with code 1: model: gpt-5.4-mini\n"
        '    | ERROR: {"type":"error","status":400,"error":{"type":'
        '"invalid_request_error","message":"The \'gpt-5.4-mini\' model is not '
        'supported when using Codex with a ChatGPT account."}}\n'
        "[verifier] NOT SCORED: rewardkit exited 1\n"
    )

    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            reason="batch_grader_incomplete",
            authority="invalid",
            verifier_stdout=stdout,
        ),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["phase"] == "verifier"
    assert failure["code"] == "judge_model_unsupported"
    assert failure["retryable"] is False
    assert "'gpt-5.4-mini' model is not supported" in failure["message"]


async def test_a_regrade_only_job_fails_with_the_graders_own_reason(
    session, users
) -> None:
    """Job 8228b53f (2026-10-30): the grader's stdout, not Harbor's
    RewardFileNotFoundError, reaches the attempt failure of an unscored regrade."""
    from pathlib import Path

    from ge_api.services.results import _TrialEvidence

    stdout = (
        Path(__file__).parents[3]
        / "packages/ge-core/tests/fixtures/regrade_verifier_stdout/bart.txt"
    ).read_text()
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=1200, rewards={})
    result["verifier_result"] = None
    result["exception_info"] = {"exception_type": "RewardFileNotFoundError"}

    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            reason="batch_regrade_agent_elsewhere",
            authority="invalid",
            verifier_stdout=stdout,
        ),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["phase"] == "verifier"
    assert failure["code"] == "verifier_not_scored"
    assert "API-key authentication is disabled" in failure["message"]


@pytest.mark.parametrize("verifier_result", [{}, {"rewards": None}, {"rewards": {}}])
async def test_a_regrade_with_an_empty_result_is_not_scored(
    session, users, verifier_result
) -> None:
    """Review, PR 1299: an empty result scored nothing, as in the verifier phase."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=1200, rewards={})
    result["verifier_result"] = verifier_result

    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            reason="batch_regrade_agent_elsewhere",
            authority="invalid",
            verifier_stdout="Traceback (most recent call last):\nrewardkit exited 1\n",
        ),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["phase"] == "verifier"


async def test_a_normally_scored_batch_trial_is_unaffected_by_the_attestation(
    session, users
) -> None:
    """A trial with no incomplete-grader reason must score normally."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    n_rewards, _ = await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=1200, rewards={"reward": 1.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(reason=None, authority="batch_attested"),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert n_rewards == 1
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload


async def test_a_regrade_keeps_its_per_criterion_results(session, users) -> None:
    """A regrade-only job proves its grader phase; its agent ran in the source job, so
    agent evidence stays unproven and the criteria are stored (0 of 214 before)."""
    from ge_api.db.tables import TrialCriterionResult
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    details = {
        "mean_score": {
            "score": 1.0,
            "kind": "judge",
            "criteria": [{"id": "c1", "name": "correct", "value": 1.0, "weight": 1.0}],
        }
    }

    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=1500, rewards={"mean_score": 1.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="invalid",
            reason="batch_regrade_agent_elsewhere",
            reward_details=details,
            reward_details_present=True,
        ),
    )
    await session.flush()

    rows = await session.scalars(
        sa.select(TrialCriterionResult).where(TrialCriterionResult.trial_id == trial_id)
    )
    assert list(rows)


async def test_a_failed_re_ingest_clears_a_prior_scored_criterion_sidecar(
    session, users
) -> None:
    """A trial scored once, then re-ingested as a failed attempt (retry/regrade),
    must not keep its old pass/fail criterion rows on /trials (166)."""
    from ge_api.db.tables import TrialCriterionResult
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    details = {
        "mean_score": {
            "score": 1.0,
            "kind": "judge",
            "criteria": [{"id": "c1", "name": "correct", "value": 1.0, "weight": 1.0}],
        }
    }

    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=1500, rewards={"mean_score": 1.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(reward_details=details, reward_details_present=True),
    )
    await session.flush()
    scored_rows = await session.scalars(
        sa.select(TrialCriterionResult).where(TrialCriterionResult.trial_id == trial_id)
    )
    assert list(scored_rows), "the scored ingest should have written criterion rows"

    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=0, rewards={"mean_score": 0.0}),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(reward_details=details, reward_details_present=True),
    )
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    remaining = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial_id
            )
        )
    )
    assert remaining == []


async def test_a_failed_re_ingest_clears_prior_scored_rewards_with_no_new_map(
    session, users
) -> None:
    """A trial scored once, then re-ingested as a failed attempt carrying no
    verifier reward map, must not keep its stale scored reward rows (166)."""
    trial_id = uuid4()

    await ingest_trial_result(
        session,
        _trial_result(trial_id, usage=1500, rewards={"mean_score": 1.0}),
        submitted_by="dev-admin",
    )
    await session.flush()
    assert await _rows(session, trial_id), "the scored ingest should write rewards"

    failed = _trial_result(trial_id, usage=0, rewards={})
    failed["verifier_result"] = {}
    await ingest_trial_result(session, failed, submitted_by="dev-admin")
    await session.commit()

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert await _rows(session, trial_id) == []


@pytest.mark.parametrize("score", [0.0, 0.5])
@pytest.mark.parametrize("split_batch", [False, True])
@pytest.mark.parametrize("superseded_aggregate_error", [False, True])
async def test_graded_agent_timeout_has_no_effective_error(
    session, users, score, split_batch, superseded_aggregate_error
):
    """An agent time limit preserves the earned grade without an error status."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": score})
    timeout = {
        "exception_type": "AgentTimeoutError",
        "exception_message": "Agent timed out",
    }
    result["exception_info"] = None if split_batch else timeout
    evidence = _TrialEvidence(
        authority="batch_attested" if split_batch else "host_attested",
        agent_record={"exception_info": timeout} if split_batch else None,
        reward_errors=(
            {
                "reward": {
                    "status": "errored",
                    "error": "superseded",
                    "kind": "aggregate",
                }
            }
            if superseded_aggregate_error
            else None
        ),
    )
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", score, "scored", None)]
    if not split_batch:
        assert trial.harbor_payload["exception_info"] == timeout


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


@pytest.mark.parametrize("split_batch", [False, True])
async def test_an_agent_refusal_keeps_its_earned_grade(session, users, split_batch):
    """Harbor counts a refusal's reward (trial 804d2bd2, RandomBench): the grader's 0.0
    is the attempt's score, not a retryable agent_environment_error (issue 1863)."""
    from ge_core.harbor.attempt_outcome import SCORE_REASON_KEY

    trial_id = uuid4()
    refused = {
        "exception_type": "AgentSafetyRefusalError",
        "exception_message": "Command failed (exit 1): claude ... refused the request",
    }
    result, evidence = _ingest_agent_error(trial_id, refused, split_batch=split_batch)
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]
    # Review (headless): a refused 0 is labelled, whether verifier or Harbor wrote it.
    assert trial.harbor_payload[SCORE_REASON_KEY] == "refusal"


@pytest.mark.parametrize("split_batch", [False, True])
@pytest.mark.parametrize(
    ("exception_type", "reason"),
    [("AgentSafetyRefusalError", "refusal"), ("AgentTimeoutError", None)],
)
async def test_a_scored_refusal_names_its_reason(
    session, users, split_batch, exception_type, reason
):
    """Harbor records 0 for a refusal without running the verifier (harbor-patches
    #99), so the trial reads `refusal`; a scored timeout names no reason."""
    from ge_api.services.trial_projection import trial_read
    from ge_core.harbor.attempt_outcome import SCORE_REASON_KEY
    from ge_core.ports.identity import Principal, Role

    trial_id = uuid4()
    error = {"exception_type": exception_type, "exception_message": "no"}
    result, evidence = _ingest_agent_error(trial_id, error, split_batch=split_batch)
    # Harbor's shape for a refusal: the 0 with no verifier timing.
    result["verifier_result"] = {"rewards": {"reward": 0}}
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert trial.harbor_payload.get(SCORE_REASON_KEY) == reason
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]
    read = trial_read(
        trial, Principal(user_id="dev-admin", role=Role.ADMIN), scored=False
    )
    assert read.score_reason == reason


@pytest.mark.parametrize("split_batch", [False, True])
async def test_a_non_zero_agent_exit_after_work_is_not_scored(
    session, users, split_batch
):
    """Harbor does not count a non-zero exit's reward, even after model calls (sortie,
    job 763014f3); a retry may still help, as its table row says."""
    trial_id = uuid4()
    exited = {
        "exception_type": "NonZeroAgentExitCodeError",
        "exception_message": "Command failed (exit 1): codex exec ... disconnected",
    }
    result, evidence = _ingest_agent_error(trial_id, exited, split_batch=split_batch)
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    if split_batch:
        failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
        assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
        assert (failure["code"], failure["retryable"]) == (
            AGENT_ENVIRONMENT_ERROR,
            True,
        )
    else:
        assert trial.exception_type == "NonZeroAgentExitCodeError"


@pytest.mark.parametrize("split_batch", [False, True])
async def test_a_refused_agent_with_a_refused_grade_fails(session, users, split_batch):
    """A refusal counts only beside a grade: a grader that said its own run did not
    score (issue 1545) still fails the attempt, whatever reward it wrote."""
    trial_id = uuid4()
    refused = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    result, evidence = _ingest_agent_error(trial_id, refused, split_batch=split_batch)
    detail = {"score": 0.0, "kind": "deterministic", "criteria": []}
    evidence = replace(
        evidence,
        reward_details={"reward": {**detail, "unscored": "1 of 1 checks errored"}},
        reward_details_present=True,
    )
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert (failure["phase"], failure["code"]) == ("verifier", "verifier_not_scored")
    # Review (PR 2066): an unscored grade is no scored 0, so it gets no refusal label.
    assert "_ge_score_reason" not in trial.harbor_payload


async def test_a_refused_step_beside_an_errored_judge_fails(session, users):
    """Review (PR 1895): a refused step counts only beside the grade a root refusal
    needs, so a judge's reward error fails the attempt instead of leaving it open."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    refused = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    errors = {"criterion": {"status": "errored", "error": "down", "kind": "judge"}}
    await ingest_trial_result(
        session,
        _multi_step_result(trial_id, refused),
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested", reward_errors=errors),
    )
    trial = await session.get(Trial, trial_id)
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert (failure["phase"], failure["retryable"]) == ("agent", False)


@pytest.mark.parametrize("split_batch", [False, True])
async def test_a_refusal_with_unknown_usage_keeps_its_grade(
    session, users, split_batch
):
    """Harbor left the counters null: unknown usage proves no missing work, as for a
    timeout, so the refusal's grade stands without a trajectory count."""
    trial_id = uuid4()
    refused = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    unmetered = dict.fromkeys(("n_input_tokens", "n_cache_tokens", "n_output_tokens"))
    result, evidence = _ingest_agent_error(
        trial_id, refused, split_batch=split_batch, **unmetered
    )
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]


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


@pytest.mark.parametrize("split_batch", [False, True])
async def test_a_refusal_billed_with_zero_tokens_keeps_its_grade(
    session, users, split_batch
):
    """A recorded cost is a model call whatever the token counters say, so a refusal
    Claude Code metered as zero tokens (trial f8adda3f) keeps the grader's 0.0."""
    trial_id = uuid4()
    refused = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    result, evidence = _ingest_agent_error(
        trial_id,
        refused,
        split_batch=split_batch,
        **_BILLED_WITHOUT_TOKENS,
        cost_usd=0.039318,
    )
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]


@pytest.mark.parametrize("cost", [None, 0.0])
async def test_a_refusal_with_zero_tokens_and_no_cost_made_no_model_calls(
    session, users, cost
):
    """Zero counters with nothing billed still prove no model call: the attempt fails
    as `agent_no_model_calls`, as it did before the cost rule."""
    trial_id = uuid4()
    refused = {"exception_type": "AgentSafetyRefusalError", "exception_message": "no"}
    result, evidence = _ingest_agent_error(
        trial_id, refused, split_batch=False, **_BILLED_WITHOUT_TOKENS, cost_usd=cost
    )
    await ingest_trial_result(
        session, result, submitted_by="dev-admin", _evidence=evidence
    )
    trial = await session.get(Trial, trial_id)
    failure = trial.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert failure["code"] == "agent_no_model_calls"


@pytest.mark.parametrize(
    "exception_type", ["VerifierTimeoutError", "RuntimeError", "CancelledError"]
)
async def test_other_exceptions_keep_effective_error_even_with_reward(
    session, users, exception_type
):
    """A retained reward cannot hide a grader, infrastructure, or cancellation error."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": exception_type}
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == exception_type


async def test_timeout_admission_reads_the_sanitised_reward_errors(session, users):
    """A sidecar too deep to sanitise is an invalid error, so the timeout stays failed
    instead of clearing its error beside an errored verifier row."""
    from ge_api.services.results import _TrialEvidence

    deep: dict = {}
    for _ in range(200):
        deep = {"nested": deep}
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.5})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    errors = {
        "reward": {
            "status": "errored",
            "error": "superseded",
            "kind": "aggregate",
            "meta": deep,
        }
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested", reward_errors=errors),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"


async def test_a_timeout_with_errored_grading_keeps_its_error(session, users):
    """A judge that errored is a grading failure, not a timeout's 0."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    errors = {
        "criterion": {
            "status": "errored",
            "error": "judge unavailable",
            "kind": "judge",
        }
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested", reward_errors=errors),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"


def _zero_marks(payload: dict) -> list[str]:
    """Every SE mark of an ingested 0 (`_ge_*_zero`), whichever error wrote it."""
    return sorted(k for k in payload if k.startswith("_ge_") and k.endswith("_zero"))


@pytest.mark.parametrize(
    "error", ["AgentSafetyRefusalError", "NonZeroAgentExitCodeError"]
)
async def test_an_agent_error_with_no_reward_is_never_a_zero(session, users, error):
    """Harbor counts nothing without a reward, so a refusal or a non-zero exit whose
    verifier wrote none is not scored 0, on any lane (issue 1863)."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={})
    result["exception_info"] = {"exception_type": error, "exception_message": "x"}
    result["verifier"] = {
        "started_at": "2026-10-08T13:29:57Z",
        "finished_at": "2026-10-08T13:30:06Z",
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    trial = await session.get(Trial, trial_id)
    assert _zero_marks(trial.harbor_payload) == []
    assert ("reward", 0.0, "scored", None) not in await _rows(session, trial_id)


@pytest.mark.parametrize("verifier_result", [None, {"rewards": {}}])
async def test_an_agent_timeout_with_no_reward_is_a_finished_zero(
    session, users, verifier_result
):
    """PinchBench gh-issue-triage: the agent ran out of time and the grader wrote no
    reward, so the attempt is finished and scores 0; the raw timeout is kept."""
    from ge_api.services.results import _TrialEvidence

    error, marker = "AgentTimeoutError", TIMEOUT_ZERO_KEY
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={})
    timeout = {"exception_type": error, "exception_message": "300.0 s"}
    result["exception_info"] = timeout
    result["verifier_result"] = verifier_result
    result["verifier"] = {
        "started_at": "2026-10-08T13:29:57Z",
        "finished_at": "2026-10-08T13:30:06Z",
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="invalid", reason="verifier_isolation_unproven"
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert trial.harbor_payload[marker] is True
    assert _zero_marks(trial.harbor_payload) == [marker]
    assert trial.harbor_payload["exception_info"] == timeout
    assert trial.harbor_payload["verifier_result"] == verifier_result
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]


@pytest.mark.parametrize("verifier_result", [None, {}, {"rewards": {}}])
async def test_a_timeout_whose_judge_did_not_score_stays_failed(
    session, users, verifier_result
):
    """A verifier that printed NOT SCORED failed to grade, whether it left no result
    or an empty one (Codex, PR 815); that is no timeout's 0."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    result["verifier_result"] = verifier_result
    result["verifier"] = {
        "started_at": "2026-10-08T13:29:57Z",
        "finished_at": "2026-10-08T13:30:06Z",
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="invalid",
            reason="verifier_isolation_unproven",
            verifier_stdout=f"{NOT_SCORED_MARK}: judge exited with code 1",
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert await _rows(session, trial_id) == []


async def test_an_ungraded_timeout_without_model_calls_stays_failed(session, users):
    """A hung agent that never reached a model earns no 0 either."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=0, rewards={})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    result["verifier_result"] = None
    result["verifier"] = {
        "started_at": "2026-10-08T13:29:57Z",
        "finished_at": "2026-10-08T13:30:06Z",
    }
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS


async def test_graded_timeout_without_model_calls_remains_failed(session, users):
    """A hung agent that never reached a model cannot contribute a completed zero."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=0, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
    assert await _rows(session, trial_id) == [
        ("reward", None, "errored", "agent_failed")
    ]


@pytest.mark.parametrize(
    "authority, reason",
    [
        ("absent", "trial_cancelled"),
        ("invalid", "batch_grader_incomplete"),
    ],
)
@pytest.mark.parametrize("rewardless", [False, True])
async def test_timeout_grade_cannot_hide_missing_or_incomplete_evidence(
    session, users, authority, reason, rewardless
):
    """Absent evidence and a failed grader retain the effective timeout error, and
    give a timeout the verifier left without a reward no 0 either."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    if rewardless:
        result["verifier_result"] = None
        result["verifier"] = {"started_at": "2026-10-08T13:29:57Z"}
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority=authority, reason=reason),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"
    assert TIMEOUT_ZERO_KEY not in trial.harbor_payload
    if rewardless:
        assert ("reward", 0.0, "scored", None) not in await _rows(session, trial_id)
    if reason == "batch_grader_incomplete":
        assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
        assert await _rows(session, trial_id) == (
            [] if rewardless else [("reward", None, "errored", "agent_failed")]
        )


@pytest.mark.parametrize(
    "criteria", [[], [{"id": "c1", "name": "correct", "value": 0.0, "weight": 1.0}]]
)
async def test_timeout_keeps_primary_grade_and_scored_criteria(
    session, users, criteria
):
    """A timeout zero stays scored with empty-answer notes or failed criteria."""
    from ge_api.db.tables import TrialCriterionResult
    from ge_api.services.results import _TrialEvidence
    from ge_core.harbor.attempt_outcome import SCORE_REASON_KEY

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    details = {
        "reward": {
            "score": 0.0,
            "kind": "deterministic",
            "criteria": criteria,
            "note": "no agent output; judge not invoked" if not criteria else "judged",
        }
    }
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="host_attested",
            reward_details=details,
            reward_details_present=True,
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert SCORE_REASON_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]
    rows = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial_id
            )
        )
    )
    assert len(rows) == len(criteria)
    assert all(row.status == "scored" and row.score == 0.0 for row in rows)


@pytest.mark.parametrize("usage", [0, 412])
@pytest.mark.parametrize("root_timeout", [False, True])
async def test_timeout_steps_cannot_hide_proven_zero_model_calls(
    session, users, usage, root_timeout
):
    """A stepped timeout completes only when its agent usage is not proven empty."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=usage, rewards={"reward": 0.0})
    result["exception_info"] = (
        {"exception_type": "AgentTimeoutError"} if root_timeout else None
    )
    result["step_results"] = [
        {
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "agent_result": result.pop("agent_result"),
            "agent_execution": result.pop("agent_execution"),
        }
    ]
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    trial = await session.get(Trial, trial_id)
    if usage == 0:
        assert trial.exception_type == ("AgentTimeoutError" if root_timeout else None)
        assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
        assert await _rows(session, trial_id) == [
            ("reward", None, "errored", "agent_failed")
        ]
    else:
        assert trial.exception_type is None
        assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
        assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]


@pytest.mark.parametrize(
    "authority, reason",
    [
        ("host_attested", None),
        ("batch_attested", None),
        ("legacy_unverified", None),
        ("invalid", "verifier_isolation_unproven"),
        ("invalid", "artifact_hmac_mismatch"),
        ("invalid", "result_identity_mismatch"),
        ("invalid", "batch_phase_not_succeeded"),
    ],
)
async def test_timeout_grade_retains_existing_counted_evidence_policy(
    session, users, authority, reason
):
    """A graded timeout keeps its grade whatever its attestation, unless cancelled."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority=authority, reason=reason),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]


@pytest.mark.parametrize("mutation", ["secondary_only", "malformed_completion"])
async def test_timeout_ingestion_requires_primary_grade_and_completion(
    session, users, mutation
):
    """Partial grade schemas and malformed completion cannot clear timeout errors."""
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    if mutation == "secondary_only":
        result["verifier_result"]["rewards"] = {"quality": 0.5}
    else:
        result["finished_at"] = "unknown"
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"


@pytest.mark.parametrize("trials_in_job", [1, 3])
@pytest.mark.parametrize("trusted_calls", [False, True])
async def test_timeout_cannot_borrow_verifier_or_sibling_gateway_calls(
    session, users, trials_in_job, trusted_calls
):
    """Job-wide gateway calls cannot establish a zero-usage timed-out agent's work."""
    from ge_api.services.results import _TrialEvidence
    from ge_core.ports.gateway_route import GatewayUsage

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=0, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _gateway_usage=GatewayUsage(4, 800, 100, 0.1),
        _trials_in_job=trials_in_job,
        _evidence=_TrialEvidence(
            authority="host_attested",
            agent_model_calls=2,
            agent_model_calls_trusted=trusted_calls,
        ),
    )
    trial = await session.get(Trial, trial_id)
    if trusted_calls:
        assert trial.exception_type is None
        assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
        assert await _rows(session, trial_id) == [("reward", 0.0, "scored", None)]
    else:
        assert trial.exception_type == "AgentTimeoutError"
        assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
        assert await _rows(session, trial_id) == [
            ("reward", None, "errored", "agent_failed")
        ]


@pytest.mark.parametrize(
    "names, dimensions",
    [
        (["judge"], ["judge/quality"]),
        ([None, None], ["step[1]/quality", "step[2]/quality"]),
        (["judge", "judge"], ["judge[1]/quality", "judge[2]/quality"]),
        ([None, "step[1]"], ["@step[1]/quality", "step[1]/quality"]),
    ],
)
async def test_timeout_ingestion_supersedes_exact_step_aggregate_errors(
    session, users, names, dimensions
):
    """Timeout admission and persisted rewards use identical step namespaces."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    result = _trial_result(trial_id, usage=412, rewards={"reward": 0.0})
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    result["step_results"] = [
        {
            "step_name": name,
            "agent_result": result["agent_result"],
            "agent_execution": FINISHED,
            "verifier_result": {"rewards": {"quality": 0.25}},
        }
        for name in names
    ]
    await ingest_trial_result(
        session,
        result,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="host_attested",
            reward_errors={
                dimension: {
                    "status": "errored",
                    "kind": "aggregate",
                    "error": "superseded",
                }
                for dimension in dimensions
            },
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type is None
    assert await _rows(session, trial_id) == sorted(
        [("reward", 0.0, "scored", None)]
        + [(dimension, 0.25, "scored", None) for dimension in dimensions]
    )


async def test_failed_attempt_retains_existing_conflicting_score_rewrite(
    session, users
):
    """A proven failed attempt rewrites duplicate scores into the same failure row."""
    trial_id = uuid4()
    result = _trial_result(
        trial_id, usage=0, rewards={"reward": 0.0, "judge/quality": 0.5}
    )
    result["step_results"] = [
        {"step_name": "judge", "verifier_result": {"rewards": {"quality": 0.25}}}
    ]
    await ingest_trial_result(session, result, submitted_by="dev-admin")
    assert await _rows(session, trial_id) == [
        ("judge/quality", None, "errored", "agent_failed"),
        ("reward", None, "errored", "agent_failed"),
    ]


async def test_a_split_runs_failed_agent_step_ingests_as_a_failed_attempt(
    session, users
) -> None:
    """A split Batch run's grader result has no agent steps; ingest reads them from
    the agent-phase record and still fails the attempt."""
    from ge_api.services.results import _TrialEvidence

    trial_id = uuid4()
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    agent_record = _multi_step_result(trial_id, crashed)
    grader = {**agent_record}
    grader.pop("step_results")
    await ingest_trial_result(
        session,
        grader,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(agent_record=agent_record),
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"].startswith(
        "step tests:"
    )


def _batch_in_place_tree(tmp_path, *, result: dict, settled: bool):
    """Build a real GCP Batch `InPlaceTree` from the shared ge-core evidence fixture."""
    import importlib.util
    from pathlib import Path

    fixture_path = (
        Path(__file__).parents[3] / "packages/ge-core/tests/test_gcp_batch_evidence.py"
    )
    spec = importlib.util.spec_from_file_location(
        "batch_evidence_fixture", fixture_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.InPlaceTree(tmp_path, result=result, settled=settled)


@pytest.mark.parametrize(
    ("name", "result", "expected_authority", "expected_failure", "expected_retryable"),
    [
        (
            "forged-no-output",
            {"agent_result": None, "verifier_result": {"rewards": {"reward": 1.0}}},
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "forged-step-results",
            {
                "agent_result": None,
                "step_results": [
                    {
                        "step_name": "judge",
                        "verifier_result": {"rewards": {"score": 1.0}},
                    }
                ],
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "recorded-agent-output",
            {
                "agent_result": {
                    "n_input_tokens": 10,
                    "n_cache_tokens": 0,
                    "n_output_tokens": 5,
                },
                "agent_execution": FINISHED,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            "invalid",
            "verifier_not_scored",
            True,
        ),
        (
            "real-build-failure",
            {
                "agent_result": None,
                "exception_info": {"exception_type": "TaskImageBuildError"},
            },
            "batch_attested",
            None,
            False,
        ),
        (
            "forged-timeout-verifier-started",
            {
                "agent_result": None,
                "verifier": {"started_at": FINISHED["started_at"]},
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "forged-step-timeout-verifier-started",
            {
                "agent_result": None,
                "step_results": [
                    {
                        "step_name": "judge",
                        "verifier": {"started_at": FINISHED["started_at"]},
                    }
                ],
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            "invalid",
            "verifier_not_scored",
            False,
        ),
        (
            "genuine-timeout-no-verifier",
            {
                "agent_result": None,
                "exception_info": {"exception_type": "AgentTimeoutError"},
            },
            "batch_attested",
            None,
            False,
        ),
    ],
    ids=[
        "forged-no-output",
        "forged-step-results",
        "recorded-agent-output",
        "real-build-failure",
        "forged-timeout-verifier-started",
        "forged-step-timeout-verifier-started",
        "genuine-timeout-no-verifier",
    ],
)
async def test_settled_at_agent_ingest_rejects_forged_or_recorded_trials(
    client,
    session,
    users,
    bundle_storage,
    tmp_path,
    name,
    result,
    expected_authority,
    expected_failure,
    expected_retryable,
) -> None:
    """Settled-at-agent trials attest only unrewarded failures without agent output."""
    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.regrade import latest_regrade_choice, regrade_task_choices
    from ge_api.services.run_visibility import HARBOR_RUN_KIND
    from ge_api.services.trial_projection import leaderboard_counted_trial_ids
    from ge_api.testing import as_user, write_bundle
    from ge_core.harbor.batch_evidence import tree_digest
    from ge_core.harbor.regrade_policy import agent_outputs_recorded
    from ge_core.ports.identity import Principal, Role
    from ge_core.ports.runner import RunStatus

    contributor = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(
        session,
        bundle_storage,
        contributor,
        write_bundle(tmp_path / f"bundle-{name}", name=f"acme/settled-{name}"),
    )
    tree = _batch_in_place_tree(
        tmp_path / f"tree-{name}",
        result={"finished_at": FINISHED["finished_at"], **result},
        settled=True,
    )
    agent_digest = tree_digest(tree.job_dir / "agent")
    session.add(
        JobSubmission(
            job_id=tree.job_id,
            kind=HARBOR_RUN_KIND,
            submitted_by=users["contributor"],
            task_id=ingested.task.task_id,
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            retained_output_ref=f"cas:{agent_digest}:{tree.job_id}",
            sandbox_graded_in_place=False,
        )
    )
    await session.flush()

    await ingest_job_result(
        session,
        tree.job_id,
        {"id": str(tree.job_id)},
        output_dir=tree.agent_out,
        submitted_by=users["contributor"],
        task_storage=bundle_storage,
        _task_id_overrides={tree.trial_id: ingested.task.task_id},
    )
    await session.commit()

    trial = await session.get(Trial, tree.trial_id)
    assert trial is not None
    payload = trial.harbor_payload or {}
    assert payload.get("_ge_evidence_authority") == expected_authority
    assert tree.trial_id not in await leaderboard_counted_trial_ids(
        session, [tree.trial_id]
    )
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    expected_exception = (
        result["exception_info"]["exception_type"]
        if expected_failure is None
        else expected_failure
    )
    rows = await _rows(session, tree.trial_id)
    assert all(value is None and status != "scored" for _, value, status, _ in rows)
    if expected_failure is None:
        assert failure is None
        assert trial.exception_type == expected_exception
        assert not payload.get(TIMEOUT_ZERO_KEY)
        assert rows == []
    else:
        assert failure is not None and failure["code"] == expected_failure
        assert not payload.get(TIMEOUT_ZERO_KEY)
        if name in (
            "forged-timeout-verifier-started",
            "forged-step-timeout-verifier-started",
        ):
            assert rows == []

    detail_response = await client.get(
        f"/trials/{tree.trial_id}", headers=as_user(users["contributor"])
    )
    assert detail_response.status_code == 200, detail_response.text
    detail = detail_response.json()
    assert detail["grading_retryable"] is expected_retryable

    if expected_retryable:
        assert agent_outputs_recorded(trial.harbor_payload) is True
        choices = await regrade_task_choices(
            session, trial, principal=contributor, storage=bundle_storage
        )
        chosen = await latest_regrade_choice(session, choices, contributor)
        assert chosen is not None and chosen.refusal is None
