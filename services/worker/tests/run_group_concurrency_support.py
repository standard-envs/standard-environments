"""A run group's `max_concurrency` caps concurrent trials, independent of
lane quota pacing and stacking with Studio lane admission (ticket 429)."""

from __future__ import annotations

import hashlib
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_job_submission import FakeRunner, RecordingGatewayRoutes, make_service

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_api.services import campaign_cells
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.credentials import register_credential, replace_credential_secret
from ge_api.services.jobs import (
    OWN_KEY_BUDGET_CONFIG_KEY,
    request_job_cancellation,
    task_job_config,
)
from ge_api.testing import write_bundle
from ge_core.adapters.cheaperinference_catalog import PRICE_MAX_AGE
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.lanes import VM_LANES
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.meter import CostRecord
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelPrice,
)
from ge_core.ports.runner import RunStatus
from ge_worker.run_group_concurrency import run_group_concurrency_for_tick
from ge_worker.settings import WorkerSettings
from ge_worker.store import claim_readiness_conditions
from ge_worker.studio_admission import StudioTickAdmission
from ge_worker.testing import (
    batch_handle_json,
    drive,
    select_runner_policy,
    synthetic_preparation_identity,
    synthetic_runner_request,
)


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _seed_capped_group(
    session: AsyncSession,
    *,
    submitted_by: str,
    max_concurrency: int | None,
    count: int,
    environment: str = "gcpbatch",
    n_attempts: int = 1,
    task_artifacts: list[tuple[str, str, str]] | None = None,
) -> tuple[UUID, list[JobSubmission]]:
    """A run group of `count` PENDING siblings under one `max_concurrency`
    cap, each the current execution of its own slot -- the same lineage
    shape `finalize_run_group` builds, trimmed to what admission reads."""
    tag = uuid4().hex[:8]
    dataset = Dataset(
        name=f"ticket-429/{tag}",
        org="ticket-429",
        version="1.0.0",
        description="Concurrency fixture",
        content_hash=_digest(f"dataset-{tag}"),
        task_count=count,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=hashlib.sha256(tag.encode()).hexdigest()[:40],
            manifest_digest=_digest(f"manifest-{tag}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="ticket-test",
            converter_version="1.0.0",
            converter_source_commit=None,
            converter_mapping_digest=_digest(f"mapping-{tag}"),
            harbor_version="0.21.0",
            harbor_source_commit=None,
            source_upstream="https://example.invalid/ticket-429",
            source_digest=_digest(f"source-{tag}"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by=submitted_by,
        )
    )
    group = RunGroup(
        dataset_id=dataset.dataset_id,
        dataset_manifest_digest=_digest(f"manifest-{tag}"),
        submitted_by=submitted_by,
        idempotency_key=f"concurrency-{tag}",
        request_digest=_digest(f"request-{tag}"),
        task_set_digest=_digest(f"tasks-{tag}"),
        n_attempts=n_attempts,
        selected_task_count=count,
        total_task_count=count,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=0,
        planned_trial_count=count * n_attempts,
        environment=environment,
        max_concurrency=max_concurrency,
        sandbox_project_id="p" if environment == "gcpbatch" else None,
        sandbox_region="us-east1" if environment == "gcpbatch" else None,
    )
    session.add(group)
    await session.flush()
    session.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="nop"))
    for sample in range(n_attempts):
        session.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=sample, n_attempts=n_attempts
            )
        )
    await session.flush()
    jobs: list[JobSubmission] = []
    for ordinal in range(count):
        task_name, task_digest, archive_digest = (
            task_artifacts[ordinal]
            if task_artifacts is not None
            else (
                f"task-{tag}-{ordinal}",
                _digest(f"task-{tag}-{ordinal}"),
                _digest(f"archive-{tag}-{ordinal}"),
            )
        )
        task = Task(
            org="ticket-429",
            name=task_name,
            version=1,
            digest=task_digest,
            archive_digest=archive_digest,
            contributor_id=submitted_by,
            title=f"Task {ordinal}",
            domain="testing",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        session.add(task)
        await session.flush()
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=f"source-{ordinal}",
                harbor_name=f"ticket-429/task-{ordinal}",
                bundle_path=f"tasks/task-{ordinal}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=(
                    task.archive_digest
                    if task_artifacts is not None
                    else _digest(f"bundle-{tag}-{ordinal}")
                ),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        job = JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=submitted_by,
            task_id=task.task_id,
            status=RunStatus.PENDING,
            environment=environment,
            runner_image_workflow_id=synthetic_preparation_identity()
            if environment in VM_LANES
            else None,
            runner_image_digest="registry.test/ge/runner@sha256:" + "a" * 64
            if environment in VM_LANES
            else None,
            sandbox_project_id="p" if environment == "gcpbatch" else None,
            sandbox_region="us-east1" if environment == "gcpbatch" else None,
            harbor_job_config={"n_attempts": n_attempts, "agents": [{"name": "nop"}]},
            max_attempts=3,
            # A waiting workflow's shape (`JobService.mark_waiting`).
            workflow_run_id=f"test-run-{uuid4()}",
            wait_reason="capacity",
        )
        session.add(job)
        await session.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=0,
        )
        session.add(slot)
        session.add(
            RunGroupJob(
                job_id=job.job_id, group_id=group.group_id, task_id=task.task_id
            )
        )
        await session.flush()
        session.add(
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                attempt_number=0,
                group_id=group.group_id,
                task_id=task.task_id,
                job_id=job.job_id,
            )
        )
        await session.flush()
        session.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
            )
        )
        await session.flush()
        jobs.append(job)
    if jobs and environment in VM_LANES:
        await select_runner_policy(
            session,
            jobs[0].deployment,
            synthetic_runner_request(environment),
            "registry.test/ge/runner:main",
        )
    return group.group_id, jobs






async def _share_campaign(
    session: AsyncSession, *group_ids: UUID, status: str = "open"
) -> UUID:
    """Put run groups in one campaign, as the pieces of a long range are."""
    first = await session.get(RunGroup, group_ids[0])
    campaign = Campaign(
        dataset_id=first.dataset_id,
        started_by=first.submitted_by,
        status=status,
        setup={},
        harness="nop",
        harness_version="1.0.0",
        provider="openai",
        model="gpt-test",
        task_total=len(group_ids),
    )
    session.add(campaign)
    await session.flush()
    for group_id in group_ids:
        group = await session.get(RunGroup, group_id)
        group.campaign_id = campaign.campaign_id
    await session.flush()
    return campaign.campaign_id


async def _ready_job_ids(session: AsyncSession) -> set[UUID]:
    """The rows admission may claim now, read through the one shared readiness rule."""
    return set(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                *claim_readiness_conditions(datetime.now(UTC))
            )
        )
    )




























async def _add_second_sample(session: AsyncSession, group_id: UUID, job) -> None:
    """Non-AWS groups bind one job to every sample slot of its task."""
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group_id,
        task_id=job.task_id,
        target_ordinal=0,
        sample_ordinal=1,
    )
    session.add(slot)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            attempt_number=0,
            group_id=group_id,
            task_id=job.task_id,
            job_id=job.job_id,
        )
    )
    await session.flush()


































