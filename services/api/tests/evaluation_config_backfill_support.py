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








def _ingested(trial_id: UUID, *, version: str | None) -> dict:
    """The result document ingest reads for a `_trial` run of this CLI version."""
    return {
        **_trial(trial_id=trial_id, version=version).harbor_payload,
        "id": str(trial_id),
        "trial_name": "live",
        "task_name": "org/task",
    }












