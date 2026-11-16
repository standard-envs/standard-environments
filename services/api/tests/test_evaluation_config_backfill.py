from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    Trial,
    UserCredential,
)
from ge_api.services import evaluation_config_backfill as backfill_service
from ge_api.services.evaluation_config import evaluation_config
from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs
from ge_api.services.results import ingest_trial_result
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus


async def _bind_judge_credential(
    session,
    job_id: UUID,
    provider: CredentialProvider = CredentialProvider.OPENAI,
) -> UUID:
    credential = UserCredential(
        user_id="dev-admin",
        provider=provider,
        kind=CredentialKind.API_KEY,
        label=f"judge-{job_id}",
        secret_ref=f"test:judge-{job_id}",
        fingerprint=uuid4().hex,
        hint="test judge credential",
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
    return credential.credential_id


async def _bind_agent_credential(
    session,
    job_id: UUID,
    provider: CredentialProvider = CredentialProvider.OPENAI,
) -> UUID:
    credential = UserCredential(
        user_id="dev-admin",
        provider=provider,
        kind=CredentialKind.API_KEY,
        label=f"agent-{job_id}",
        secret_ref=f"test:agent-{job_id}",
        fingerprint=uuid4().hex,
        hint="test agent credential",
    )
    session.add(credential)
    await session.flush()
    session.add(
        JobCredential(
            job_id=job_id,
            role=CredentialRole.AGENT,
            credential_id=credential.credential_id,
        )
    )
    await session.flush()
    return credential.credential_id


def _trial(
    *,
    trial_id: UUID | None = None,
    job_id: UUID | None = None,
    version: str | None = "1.2.3",
    credential_source: CredentialSource = CredentialSource.BYO_API_KEY,
) -> Trial:
    return Trial(
        trial_id=trial_id or uuid4(),
        job_id=job_id,
        trial_name="historical",
        task_name="org/task",
        agent_name="codex",
        model_name="gpt-5.5",
        model_provider="openai",
        submitted_by="dev-admin",
        credential_source=credential_source,
        harbor_payload={
            "agent_info": {
                "name": "codex",
                "version": version,
                "model_info": {"provider": "openai", "name": "gpt-5.5"},
            },
            "config": {
                "agent": {
                    "kwargs": {
                        "reasoning_effort": "xhigh",
                        "web_search": "live",
                    }
                }
            },
        },
    )


async def test_backfill_projects_safe_config_and_judge_selectors(
    session, users
) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()
    await _bind_judge_credential(session, job_id)
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=job_id)
    session.add(trial)
    session.add_all(
        [
            JobEnv(job_id=job_id, name="REWARDKIT_JUDGE", value="codex"),
            JobEnv(job_id=job_id, name="REWARDKIT_MODEL", value="gpt-5.2"),
            JobEnv(job_id=job_id, name="CODEX_MODEL_EFFORT", value="ultra"),
        ]
    )
    await session.flush()

    preview = await backfill_evaluation_configs(session, dry_run=True)
    assert preview.projected_trial_ids == [trial.trial_id]
    assert trial.evaluation_config is None

    report = await backfill_evaluation_configs(session)
    assert (report.considered, report.projected, report.unresolved) == (1, 1, 0)
    await session.refresh(trial)
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["reasoning_effort"] == "xhigh"
    assert trial.evaluation_config["credential_source"] == "byo_api_key"
    assert trial.evaluation_config["agent_options"] == {
        "reasoning_effort": "xhigh",
        "web_search": "live",
    }
    assert trial.evaluation_config["judge"] == {
        "backend": "codex",
        "model": "gpt-5.2",
        "effort": "ultra",
        "credential_source": "byo_api_key",
    }
    assert trial.evaluation_config_digest.startswith("sha256:")
    assert (await backfill_evaluation_configs(session)).considered == 0


async def test_backfill_carries_task_default_judge_credential_provider(
    session, users
) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()
    await _bind_judge_credential(session, job_id, CredentialProvider.ANTHROPIC)
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=job_id)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.projected_trial_ids == [trial.trial_id]
    await session.refresh(trial)
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["judge"]["backend"] == "task_default"
    assert trial.evaluation_config["judge"]["credential_provider"] == "anthropic"


async def test_backfill_excludes_shared_key_judge_only_for_agent_phase(
    session, users
) -> None:
    fresh_job_id = uuid4()
    grader_job_id = uuid4()
    session.add_all(
        [
            JobSubmission(
                job_id=fresh_job_id,
                submitted_by="dev-admin",
                harbor_job_config={"agents": [{"name": "claude-code"}]},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.test",
                    key_alias=f"fresh-route-{fresh_job_id}",
                    model="anthropic/claude-sonnet-5",
                    judge_model="anthropic/claude-opus-5",
                    secret_ref=f"secret:fresh-route:{fresh_job_id}",
                ),
            ),
            JobSubmission(
                job_id=grader_job_id,
                submitted_by="dev-admin",
                harbor_job_config={
                    "source_jobs": [{"source_job_id": str(fresh_job_id)}]
                },
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.test",
                    key_alias=f"grader-route-{grader_job_id}",
                    model="anthropic/claude-sonnet-5",
                    judge_model="anthropic/claude-opus-5",
                    secret_ref=f"secret:grader-route:{grader_job_id}",
                ),
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            Job(job_id=fresh_job_id, n_total_trials=1),
            Job(job_id=grader_job_id, n_total_trials=1),
        ]
    )
    await session.flush()

    def claude_trial(job_id: UUID) -> Trial:
        trial = _trial(job_id=job_id)
        trial.harbor_payload["agent_info"] = {
            "name": "claude-code",
            "version": "1.2.3",
            "model_info": {"provider": "anthropic", "name": "claude-sonnet-5"},
        }
        trial.harbor_payload["config"] = {
            "agent": {
                "name": "claude-code",
                "model_name": "anthropic/claude-sonnet-5",
                "kwargs": {},
            }
        }
        return trial

    fresh_trial = claude_trial(fresh_job_id)
    grader_trial = claude_trial(grader_job_id)
    session.add_all([fresh_trial, grader_trial])
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert fresh_trial.trial_id in report.unresolved_trial_ids
    assert grader_trial.trial_id in report.projected_trial_ids
    await session.refresh(grader_trial)
    assert grader_trial.evaluation_config is not None


