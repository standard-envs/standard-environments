"""Serving-provider totals: a replay replaces them, and a job delete removes them."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from ge_api.db.tables import (
    Job,
    JobGatewayRoute,
    JobServingProvider,
    JobSubmission,
    Trial,
)
from ge_api.services.job_serving_providers import (
    cache_share_by_provider,
    record_job_serving_providers,
    record_trial_serving_providers,
)
from ge_api.testing import API_ROOT, temporary_migrated_database
from ge_core.harbor.trajectory_metrics import MAX_METRIC_COUNT
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayUsage, ProviderUsage
from ge_core.ports.runner import RunStatus

MODEL = "openrouter/deepseek/deepseek-v4-flash"
MIGRATION = API_ROOT / "migrations/versions/20261107_job_serving_providers.py"


def test_the_serving_provider_migration_follows_the_head_and_cascades() -> None:
    """The migration is the next head and deletes its rows with the job."""
    text = Path(MIGRATION).read_text()
    assert 'revision = "b7c41e8a2d90"' in text
    assert 'down_revision = "a8d41f6c0e92"' in text
    assert "job_serving_providers" in text
    assert 'ondelete="CASCADE"' in text
    assert '"job_submissions.job_id"' in text




def _usage(*providers: ProviderUsage) -> GatewayUsage:
    """Gateway usage whose provider groups are exactly `providers`."""
    return GatewayUsage(
        requests=sum(item.calls for item in providers),
        prompt_tokens=sum(item.prompt_tokens for item in providers),
        completion_tokens=0,
        spend_usd=0.0,
        providers=providers,
    )


async def _job(session) -> Job:
    """A settled job row the serving-provider totals can reference."""
    submission = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(submission)
    await session.flush()
    job = Job(job_id=submission.job_id, harbor_payload={})
    session.add(job)
    await session.flush()
    return job


async def _rows(session, job_id):
    """This job's serving-provider rows, ordered by provider."""
    return (
        await session.scalars(
            sa.select(JobServingProvider)
            .where(JobServingProvider.job_id == job_id)
            .order_by(JobServingProvider.provider)
            .execution_options(populate_existing=True)
        )
    ).all()












def _direct_trial(job_id: UUID, served_by_calls: Any = None) -> Trial:
    """A direct-lane trial row as ingest stores it, with the port's metadata."""
    trial_id = uuid4()
    metadata: dict[str, Any] = {"port_identity": "atlas-direct-harbor"}
    if served_by_calls is not None:
        metadata["served_by_calls"] = served_by_calls
    return Trial(
        trial_id=trial_id,
        job_id=job_id,
        trial_name=f"trial-{trial_id.hex[:6]}",
        task_name="atlas/widget",
        agent_name="atlas",
        model_name="deepseek/deepseek-v4-flash",
        model_provider="openrouter",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "id": str(trial_id),
            "agent_info": {
                "name": "atlas",
                "version": "1.0.0",
                "model_info": {
                    "name": "deepseek/deepseek-v4-flash",
                    "provider": "openrouter",
                },
            },
            "agent_result": {
                "n_input_tokens": 1200,
                "n_output_tokens": 300,
                "metadata": metadata,
            },
        },
    )


def _tokens(row: JobServingProvider) -> tuple[Any, ...]:
    """A row's calls and token columns, in table order."""
    return (row.calls, row.prompt_tokens, row.cached_tokens, row.cache_write_tokens)
