async def test_backfill_accepts_role_isolated_gcp_agent_and_judge_credentials(
    session, users
) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            submitted_at=datetime(2026, 9, 22, tzinfo=UTC),
            harbor_job_config={"agents": [{"name": "codex"}]},
        )
    )
    await session.flush()
    await _bind_agent_credential(session, job_id)
    await _bind_judge_credential(session, job_id)
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=job_id)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.projected_trial_ids == [trial.trial_id]
    await session.refresh(trial)
    assert trial.evaluation_config is not None
    assert trial.evaluation_config_digest is not None


async def test_backfill_refuses_gcp_run_before_role_isolation(session, users) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            submitted_at=datetime(2026, 9, 21, tzinfo=UTC),
            harbor_job_config={"agents": [{"name": "codex"}]},
        )
    )
    await session.flush()
    await _bind_agent_credential(session, job_id)
    await _bind_judge_credential(session, job_id)
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=job_id)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_trial_ids == [trial.trial_id]
    await session.refresh(trial)
    assert trial.evaluation_config is None
    assert trial.evaluation_config_digest is None


@pytest.mark.parametrize("agent_binding", ["current", "source", "none"])
async def test_backfill_admits_masked_antigravity_oauth_path_by_its_one_provider(
    session, users, agent_binding
) -> None:
    """agy signs in only to Antigravity, so a run with no binding still resolves."""
    job_id = uuid4()
    source_job_id = uuid4() if agent_binding == "source" else None
    agent_credential = UserCredential(
        user_id="dev-admin",
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"agent-{job_id}",
        secret_ref=f"test:agent-{job_id}",
        fingerprint=uuid4().hex,
        hint="test agent credential",
    )
    judge_credential = UserCredential(
        user_id="dev-admin",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"judge-{job_id}",
        secret_ref=f"test:judge-{job_id}",
        fingerprint=uuid4().hex,
        hint="test judge credential",
    )
    session.add_all([agent_credential, judge_credential])
    await session.flush()
    submissions = [
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            source_agent_job_id=source_job_id,
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    ]
    if source_job_id is not None:
        submissions.insert(
            0,
            JobSubmission(
                job_id=source_job_id,
                env=[],
                credentials=[],
                submitted_by="dev-admin",
                status=RunStatus.SUCCEEDED,
                environment="gcpbatch",
                harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
            ),
        )
    session.add_all(submissions)
    await session.flush()
    rows = [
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
        Job(job_id=job_id, n_total_trials=1),
    ]
    if agent_binding != "none":
        rows.append(
            JobCredential(
                job_id=source_job_id or job_id,
                role=CredentialRole.AGENT,
                credential_id=agent_credential.credential_id,
            )
        )
    session.add_all(rows)
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="historical-antigravity",
        task_name="apex-agents/world001",
        agent_name="antigravity-cli",
        model_name="gemini-3.8-flash-high",
        model_provider="antigravity",
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_OAUTH,
        harbor_payload={
            "agent_info": {
                "name": "antigravity-cli",
                "version": "1.1.28",
                "model_info": {
                    "provider": "antigravity",
                    "name": "gemini-3.8-flash-high",
                },
            },
            "config": {
                "agent": {
                    "name": "antigravity-cli",
                    "model_name": "antigravity/gemini-3.8-flash-high",
                    "env": {"AGY_AUTH_JSON_PATH": "/wor****son"},
                    "kwargs": {},
                }
            },
        },
    )
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    await session.refresh(trial)
    assert report.projected_trial_ids == [trial.trial_id]
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["model_name"] == "gemini-3.8-flash-high"
    assert trial.evaluation_config["judge"]["model"] == ("claude-haiku-4-5-20251001")


async def test_backfill_accepts_gcp_agent_phase_with_shared_agent_judge_credential(
    session, users
) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            harbor_job_config={"agents": [{"name": "codex"}]},
        )
    )
    await session.flush()
    credential_id = await _bind_judge_credential(session, job_id)
    session.add(
        JobCredential(
            job_id=job_id,
            role=CredentialRole.AGENT,
            credential_id=credential_id,
        )
    )
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=job_id)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.projected_trial_ids == [trial.trial_id]
    await session.refresh(trial)
    assert trial.evaluation_config is not None
    assert trial.evaluation_config_digest is not None


async def test_backfill_pages_past_unresolved_historical_evidence(
    session, users
) -> None:
    unresolved = _trial(trial_id=UUID(int=1), version=None)
    resolved = _trial(trial_id=UUID(int=2))
    session.add_all([unresolved, resolved])
    await session.flush()

    first = await backfill_evaluation_configs(session, limit=1)
    assert first.unresolved_trial_ids == [unresolved.trial_id]
    assert first.page_exhausted is False

    second = await backfill_evaluation_configs(
        session, limit=1, after=first.last_trial_id
    )
    assert second.projected_trial_ids == [resolved.trial_id]
    assert second.page_exhausted is False


async def test_backfill_leaves_unknown_funding_source_unresolved(
    session, users
) -> None:
    trial = _trial(credential_source=CredentialSource.UNKNOWN)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_trial_ids == [trial.trial_id]
    assert trial.evaluation_config is None


async def test_backfill_isolates_malformed_historical_payloads(
    session, users, monkeypatch
) -> None:
    malformed = _trial(trial_id=UUID(int=1))
    resolved = _trial(trial_id=UUID(int=2))
    session.add_all([malformed, resolved])
    await session.flush()

    real_evaluation_config = backfill_service.evaluate_configuration

    def fail_one_payload(payload, **kwargs):
        if payload is malformed.harbor_payload:
            raise TypeError("historical payload shape")
        return real_evaluation_config(payload, **kwargs)

    monkeypatch.setattr(backfill_service, "evaluate_configuration", fail_one_payload)
    report = await backfill_evaluation_configs(session)

    assert report.unresolved_trial_ids == [malformed.trial_id]
    assert report.projected_trial_ids == [resolved.trial_id]


async def test_backfill_isolates_non_mapping_historical_payloads(
    session, users
) -> None:
    malformed = _trial(trial_id=UUID(int=1))
    malformed.harbor_payload = []
    resolved = _trial(trial_id=UUID(int=2))
    session.add_all([malformed, resolved])
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_trial_ids == [malformed.trial_id]
    assert report.projected_trial_ids == [resolved.trial_id]


async def test_backfill_leaves_untracked_agent_options_unresolved(
    session, users
) -> None:
    trial = _trial()
    trial.harbor_payload["config"]["agent"]["kwargs"]["disallowed_tools"] = (
        "WebSearch,WebFetch"
    )
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_trial_ids == [trial.trial_id]
    assert trial.evaluation_config is None


async def test_backfill_uses_the_resolved_cli_model_identity(session, users) -> None:
    trial = _trial()
    trial.harbor_payload["config"]["agent"]["model_name"] = "openai/best"
    trial.harbor_payload["agent_info"]["model_info"] = {
        "provider": "openai",
        "name": "best",
    }
    trial.resolved_model_name = "gpt-5.5"
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.projected_trial_ids == [trial.trial_id]
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["model_name"] == "gpt-5.5"


async def test_backfill_names_a_trial_stored_under_its_alias_by_its_endpoint_model(
    session, users
) -> None:
    """A self-hosted run from before 2026-10-06 (shared database, job 1fbfc0e8): the
    alias is its model everywhere, and its route froze quant and sampling."""
    from ge_api.db.tables import EndpointModel, ModelEndpoint
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind

    alias = "sh-a08ef901-unsloth-nvidia-nemotron-3.5-lightning-30b-ud-q4-k-xl"
    model_id = "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    endpoint = ModelEndpoint(
        user_id="dev-admin",
        label="Unsloth Studio",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    session.add(endpoint)
    await session.flush()
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id=model_id,
            display_name=model_id,
            gateway_alias=alias,
            seen_at=datetime.now(UTC),
        )
    )
    job_ids = [uuid4(), uuid4()]
    trials = []
    entries = (alias, "sh-a08ef901-gone-from-the-endpoint")
    for job_id, entry in zip(job_ids, entries, strict=True):
        session.add(
            JobSubmission(
                job_id=job_id,
                submitted_by="dev-admin",
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.test",
                    key_alias=f"route-{job_id}",
                    model=entry,
                    model_quantization="UD-Q4_K_XL",
                    model_sampling={"temperature": 0.65, "top_p": 0.95},
                    protocol="anthropic_compatible",
                    secret_ref=f"secret:route:{job_id}",
                ),
            )
        )
        await session.flush()
        session.add(Job(job_id=job_id, n_total_trials=1))
        await session.flush()
        trial = _trial(job_id=job_id, credential_source=CredentialSource.OWNER_KEYS)
        trial.model_name = entry
        trial.harbor_payload = {
            "agent_info": {
                "name": "claude-code",
                "version": "2.1.291",
                "model_info": {"name": entry, "provider": "anthropic"},
            },
            "config": {
                "agent": {
                    "name": "claude-code",
                    "import_path": None,
                    "model_name": entry,
                    "kwargs": {"version": "2.1.291"},
                    "env": {
                        "ANTHROPIC_API_KEY": "[redacted:credential]",
                        "ANTHROPIC_BASE_URL": "https://gateway.test",
                    },
                }
            },
        }
        session.add(trial)
        trials.append(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    named, orphan = trials
    assert report.projected_trial_ids == [named.trial_id]
    assert named.evaluation_config is not None
    assert {
        key: named.evaluation_config.get(key)
        for key in (
            "model_provider",
            "model_name",
            "model_quantization",
            "model_parameters",
        )
    } == {
        "model_provider": "self-hosted",
        "model_name": model_id,
        "model_quantization": "UD-Q4_K_XL",
        "model_parameters": {"temperature": 0.65, "top_p": 0.95},
    }
    # No endpoint model serves the other alias any more, so nothing names that trial.
    assert orphan.trial_id in report.unresolved_trial_ids
    assert orphan.evaluation_config is None


def _claude_compacting_job(job_id: UUID, key: str) -> JobSubmission:
    """A job whose config froze Claude Code's setting as an earlier registry row
    stated it (reserve 30,000, so 145,200 at 128,000), on a route that applied it."""
    return JobSubmission(
        job_id=job_id,
        submitted_by="dev-admin",
        harbor_job_config={
            "gateway_compaction": {
                "claude-code": {
                    "env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "{compact_window}"},
                    "kwargs": {},
                    "reserve": 30000,
                    "assumed_window": None,
                    "least_context": 0,
                    "most_context": None,
                }
            }
        },
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.test",
            key_alias=f"{key}-{job_id}",
            model="anthropic/claude-sonnet-4-5",
            model_context_length=128000,
            compaction=True,
            protocol="anthropic_compatible",
            secret_ref=f"secret:{key}:{job_id}",
        ),
    )


def _claude_compacting_payload(window: str) -> dict:
    """A Claude Code trial on the platform gateway holding that compaction window."""
    return {
        "agent_info": {
            "name": "claude-code",
            "version": "2.1.291",
            "model_info": {"name": "claude-sonnet-4-5", "provider": "anthropic"},
        },
        "config": {
            "agent": {
                "name": "claude-code",
                "import_path": None,
                "model_name": "anthropic/claude-sonnet-4-5",
                "kwargs": {"version": "2.1.291"},
                "env": {
                    "ANTHROPIC_API_KEY": "[redacted:credential]",
                    "ANTHROPIC_BASE_URL": "https://gateway.test",
                    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": window,
                },
            }
        },
    }


async def test_backfill_checks_compaction_against_the_setting_the_job_froze(
    session, users
) -> None:
    """The job's frozen copy decides, not today's registry row: 145,200 is what this
    job told Claude Code, and today's 148,200 is another value for it."""
    trials = []
    for window in ("145200", "148200"):
        job_id = uuid4()
        session.add(_claude_compacting_job(job_id, "route"))
        await session.flush()
        session.add(Job(job_id=job_id, n_total_trials=1))
        await session.flush()
        trial = _trial(job_id=job_id, credential_source=CredentialSource.OWNER_KEYS)
        trial.harbor_payload = _claude_compacting_payload(window)
        session.add(trial)
        trials.append(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    frozen_value, todays_value = trials
    assert report.projected_trial_ids == [frozen_value.trial_id]
    assert frozen_value.evaluation_config is not None
    assert frozen_value.evaluation_config["model_parameters"] == {
        "context_length": 128000,
        "compact_at": 115200,
    }
    assert todays_value.trial_id in report.unresolved_trial_ids


async def _regrade_of(
    session, source_job_id: UUID, trial_id: UUID, *, routed: bool = True
) -> UUID:
    """A judge-only regrade job of *trial_id* whose agent ran in *source_job_id*; a
    credentialed judge's regrade has no gateway route of its own."""
    regrade_job_id = uuid4()
    regrade = JobSubmission(
        job_id=regrade_job_id,
        submitted_by="dev-admin",
        harbor_job_config={},
        gateway_route=(
            JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"regrade-{regrade_job_id}",
                model="judge",
                secret_ref=f"secret:regrade:{regrade_job_id}",
            )
            if routed
            else None
        ),
    )
    session.add(regrade)
    await session.flush()
    session.add(Job(job_id=regrade_job_id, n_total_trials=1))
    await session.flush()
    return regrade_job_id


@pytest.mark.parametrize("regrade", [False, True])
async def test_ingest_and_backfill_read_the_agent_jobs_frozen_compaction(
    session, users, regrade: bool
) -> None:
    """Live ingest and backfill both check a trial against the setting frozen by the
    job its agent ran in, which for a regrade is the source agent job."""
    agent_job_id = uuid4()
    session.add(_claude_compacting_job(agent_job_id, "agent"))
    await session.flush()
    session.add(Job(job_id=agent_job_id, n_total_trials=1))
    await session.flush()
    backfilled = _trial(
        job_id=agent_job_id, credential_source=CredentialSource.OWNER_KEYS
    )
    backfilled.harbor_payload = _claude_compacting_payload("145200")
    session.add(backfilled)
    await session.flush()
    ingest_job_id = agent_job_id
    if regrade:
        ingest_job_id = await _regrade_of(session, agent_job_id, backfilled.trial_id)
        backfilled.job_id = ingest_job_id
        job = await session.get(JobSubmission, ingest_job_id)
        job.retry_of_trial_id = backfilled.trial_id
        job.source_agent_job_id = agent_job_id
        await session.flush()

    live_id = uuid4()
    payload = {
        **_trial(trial_id=live_id, job_id=ingest_job_id).harbor_payload,
        **_claude_compacting_payload("145200"),
        "id": str(live_id),
        "trial_name": "live",
        "task_name": "org/task",
    }
    await ingest_trial_result(
        session,
        payload,
        job_id=ingest_job_id,
        submitted_by="dev-admin",
        credential_source=CredentialSource.OWNER_KEYS,
    )
    # Read before the backfill runs, which would resolve a trial ingest left unresolved.
    expected = {"context_length": 128000, "compact_at": 115200}
    live = await session.get(Trial, live_id)
    assert live is not None and live.evaluation_config is not None
    assert live.evaluation_config["model_parameters"] == expected

    await backfill_evaluation_configs(session)

    assert backfilled.evaluation_config is not None
    assert backfilled.evaluation_config["model_parameters"] == expected


@pytest.mark.parametrize("regrade", [None, "routed", "route-less"])
async def test_live_ingest_names_a_self_hosted_trial_as_the_backfill_does(
    session, users, monkeypatch, regrade: str | None
) -> None:
    """Ingest names a self-hosted model from the route of the job its agent ran in, read
    once per job, as the backfill does; a routeless regrade reads its source job's."""
    from ge_api.db.tables import EndpointModel, ModelEndpoint
    from ge_api.services import results as results_service
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind

    alias = "sh-a08ef901-unsloth-nvidia-nemotron-3.5-lightning-30b-ud-q4-k-xl"
    model_id = "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    endpoint = ModelEndpoint(
        user_id="dev-admin",
        label="Unsloth Studio",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    session.add(endpoint)
    await session.flush()
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id=model_id,
            display_name=model_id,
            gateway_alias=alias,
            seen_at=datetime.now(UTC),
        )
    )
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            submitted_by="dev-admin",
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"route-{job_id}",
                model=alias,
                model_quantization="UD-Q4_K_XL",
                protocol="anthropic_compatible",
                secret_ref=f"secret:route:{job_id}",
            ),
        )
    )
    await session.flush()
    ingest_job_id = job_id
    if regrade is not None:
        session.add(Job(job_id=job_id, n_total_trials=1))
        source = _trial(job_id=job_id, credential_source=CredentialSource.OWNER_KEYS)
        session.add(source)
        await session.flush()
        ingest_job_id = await _regrade_of(
            session, job_id, source.trial_id, routed=regrade == "routed"
        )
        job = await session.get(JobSubmission, ingest_job_id)
        job.retry_of_trial_id = source.trial_id
        job.source_agent_job_id = job_id
        await session.flush()
    live_ids = [uuid4(), uuid4()]
    payloads = [
        {
            **_trial(trial_id=live_id, job_id=ingest_job_id).harbor_payload,
            "agent_info": {
                "name": "claude-code",
                "version": "2.1.291",
                "model_info": {"name": alias, "provider": "anthropic"},
            },
            "config": {
                "agent": {
                    "name": "claude-code",
                    "import_path": None,
                    "model_name": alias,
                    "kwargs": {"version": "2.1.291"},
                    "env": {
                        "ANTHROPIC_API_KEY": "[redacted:credential]",
                        "ANTHROPIC_BASE_URL": "https://gateway.test",
                    },
                }
            },
            "id": str(live_id),
            "trial_name": f"live-{index}",
            "task_name": "org/task",
        }
        for index, live_id in enumerate(live_ids)
    ]
    reads: list[object] = []
    reader = results_service.self_hosted_route_facts

    async def counted(session, job_ids):
        """Count route reads made while ingesting the job."""
        reads.append(job_ids)
        return await reader(session, job_ids)

    monkeypatch.setattr(results_service, "self_hosted_route_facts", counted)
    await results_service.ingest_job_result(
        session,
        ingest_job_id,
        {"id": str(uuid4()), "trial_results": payloads},
        submitted_by="dev-admin",
        credential_source=CredentialSource.OWNER_KEYS,
    )

    assert len(reads) == 1
    ingested = []
    for live_id in live_ids:
        live = await session.get(Trial, live_id)
        assert live is not None and live.evaluation_config is not None
        assert live.evaluation_config["model_provider"] == "self-hosted"
        assert live.evaluation_config["model_name"] == model_id
        ingested.append(live.evaluation_config)
        live.evaluation_config = None
        live.evaluation_config_digest = None
    await session.flush()
    await backfill_evaluation_configs(session)
    for live_id, expected in zip(live_ids, ingested, strict=True):
        backfilled = await session.get(Trial, live_id)
        assert backfilled is not None and backfilled.evaluation_config == expected


async def test_backfill_gives_a_route_with_load_settings_the_write_time_configuration(
    session, users
) -> None:
    """The backfill and the write-time path read a route's frozen values through one
    function, so a KV cache type and extra arguments reach both documents alike."""
    from ge_api.db.tables import EndpointModel, ModelEndpoint
    from ge_api.services.evaluation_config_lineage import (
        route_model_parameters,
        self_hosted_route_facts,
    )
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind

    alias = "sh-a08ef901-unsloth-nvidia-nemotron-3.5-lightning-30b-ud-q4-k-xl"
    model_id = "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    endpoint = ModelEndpoint(
        user_id="dev-admin",
        label="Unsloth Studio",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    session.add(endpoint)
    await session.flush()
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id=model_id,
            display_name=model_id,
            gateway_alias=alias,
            seen_at=datetime.now(UTC),
        )
    )
    trials = {}
    for name, load_settings in {
        "plain": {"speculative_type": "off"},
        "loaded": {
            "cache_type_kv": "q8_0",
            "speculative_type": "off",
            "llama_extra_args": ("--top-k", "1"),
        },
    }.items():
        job_id = uuid4()
        session.add(
            JobSubmission(
                job_id=job_id,
                submitted_by="dev-admin",
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.test",
                    key_alias=f"route-{job_id}",
                    model=alias,
                    model_quantization="UD-Q4_K_XL",
                    model_context_length=128000,
                    model_load_settings=load_settings,
                    model_parallel_slots=2,
                    protocol="anthropic_compatible",
                    secret_ref=f"secret:route:{job_id}",
                ),
            )
        )
        await session.flush()
        session.add(Job(job_id=job_id, n_total_trials=1))
        await session.flush()
        trial = _trial(job_id=job_id, credential_source=CredentialSource.OWNER_KEYS)
        trial.model_name = alias
        trial.harbor_payload = {
            "agent_info": {
                "name": "claude-code",
                "version": "2.1.291",
                "model_info": {"name": alias, "provider": "anthropic"},
            },
            "config": {
                "agent": {
                    "name": "claude-code",
                    "import_path": None,
                    "model_name": alias,
                    "kwargs": {"version": "2.1.291"},
                    "env": {
                        "ANTHROPIC_API_KEY": "[redacted:credential]",
                        "ANTHROPIC_BASE_URL": "https://gateway.test",
                    },
                }
            },
        }
        session.add(trial)
        trials[name] = trial
    await session.flush()

    await backfill_evaluation_configs(session)

    plain, loaded = trials["plain"], trials["loaded"]
    assert plain.evaluation_config is not None and loaded.evaluation_config is not None
    # Speculative decoding and lanes are recorded on the route and split no round.
    assert "model_load_settings" not in plain.evaluation_config
    assert loaded.evaluation_config["model_load_settings"] == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ["--top-k", "1"],
    }
    assert loaded.evaluation_config["model_parameters"] == {"context_length": 128000}
    assert loaded.evaluation_config_digest != plain.evaluation_config_digest
    # What the write-time path reads for the job is what the backfill read.
    facts = await self_hosted_route_facts(session, [loaded.job_id])
    assert facts[loaded.job_id][1] == await route_model_parameters(
        session, loaded.job_id
    )


async def test_backfill_regrade_uses_durable_source_agent_quantization(
    session, users
) -> None:
    source_job_id = uuid4()
    regrade_job_id = uuid4()
    trial_id = uuid4()
    session.add(
        JobSubmission(
            job_id=source_job_id,
            submitted_by="dev-admin",
            harbor_job_config={},
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.test",
                key_alias=f"source-{source_job_id}",
                model="model",
                model_quantization="Q4_K_M",
                secret_ref=f"secret:source:{source_job_id}",
            ),
        )
    )
    await session.flush()
    session.add(Job(job_id=source_job_id, n_total_trials=1))
    await session.flush()
    regrade = JobSubmission(
        job_id=regrade_job_id,
        submitted_by="dev-admin",
        harbor_job_config={},
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.test",
            key_alias=f"regrade-{regrade_job_id}",
            model="judge",
            judge_model_quantization="Q8_0",
            secret_ref=f"secret:regrade:{regrade_job_id}",
        ),
    )
    session.add(regrade)
    await session.flush()
    session.add(Job(job_id=regrade_job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(trial_id=trial_id, job_id=regrade_job_id)
    session.add(trial)
    await session.flush()
    regrade.retry_of_trial_id = trial_id
    regrade.source_agent_job_id = source_job_id
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.projected_trial_ids == [trial_id]
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["model_quantization"] == "Q4_K_M"
    assert trial.evaluation_config["judge"]["model_quantization"] == "Q8_0"


async def test_backfill_proves_an_api_key_judged_regrade_under_its_agents_sign_in(
    session, users
) -> None:
    """Production regrade 9bc9cbb2 (2026-11-03) stored its judge's `byo_api_key`; the
    backfill proves its config under the source job's `byo_oauth`, as ingest does."""
    source_job_id, regrade_job_id, root_id = uuid4(), uuid4(), uuid4()
    agent_credential = UserCredential(
        user_id="dev-admin",
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=f"agent-{regrade_job_id}",
        secret_ref=f"test:agent-{regrade_job_id}",
        fingerprint=uuid4().hex,
        hint="test agent credential",
    )
    judge_credential = UserCredential(
        user_id="dev-admin",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label=f"judge-{regrade_job_id}",
        secret_ref=f"test:judge-{regrade_job_id}",
        fingerprint=uuid4().hex,
        hint="test judge credential",
    )
    session.add_all([agent_credential, judge_credential])
    session.add(
        JobSubmission(
            job_id=source_job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            credential_source=CredentialSource.BYO_OAUTH,
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    )
    await session.flush()
    session.add(Job(job_id=source_job_id, n_total_trials=1))
    await session.flush()
    root = _trial(
        trial_id=root_id,
        job_id=source_job_id,
        credential_source=CredentialSource.BYO_OAUTH,
    )
    session.add(root)
    await session.flush()
    regrade = JobSubmission(
        job_id=regrade_job_id,
        env=[],
        credentials=[],
        submitted_by="dev-admin",
        status=RunStatus.SUCCEEDED,
        environment="gcpbatch",
        credential_source=CredentialSource.BYO_API_KEY,
        retry_of_trial_id=root_id,
        source_agent_job_id=source_job_id,
        harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
    )
    session.add(regrade)
    await session.flush()
    session.add_all(
        [
            JobCredential(
                job_id=source_job_id,
                role=CredentialRole.AGENT,
                credential_id=agent_credential.credential_id,
            ),
            JobCredential(
                job_id=regrade_job_id,
                role=CredentialRole.JUDGE,
                credential_id=judge_credential.credential_id,
            ),
            JobEnv(job_id=regrade_job_id, name="REWARDKIT_JUDGE", value="claude-code"),
            JobEnv(
                job_id=regrade_job_id, name="REWARDKIT_MODEL", value="claude-haiku-5-5"
            ),
            Job(job_id=regrade_job_id, n_total_trials=1),
        ]
    )
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=regrade_job_id,
        trial_name="regrade-antigravity",
        task_name="dev-admin/lr_bsz_scaling_law-fork",
        agent_name="antigravity-cli",
        model_name="gemini-3.8-flash",
        model_provider="antigravity",
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload={
            "agent_info": {
                "name": "antigravity-cli",
                "version": "1.1.28",
                "model_info": {"provider": "antigravity", "name": "gemini-3.8-flash"},
            },
            "config": {
                "agent": {
                    "name": "antigravity-cli",
                    "model_name": "antigravity/gemini-3.8-flash",
                    "env": {
                        "AGY_AUTH_JSON_PATH": "/wor****son",
                        "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
                    },
                    "kwargs": {},
                }
            },
        },
    )
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    await session.refresh(trial)
    assert trial.trial_id in report.projected_trial_ids
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["credential_source"] == "byo_oauth"


async def test_backfill_reproves_a_regrade_stamped_with_its_judges_source(
    session, users
) -> None:
    """Nine production regrades (2026-11-03) state a sign-in judge's `byo_oauth` though
    their agent ran otherwise; the backfill restates it and their digest holds."""
    source_job_id, regrade_job_id, root_id = uuid4(), uuid4(), uuid4()
    session.add(
        JobSubmission(
            job_id=source_job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            credential_source=CredentialSource.BYO_API_KEY,
            harbor_job_config={"agents": [{"name": "codex"}]},
        )
    )
    await session.flush()
    session.add(Job(job_id=source_job_id, n_total_trials=1))
    await session.flush()
    session.add(_trial(trial_id=root_id, job_id=source_job_id))
    await session.flush()
    session.add(
        JobSubmission(
            job_id=regrade_job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            credential_source=CredentialSource.BYO_OAUTH,
            retry_of_trial_id=root_id,
            source_agent_job_id=source_job_id,
            harbor_job_config={"agents": [{"name": "codex"}]},
        )
    )
    await session.flush()
    session.add(Job(job_id=regrade_job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=regrade_job_id, credential_source=CredentialSource.BYO_OAUTH)
    stale = evaluation_config(
        trial.harbor_payload, credential_source=CredentialSource.BYO_OAUTH
    )
    assert stale is not None
    trial.evaluation_config, trial.evaluation_config_digest = stale
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    await session.refresh(trial)
    assert trial.trial_id in report.projected_trial_ids
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["credential_source"] == "byo_api_key"
    # The digest leaves credential_source out (ROUND_EXCLUDED_PATHS), so no round moves.
    assert trial.evaluation_config_digest == stale[1]


async def test_backfill_regrade_without_source_lineage_is_unresolved(
    session, users
) -> None:
    regrade_job_id = uuid4()
    trial_id = uuid4()
    regrade = JobSubmission(
        job_id=regrade_job_id,
        submitted_by="dev-admin",
        harbor_job_config={},
    )
    session.add(regrade)
    await session.flush()
    session.add(Job(job_id=regrade_job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(trial_id=trial_id, job_id=regrade_job_id)
    session.add(trial)
    await session.flush()
    regrade.retry_of_trial_id = trial_id
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_trial_ids == [trial_id]
    assert trial.evaluation_config is None


async def test_backfill_locks_job_before_reading_judge_selectors(
    session, users, monkeypatch
) -> None:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    session.add(_trial(job_id=job_id))
    await session.flush()

    original_execute = AsyncSession.execute
    parent_locked = False

    async def execute_after_lock(self, statement, *args, **kwargs):
        nonlocal parent_locked
        if "FROM job_submissions" in str(statement):
            parent_locked = statement._for_update_arg is not None
        if "FROM job_env" in str(statement):
            assert parent_locked
        return await original_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute_after_lock)

    report = await backfill_evaluation_configs(session)

    assert report.projected == 1
    assert parent_locked


async def test_trial_evaluation_configuration_constraints(session, users) -> None:
    with pytest.raises(sa.exc.IntegrityError, match="evaluation_config_complete"):
        async with session.begin_nested():
            incomplete = _trial()
            incomplete.evaluation_config = {"model_provider": "openai"}
            session.add(incomplete)
            await session.flush()

    with pytest.raises(sa.exc.IntegrityError, match="evaluation_config_digest"):
        async with session.begin_nested():
            malformed = _trial()
            malformed.evaluation_config = {"model_provider": "openai"}
            malformed.evaluation_config_digest = "not-a-digest"
            session.add(malformed)
            await session.flush()


async def test_live_ingest_projects_validated_options_and_all_judge_selectors(
    session, users
) -> None:
    job_id = uuid4()
    trial_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="docker",
            harbor_job_config={},
        )
    )
    await session.flush()
    await _bind_judge_credential(session, job_id)
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    session.add_all(
        [
            JobEnv(job_id=job_id, name="REWARDKIT_JUDGE", value="codex"),
            JobEnv(job_id=job_id, name="REWARDKIT_MODEL", value="gpt-5.2"),
            JobEnv(job_id=job_id, name="CODEX_MODEL_EFFORT", value="max"),
        ]
    )
    await session.flush()

    payload = _trial(trial_id=trial_id, job_id=job_id).harbor_payload
    payload["id"] = str(trial_id)
    payload["trial_name"] = "live"
    payload["task_name"] = "org/task"
    await ingest_trial_result(
        session,
        payload,
        job_id=job_id,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["agent_options"] == {
        "reasoning_effort": "xhigh",
        "web_search": "live",
    }
    assert trial.evaluation_config["judge"] == {
        "backend": "codex",
        "model": "gpt-5.2",
        "effort": "max",
        "credential_source": "byo_api_key",
    }
    assert "secret" not in str(trial.evaluation_config)


async def test_backfill_does_not_overwrite_payload_changed_after_its_read(
    engine, monkeypatch
) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    job_id = uuid4()
    trial = _trial(job_id=job_id)
    trial.submitted_by = None
    async with maker() as setup:
        setup.add(
            JobSubmission(
                job_id=job_id,
                env=[],
                credentials=[],
                submitted_by=None,
                status=RunStatus.SUCCEEDED,
                environment="docker",
                harbor_job_config={},
            )
        )
        await setup.flush()
        setup.add(Job(job_id=job_id, n_total_trials=1))
        await setup.flush()
        setup.add(trial)
        await setup.commit()

    original_execute = AsyncSession.execute
    original_scalar = AsyncSession.scalar
    raced = False

    async with maker() as backfill_session, maker() as ingest_session:

        async def scalar_with_race(self, statement, *args, **kwargs):
            nonlocal raced
            if (
                self is backfill_session
                and isinstance(statement, sa.sql.dml.Update)
                and not raced
            ):
                raced = True
                fresh_payload = dict(trial.harbor_payload)
                fresh_payload["agent_info"] = {
                    **fresh_payload["agent_info"],
                    "version": "9.9.9",
                }
                await original_execute(
                    ingest_session,
                    sa.update(Trial)
                    .where(Trial.trial_id == trial.trial_id)
                    .values(harbor_payload=fresh_payload),
                )
                await ingest_session.commit()
            return await original_scalar(self, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "scalar", scalar_with_race)
        report = await backfill_evaluation_configs(backfill_session)
        await backfill_session.commit()

    assert report.projected == 0
    assert report.raced_trial_ids == [trial.trial_id]
    async with maker() as verify:
        stored = await verify.get(Trial, trial.trial_id)
        assert stored is not None
        assert stored.harbor_payload["agent_info"]["version"] == "9.9.9"
        assert stored.evaluation_config is None
        assert stored.evaluation_config_digest is None
        await verify.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
        await verify.execute(sa.delete(Job).where(Job.job_id == job_id))
        await verify.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
        )
        await verify.commit()


async def test_backfill_does_not_overwrite_resolved_model_changed_after_its_read(
    engine, monkeypatch
) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    job_id = uuid4()
    trial = _trial(job_id=job_id)
    trial.submitted_by = None
    trial.resolved_model_name = "gpt-5.5"
    async with maker() as setup:
        setup.add(
            JobSubmission(
                job_id=job_id,
                env=[],
                credentials=[],
                submitted_by=None,
                status=RunStatus.SUCCEEDED,
                environment="docker",
                harbor_job_config={},
            )
        )
        await setup.flush()
        setup.add(Job(job_id=job_id, n_total_trials=1))
        await setup.flush()
        setup.add(trial)
        await setup.commit()

    original_execute = AsyncSession.execute
    original_scalar = AsyncSession.scalar
    raced = False

    async with maker() as backfill_session, maker() as ingest_session:

        async def scalar_with_race(self, statement, *args, **kwargs):
            nonlocal raced
            if (
                self is backfill_session
                and isinstance(statement, sa.sql.dml.Update)
                and not raced
            ):
                raced = True
                await original_execute(
                    ingest_session,
                    sa.update(Trial)
                    .where(Trial.trial_id == trial.trial_id)
                    .values(resolved_model_name=None),
                )
                await ingest_session.commit()
            return await original_scalar(self, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "scalar", scalar_with_race)
        report = await backfill_evaluation_configs(backfill_session)
        await backfill_session.commit()

    assert report.projected == 0
    assert report.raced_trial_ids == [trial.trial_id]
    async with maker() as verify:
        stored = await verify.get(Trial, trial.trial_id)
        assert stored is not None
        assert stored.resolved_model_name is None
        assert stored.evaluation_config is None
        assert stored.evaluation_config_digest is None
        await verify.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
        await verify.execute(sa.delete(Job).where(Job.job_id == job_id))
        await verify.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
        )
        await verify.commit()


def _old_agy_trial(job_id: UUID | None) -> Trial:
    """A real pre-rename agy payload whose grader env names an agy judge."""
    import json
    from pathlib import Path

    payload = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "evaluation_config"
            / "antigravity_google_prefix.json"
        ).read_text()
    )
    payload["config"]["verifier"]["env"].update(
        REWARDKIT_JUDGE="agy",
        REWARDKIT_MODEL="gemini-3.7-flash",
        AGY_MODEL_EFFORT="low",
    )
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="old-agy",
        task_name="org/task",
        agent_name="antigravity-cli",
        model_name="gemini-3.8-flash",
        model_provider="google",
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_OAUTH,
        resolved_model_name="google/gemini-3.8-flash",
        harbor_payload=payload,
    )


@pytest.mark.parametrize(
    ("environment", "projected"), [("gcpbatch", False), ("docker", True)]
)
async def test_backfill_keeps_a_pre_isolation_gcp_judge_with_no_binding_unproven(
    session, users, environment: str, projected: bool
) -> None:
    """With no judge binding, a GCP agent run before 2026-09-22 gets no inferred
    judge sign-in; the same run on docker does."""
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment=environment,
            submitted_at=datetime(2026, 9, 21, tzinfo=UTC),
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    trial = _old_agy_trial(job_id)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session, job_id=job_id)

    assert (trial.trial_id in report.projected_trial_ids) is projected


async def test_backfill_keeps_a_detached_trials_judge_unproven(session, users) -> None:
    """A trial whose job row is gone has no proof of isolation, as live ingest holds."""
    trial = _old_agy_trial(None)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert trial.trial_id in report.unresolved_trial_ids


@pytest.mark.parametrize(
    ("environment", "configured"), [("gcpbatch", False), ("docker", True)]
)
async def test_live_ingest_keeps_a_pre_isolation_gcp_judge_with_no_binding_unproven(
    session, users, environment: str, configured: bool
) -> None:
    """Live ingest derives the same isolation flag the backfill does."""
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment=environment,
            submitted_at=datetime(2026, 9, 21, tzinfo=UTC),
            harbor_job_config={"agents": [{"name": "antigravity-cli"}]},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial_id = uuid4()
    payload = _old_agy_trial(job_id).harbor_payload
    payload["id"] = str(trial_id)
    payload["trial_name"] = "live-old-agy"
    payload["task_name"] = "org/task"

    await ingest_trial_result(
        session,
        payload,
        job_id=job_id,
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_OAUTH,
    )

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert (trial.evaluation_config is not None) is configured


def _ingested(trial_id: UUID, *, version: str | None) -> dict:
    """The result document ingest reads for a `_trial` run of this CLI version."""
    return {
        **_trial(trial_id=trial_id, version=version).harbor_payload,
        "id": str(trial_id),
        "trial_name": "live",
        "task_name": "org/task",
    }


async def test_ingest_stores_why_a_trial_has_no_record_and_clears_it_once_one_lands(
    session, users
) -> None:
    """A trial the reader cannot record keeps the check that stopped it; a later ingest
    that records it leaves no reason beside the record."""
    trial_id = uuid4()

    await ingest_trial_result(
        session,
        _ingested(trial_id, version=None),
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.evaluation_config is None
    assert trial.evaluation_config_unrecorded == "cli_version_missing"

    await ingest_trial_result(
        session,
        _ingested(trial_id, version="1.2.3"),
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
    )
    await session.refresh(trial)
    assert trial.evaluation_config is not None
    assert trial.evaluation_config_unrecorded is None


async def test_a_trial_never_holds_a_record_and_a_reason(session, users) -> None:
    """The table refuses a reason beside a record."""
    trial = _trial()
    trial.evaluation_config = {"model_name": "gpt-5.5"}
    trial.evaluation_config_digest = "sha256:" + "0" * 64
    trial.evaluation_config_unrecorded = "cli_version_missing"
    session.add(trial)

    with pytest.raises(sa.exc.IntegrityError):
        await session.flush()


async def test_backfill_stamps_and_counts_why_each_trial_stays_unrecorded(
    session, users
) -> None:
    """The backfill stores each unresolved trial's reason and counts them; a dry run
    counts the same and writes nothing."""
    unpaid = _trial(trial_id=UUID(int=1), credential_source=CredentialSource.UNKNOWN)
    unversioned = _trial(trial_id=UUID(int=2), version=None)
    resolved = _trial(trial_id=UUID(int=3))
    resolved.evaluation_config_unrecorded = "cli_version_missing"
    session.add_all([unpaid, unversioned, resolved])
    await session.flush()

    preview = await backfill_evaluation_configs(session, dry_run=True)
    assert preview.unresolved_reasons == {
        "credential_source_unknown": 1,
        "cli_version_missing": 1,
    }
    assert unpaid.evaluation_config_unrecorded is None

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_reasons == preview.unresolved_reasons
    assert unpaid.evaluation_config_unrecorded == "credential_source_unknown"
    assert unversioned.evaluation_config_unrecorded == "cli_version_missing"
    assert resolved.evaluation_config is not None
    assert resolved.evaluation_config_unrecorded is None


async def test_backfill_keeps_a_reason_ingest_stored_after_its_read(
    engine, monkeypatch
) -> None:
    """An ingest that rewrites the trial between the backfill's read and its reason
    write keeps its newer reason; the backfill reports the trial raced, not stamped."""
    maker = async_sessionmaker(engine, expire_on_commit=False)
    trial = _trial(version=None)
    trial.submitted_by = None
    async with maker() as setup:
        setup.add(trial)
        await setup.commit()

    original_execute = AsyncSession.execute
    original_scalar = AsyncSession.scalar
    raced = False

    async with maker() as backfill_session, maker() as ingest_session:

        async def ingest_first(self: AsyncSession, statement: object) -> None:
            """Commit a fresh ingest of the trial before the backfill's first write."""
            nonlocal raced
            if (
                self is backfill_session
                and isinstance(statement, sa.sql.dml.Update)
                and not raced
            ):
                raced = True
                fresh_payload = dict(trial.harbor_payload)
                fresh_payload["agent_info"] = {
                    **fresh_payload["agent_info"],
                    "version": "9.9.9",
                }
                await original_execute(
                    ingest_session,
                    sa.update(Trial)
                    .where(Trial.trial_id == trial.trial_id)
                    .values(
                        harbor_payload=fresh_payload,
                        evaluation_config_unrecorded="agent_option_not_accepted",
                    ),
                )
                await ingest_session.commit()

        async def execute_with_race(self, statement, *args, **kwargs):
            """Run the ingest before the backfill's first update, then *statement*."""
            await ingest_first(self, statement)
            return await original_execute(self, statement, *args, **kwargs)

        async def scalar_with_race(self, statement, *args, **kwargs):
            """Run the ingest before the backfill's first scalar update, then the
            *statement*."""
            await ingest_first(self, statement)
            return await original_scalar(self, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "execute", execute_with_race)
        monkeypatch.setattr(AsyncSession, "scalar", scalar_with_race)
        try:
            report = await backfill_evaluation_configs(backfill_session)
            await backfill_session.commit()
        finally:
            monkeypatch.undo()

    try:
        assert raced
        assert report.raced_trial_ids == [trial.trial_id]
        assert report.unresolved_reasons == {}
        async with maker() as verify:
            stored = await verify.get(Trial, trial.trial_id)
            assert stored is not None
            assert stored.evaluation_config_unrecorded == "agent_option_not_accepted"
    finally:
        # The engine commits, so a red run must not leave this trial for later tests.
        async with maker() as cleanup:
            await cleanup.execute(
                sa.delete(Trial).where(Trial.trial_id == trial.trial_id)
            )
            await cleanup.commit()


async def test_backfill_names_a_regrade_whose_source_run_is_gone(
    session, users
) -> None:
    """A regrade with no source agent job stores `regrade_source_unproven`."""
    original = _trial()
    original.evaluation_config_unrecorded = "credential_source_unknown"
    original.credential_source = CredentialSource.UNKNOWN
    session.add(original)
    await session.flush()
    regrade_job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=regrade_job_id,
            submitted_by="dev-admin",
            harbor_job_config={},
            retry_of_trial_id=original.trial_id,
        )
    )
    await session.flush()
    session.add(Job(job_id=regrade_job_id, n_total_trials=1))
    await session.flush()
    trial = _trial(job_id=regrade_job_id)
    session.add(trial)
    await session.flush()

    report = await backfill_evaluation_configs(session)

    assert report.unresolved_reasons == {
        "regrade_source_unproven": 1,
        "credential_source_unknown": 1,
    }
    assert trial.evaluation_config_unrecorded == "regrade_source_unproven"


async def test_a_trial_read_says_why_the_trial_has_no_record(session, users) -> None:
    """The trial page reads the stored reason in the server's words; a recorded trial
    reads none."""
    from ge_api.services.trial_projection import trial_read
    from ge_core.ports.identity import Principal, Role

    viewer = Principal(user_id="someone-else", role=Role.CONTRIBUTOR)
    unrecorded_id, recorded_id = uuid4(), uuid4()
    for trial_id, version in ((unrecorded_id, None), (recorded_id, "1.2.3")):
        await ingest_trial_result(
            session,
            _ingested(trial_id, version=version),
            submitted_by="dev-admin",
            credential_source=CredentialSource.BYO_API_KEY,
        )

    unrecorded = trial_read(
        await session.get(Trial, unrecorded_id), viewer, scored=True
    )
    recorded = trial_read(await session.get(Trial, recorded_id), viewer, scored=True)

    assert unrecorded.leaderboard_unrecorded is not None
    assert unrecorded.leaderboard_unrecorded.model_dump() == {
        "reason": "cli_version_missing",
        "text": "The CLI or its version was not recorded.",
    }
    assert recorded.leaderboard_unrecorded is None
