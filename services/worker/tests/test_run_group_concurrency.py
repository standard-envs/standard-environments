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


async def test_two_pending_jobs_on_a_one_trial_cap_admit_only_one(
    session, users
) -> None:
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )

    admission = await run_group_concurrency_for_tick(session)

    admitted = set(admission.reservations)
    blocked = set(admission.blocked_job_ids)
    assert len(admitted) == 1 and len(blocked) == 1
    assert admitted | blocked == {job.job_id for job in jobs}
    assert admission.reservations[next(iter(admitted))] == 1


async def test_a_running_trial_blocks_a_pending_one_at_the_cap(session, users) -> None:
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    running, pending = jobs
    running.status = RunStatus.RUNNING
    running.harbor_job_config = {**running.harbor_job_config, "n_concurrent_trials": 1}
    await session.flush()

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}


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


@pytest.mark.parametrize("max_concurrency", [None, 1])
async def test_a_filling_campaign_holds_its_pledged_jobs(
    session, users, max_concurrency
) -> None:
    """A pledge waits at admission, capped or not, until its campaign fires."""
    group_id, (job,) = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=max_concurrency,
        count=1,
    )
    campaign_id = await _share_campaign(session, group_id, status="filling")

    assert job.job_id not in await _ready_job_ids(session)
    assert (await run_group_concurrency_for_tick(session)).reservations == {}

    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == campaign_id)
        .values(status="open")
    )

    assert job.job_id in await _ready_job_ids(session)


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "request-fee",
        "request-fee-two-trials",
        "fresh",
        "late",
        "post-fire",
        "provider-rate-limited-retry",
        "provider-timeout-retry",
        "provider-unavailable-retry",
        "credential-unusable",
        "unpriced",
        "replaced",
        "minted",
        "over-ceiling",
        "borrowed",
        "legacy-lower",
        "legacy-higher",
        "legacy-request-fee",
        "stale-at-pledge",
        "legacy-cache-read-higher",
        "legacy-cache-write-higher",
        "multi-higher",
        "multi-within",
        "multi-rounding",
        "multi-ceiling-over",
        "multi-ceiling-within",
        "additional-over-ceiling",
        "multi-ceiling-first-fails",
        "multi-ceiling-first-cancelled",
        "six-cent-ceiling",
        "legacy-fsum-ceiling-over",
        "budget-changed-during-listing",
    ],
)
async def test_a_fired_campaign_reprices_an_expired_unminted_pledge(
    session, users, bundle_storage, tmp_path, monkeypatch, case: str
) -> None:
    """Refresh only an unminted quote that expired while its campaign filled.
    Variants share the real campaign recount, admission, and gateway launch flow."""
    user_id = users["contributor"]
    unequal_ceiling = case == "legacy-fsum-ceiling-over"
    multiple_children = (
        case
        in {
            "multi-higher",
            "multi-within",
            "multi-rounding",
            "multi-ceiling-over",
            "multi-ceiling-within",
            "multi-ceiling-first-fails",
            "multi-ceiling-first-cancelled",
            "six-cent-ceiling",
        }
        or unequal_ceiling
    )
    retryable_catalog_cases = {
        "provider-rate-limited-retry",
        "provider-timeout-retry",
        "provider-unavailable-retry",
    }
    original_estimates: list[float] | None = None
    balance_usd: float | None
    if unequal_ceiling:
        original_estimates = [1.0, 2.0**-53, 2.0**-107]
        task_count = len(original_estimates)
        original_estimate = original_estimates[0]
        ceiling_usd = balance_usd = 1.0
    elif case == "six-cent-ceiling":
        task_count = 6
        original_estimate = 0.01
        ceiling_usd = balance_usd = 0.06
    elif case == "multi-rounding":
        task_count = 2
        original_estimate = (0.00001875 + 0.000075) * 100_000
        ceiling_usd = 20.0
        balance_usd = None
    else:
        task_count = 2 if multiple_children else 1
        original_estimate = 0.5 if multiple_children else 1.5
        ceiling_usd = 2.0
        balance_usd = (
            2.0
            if case
            in {
                "multi-ceiling-over",
                "multi-ceiling-within",
                "multi-ceiling-first-fails",
                "multi-ceiling-first-cancelled",
            }
            else None
        )
    task_artifacts = []
    for ordinal in range(task_count):
        task_name = f"pledge-{case}-{uuid4().hex[:8]}-{ordinal}"
        task_bundle = write_bundle(
            tmp_path / f"pledge-task-{ordinal}",
            name=f"ticket-429/{task_name}",
        )
        task_artifacts.append(
            (
                task_name,
                harbor_content_digest(task_bundle),
                (await bundle_storage.put_dir_layered(task_bundle)).digest,
            )
        )
    group_id, jobs = await _seed_capped_group(
        session,
        submitted_by=user_id,
        max_concurrency=None,
        count=task_count,
        environment="docker",
        task_artifacts=task_artifacts,
    )
    post_fire_join = case == "post-fire"
    campaign_id = await _share_campaign(
        session, group_id, status="open" if post_fire_join else "filling"
    )

    class PerJobGateway(RecordingGatewayRoutes):
        """Mint a distinct recorded key for each child."""

        async def prepare(self, request):
            """Preserve the fake gateway's call recording and use a unique ID."""
            route = await super().prepare(request)
            return replace(route, token_id=f"hashed-{request.job_id}")

    lifecycle = PerJobGateway()
    runner = FakeRunner()
    meter = NoopCostMeter(
        MeterSettings(
            default_max_job_usd=ceiling_usd,
            default_balance_usd=balance_usd,
        )
    )
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "pledge",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        meter=meter,
        worker_settings=(
            WorkerSettings(
                max_launches_per_tick=task_count,
                max_running_jobs=task_count,
                max_attempts=2,
            )
            if case == "six-cent-ceiling"
            else None
        ),
    )
    provider = (
        CredentialProvider.ANTHROPIC
        if case == "borrowed"
        else CredentialProvider.CHEAPERINFERENCE
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id=user_id,
        provider=provider,
        kind=CredentialKind.API_KEY,
        label=provider.value,
        secret="ci-held-pledge-fixture-key",
        salt="held-pledge",
    )
    now = datetime.now(UTC)
    pledged_at = now - (timedelta(minutes=1) if case == "fresh" else timedelta(days=2))
    fire_at = pledged_at + timedelta(minutes=1) if case == "late" else now
    if post_fire_join:
        fire_at = pledged_at - timedelta(minutes=1)
    model_id = "claude-haiku-5-5" if case == "borrowed" else "gpt-4.1-nano"
    model = f"{provider.value}/{model_id}"
    upstream = model if case == "borrowed" else f"openai/{model_id}"
    endpoint = f"https://api.{provider.value}.com/v1/models"
    additional_estimated_usd = 0.3 if case == "additional-over-ceiling" else 0.0
    original_base_estimate = (
        0.9
        if case == "additional-over-ceiling"
        else 0.4
        if case == "multi-ceiling-within"
        else original_estimate
    )
    if additional_estimated_usd:
        original_estimate = original_base_estimate + additional_estimated_usd
    if original_estimates is None:
        original_estimates = [original_estimate] * len(jobs)
    original_model_rates = (
        (0.05e-6, 0.05e-6)
        if case == "six-cent-ceiling"
        else (1e-6, 4e-6)
        if case == "multi-ceiling-within"
        else (1e-6, 3e-6)
    )
    original_cache_rates = (
        (0.05e-6, 0.05e-6) if case == "six-cent-ceiling" else (0.2e-6, 0.4e-6)
    )
    initial_observed_at = (
        pledged_at - PRICE_MAX_AGE - timedelta(seconds=1)
        if case == "stale-at-pledge"
        else pledged_at
    )
    routes = []
    for job, job_estimate in zip(jobs, original_estimates, strict=True):
        job.estimated_usd = job_estimate
        job.submitted_at = pledged_at
        task = await session.get(Task, job.task_id)
        assert task is not None
        job.harbor_job_config = task_job_config(
            task, agents=["goose"], models=[f"openai/{model}"]
        )
        legacy = case.startswith("legacy-")
        if not legacy:
            budget = {
                "base_estimated_usd": original_base_estimate,
                "estimated_tokens": 100_000,
                "additional_estimated_usd": additional_estimated_usd,
            }
            if case == "request-fee-two-trials":
                budget["trial_count"] = 2
            job.harbor_job_config[OWN_KEY_BUDGET_CONFIG_KEY] = budget
        route = JobGatewayRoute(
            job_id=job.job_id,
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job.job_id}",
            model=model,
            token_id="already-minted" if case == "minted" else None,
            secret_ref=lifecycle.secret_ref(job.job_id),
            funding_route="byo_api_key",
            credential_id=credential.credential_id,
            credential_secret_ref=credential.secret_ref,
            provider=credential.provider,
            upstream_model=upstream,
            deployment_alias=login_deployment_alias(credential.credential_id, upstream),
            input_cost_per_token=original_model_rates[0],
            output_cost_per_token=original_model_rates[1],
            request_cost=None if legacy else 0,
            cache_read_input_token_cost=original_cache_rates[0],
            cache_creation_input_token_cost=original_cache_rates[1],
            catalog_endpoint=endpoint,
            catalog_observed_at=initial_observed_at,
        )
        session.add(route)
        routes.append(route)
    campaign = await session.get(Campaign, campaign_id)
    assert campaign is not None
    campaign.task_total = len(jobs)
    campaign.created_at = min(pledged_at, fire_at)
    if post_fire_join:
        campaign.fired_at = fire_at
    admitted_ref = credential.secret_ref
    if case == "replaced":
        await replace_credential_secret(
            session,
            service._services.secrets,
            credential_id=credential.credential_id,
            user_id=user_id,
            secret="ci-replaced-pledge-fixture-key",
            salt="held-pledge",
        )
    await session.commit()

    account_calls: list[tuple[UUID, bool]] = []
    public_calls: list[tuple[object, FreshnessRequirement, bool]] = []
    refreshed_rates = (2e-6, 16e-6)
    refreshed_cache_rates: tuple[float | None, float | None] = (None, None)
    if case == "over-ceiling":
        refreshed_rates = (10e-6, 20e-6)
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=1.5)).allowed
        assert not (
            await meter.check_ceiling(user_id=user_id, estimated_usd=3.0)
        ).allowed
    elif case == "borrowed":
        refreshed_rates = (9e-6, 9e-6)
    elif case == "multi-higher":
        refreshed_rates = (2e-6, 10e-6)
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=1.0)).allowed
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=1.2)).allowed
        assert not (
            await meter.check_ceiling(user_id=user_id, estimated_usd=2.4)
        ).allowed
    elif case == "multi-within":
        refreshed_rates = (0.5e-6, 4e-6)
    elif case == "multi-rounding":
        refreshed_rates = (0.00001875, 0.000075)
    elif case == "legacy-lower":
        refreshed_rates = (0.5e-6, 2.5e-6)
    elif case == "legacy-higher":
        # The output rate rose even though the sum of the two rates fell.
        refreshed_rates = (0.5e-6, 3.2e-6)
    elif case == "legacy-request-fee":
        refreshed_rates = (0.5e-6, 2.5e-6)
    elif case == "legacy-cache-read-higher":
        refreshed_rates = (0.5e-6, 2.5e-6)
        refreshed_cache_rates = (0.3e-6, 0.2e-6)
    elif case == "legacy-cache-write-higher":
        refreshed_rates = (0.5e-6, 2.5e-6)
        refreshed_cache_rates = (0.1e-6, 0.5e-6)
    elif unequal_ceiling:
        refreshed_rates = (1e-6, 3e-6)
        refreshed_cache_rates = (0.2e-6, 0.4e-6)
    elif case == "budget-changed-during-listing":
        refreshed_rates = (0.5e-6, 2.5e-6)
    elif case in {
        "multi-ceiling-over",
        "multi-ceiling-first-fails",
        "multi-ceiling-first-cancelled",
    }:
        refreshed_rates = (2e-6, 3e-6)
    elif case == "multi-ceiling-within":
        refreshed_rates = (0.5e-6, 3.5e-6)
    elif case == "six-cent-ceiling":
        refreshed_rates = (0.05e-6, 0.05e-6)

    if case in {
        "multi-ceiling-over",
        "multi-ceiling-within",
        "multi-ceiling-first-fails",
        "multi-ceiling-first-cancelled",
    }:
        single_candidate = 0.4 if case == "multi-ceiling-within" else 0.5
        group_candidate = single_candidate * len(jobs)
        other_spend = 1.05 if case == "multi-ceiling-within" else 1.25
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=1.0)).allowed
        await meter.record(
            CostRecord(trial_id=uuid4(), user_id=user_id, cost_usd=other_spend)
        )
        single_decision = await meter.check_ceiling(
            user_id=user_id, estimated_usd=single_candidate
        )
        group_decision = await meter.check_ceiling(
            user_id=user_id, estimated_usd=group_candidate
        )
        remaining_at_fire = 0.95 if case == "multi-ceiling-within" else 0.75
        assert single_decision.allowed
        assert single_decision.remaining_usd == pytest.approx(remaining_at_fire)
        assert group_decision.allowed is (case == "multi-ceiling-within")
        assert group_decision.remaining_usd == pytest.approx(remaining_at_fire)
        if case == "multi-ceiling-within":
            assert not (
                await meter.check_ceiling(user_id=user_id, estimated_usd=1.0)
            ).allowed

    if case == "six-cent-ceiling":
        assert [job.estimated_usd for job in jobs] == [0.01] * 6
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=0.06)).allowed

    if unequal_ceiling:
        total = math.fsum(original_estimates)
        assert sum(original_estimates) == 1.0
        assert total == math.nextafter(1.0, math.inf)
        single_decision = await meter.check_ceiling(
            user_id=user_id, estimated_usd=original_estimates[0]
        )
        group_decision = await meter.check_ceiling(user_id=user_id, estimated_usd=total)
        assert single_decision.allowed
        assert not group_decision.allowed

    if case == "additional-over-ceiling":
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=1.8)).allowed
        assert not (
            await meter.check_ceiling(user_id=user_id, estimated_usd=2.1)
        ).allowed

    class AccountListing:
        """Return the current price when the worker asks the saved account."""

        unavailable_reasons = {
            "provider-rate-limited-retry": (
                CatalogUnavailableReason.PROVIDER_RATE_LIMITED
            ),
            "provider-timeout-retry": CatalogUnavailableReason.PROVIDER_TIMEOUT,
            "provider-unavailable-retry": (
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE
            ),
            "credential-unusable": CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
        }

        async def list_account_models(self, ref, freshness) -> ModelCatalog:
            """Capture the credential and transaction state at the provider call."""
            account_calls.append((ref.credential_id, session.in_transaction()))
            if case == "budget-changed-during-listing":
                job = jobs[0]
                changed_config = dict(job.harbor_job_config)
                changed_budget = dict(changed_config[OWN_KEY_BUDGET_CONFIG_KEY])
                changed_budget["estimated_tokens"] += 1
                changed_config[OWN_KEY_BUDGET_CONFIG_KEY] = changed_budget
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job.job_id)
                    .values(harbor_job_config=changed_config)
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
            unavailable_reason = self.unavailable_reasons.get(case)
            provider_unavailable = unavailable_reason is not None and (
                case not in retryable_catalog_cases or len(account_calls) == 1
            )
            return ModelCatalog(
                provider=credential.provider,
                credential_id=ref.credential_id,
                endpoint=endpoint,
                freshness=CatalogFreshness.UNAVAILABLE
                if provider_unavailable
                else CatalogFreshness.FRESH,
                models=()
                if provider_unavailable
                else (
                    CatalogModel(
                        provider_model_id=model_id,
                        harbor_model_name=model,
                        display_name=model_id,
                        price=None
                        if case in {"unpriced", "borrowed"}
                        else ModelPrice(
                            input_usd_per_token=Decimal(str(refreshed_rates[0])),
                            output_usd_per_token=Decimal(str(refreshed_rates[1])),
                            input_cache_read_usd_per_token=(
                                Decimal(str(refreshed_cache_rates[0]))
                                if refreshed_cache_rates[0] is not None
                                else None
                            ),
                            input_cache_write_usd_per_token=(
                                Decimal(str(refreshed_cache_rates[1]))
                                if refreshed_cache_rates[1] is not None
                                else None
                            ),
                            observed_at=now,
                            **(
                                {"request_usd": Decimal("0.01")}
                                if case
                                in {
                                    "request-fee",
                                    "request-fee-two-trials",
                                    "legacy-request-fee",
                                }
                                else {}
                            ),
                        ),
                    ),
                ),
                reason=unavailable_reason if provider_unavailable else None,
                observed_at=None if provider_unavailable else now,
                fresh_until=None,
                stale_until=None,
                provider_total=0 if provider_unavailable else 1,
            )

    class PublicListing:
        """List a public OpenRouter price for Anthropic's unpriced model."""

        async def list_models(self, ref, freshness) -> ModelCatalog:
            """Capture the public lookup and answer in OpenRouter's model shape."""
            public_calls.append((ref, freshness, session.in_transaction()))
            return ModelCatalog(
                provider=CredentialProvider.OPENROUTER,
                credential_id=None,
                endpoint="https://openrouter.ai/api/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="anthropic/claude-haiku-5.5",
                        harbor_model_name="openrouter/anthropic/claude-haiku-5.5",
                        display_name="Claude Haiku",
                        price=ModelPrice(
                            input_usd_per_token=Decimal(str(refreshed_rates[0])),
                            output_usd_per_token=Decimal(str(refreshed_rates[1])),
                            observed_at=now,
                        ),
                    ),
                ),
                observed_at=now,
                fresh_until=None,
                stale_until=None,
                provider_total=1,
            )

    service._model_catalogs._sources[credential.provider.value] = AccountListing()
    if case == "borrowed":
        service._model_catalogs._sources["openrouter"] = PublicListing()
    ready = await _ready_job_ids(session)
    assert all((job.job_id in ready) is post_fire_join for job in jobs)
    for ordinal, job in enumerate(jobs):
        assert job.task_id is not None
        session.add(
            CampaignTask(
                campaign_id=campaign_id,
                task_id=job.task_id,
                ordinal=ordinal,
                task_name="pledged task",
                state="claimed",
                contributor_user_id=user_id,
                contributor_ref="pledger",
                group_id=group_id,
                join_key="held pledge",
                job_id=job.job_id,
                claimed_at=pledged_at,
            )
        )
    await session.flush()

    class FireClock(datetime):
        """Set the campaign's fire time before starting the worker launch."""

        @classmethod
        def now(cls, tz=None):
            """The instant the fully pledged campaign fired."""
            return fire_at

    if not post_fire_join:
        with monkeypatch.context() as clock:
            clock.setattr(campaign_cells, "datetime", FireClock)
            await campaign_cells.recount_campaigns(session, {campaign_id})
    await session.commit()

    admitted = set(await service.admit())
    assert admitted == {job.job_id for job in jobs}
    if case in retryable_catalog_cases:
        job, route = jobs[0], routes[0]
        assert job.workflow_run_id is not None
        original_run_id = job.workflow_run_id
        before_retry = datetime.now(UTC)
        await service.launch(job.job_id, original_run_id)
        after_retry = datetime.now(UTC)
        await session.refresh(job)
        await session.refresh(route)

        assert job.status is RunStatus.PENDING
        assert job.attempts == 0
        assert job.gateway_launch_retries == 1
        backoff = timedelta(seconds=60)
        assert before_retry + backoff <= job.available_at <= after_retry + backoff
        assert route.token_id is None
        assert route.catalog_observed_at == initial_observed_at
        assert (
            route.input_cost_per_token,
            route.output_cost_per_token,
            route.cache_read_input_token_cost,
            route.cache_creation_input_token_cost,
        ) == (*original_model_rates, *original_cache_rates)
        assert runner.submissions == []
        assert lifecycle.prepared == []
        assert lifecycle.registered == []

        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        # The workflow marks the claim ready once its backoff expires.
        await service.mark_waiting(job.job_id, original_run_id)
        readmitted = set(await service.admit())
        assert readmitted == {job.job_id}
        await session.refresh(job)
        assert job.workflow_run_id == original_run_id
        await service.launch(job.job_id, original_run_id)
        await session.refresh(job)
        await session.refresh(route)
        assert job.gateway_launch_retries == 0
        assert route.token_id is not None
        assert len(runner.submissions) == len(lifecycle.prepared) == 1
        assert route.catalog_observed_at == now
    elif unequal_ceiling:
        job, route = jobs[0], routes[0]
        assert job.workflow_run_id is not None
        await service.launch(job.job_id, job.workflow_run_id)
        await session.refresh(job)
        await session.refresh(route)
        assert job.status is RunStatus.FAILED
        assert job.failure_reason == "credential_unusable"
        assert account_calls == [(credential.credential_id, False)]
        assert public_calls == []
        assert lifecycle.prepared == []
        assert lifecycle.registered == []
        assert runner.submissions == []
        assert route.token_id is None
        assert route.catalog_observed_at == initial_observed_at
        assert (
            route.input_cost_per_token,
            route.output_cost_per_token,
            route.cache_read_input_token_cost,
            route.cache_creation_input_token_cost,
        ) == (*original_model_rates, *original_cache_rates)
        assert job.estimated_usd == pytest.approx(original_estimates[0])
        return
    stopped_first = case in {
        "multi-ceiling-first-fails",
        "multi-ceiling-first-cancelled",
    }
    if stopped_first:
        import ge_worker.store as worker_store

        first, first_route = jobs[0], routes[0]
        assert first.workflow_run_id is not None
        assert first.status is RunStatus.RUNNING
        assert first.attempts == 1
        assert first.estimated_usd == pytest.approx(0.5)
        assert first_route.token_id is None
        if case == "multi-ceiling-first-fails":
            await worker_store.fail_unstarted_launch(
                session,
                first,
                error="test prelaunch failure",
                failure_retryable=False,
            )
        else:
            await request_job_cancellation(session, first)
        await session.refresh(first)
        await session.refresh(first_route)
        assert first_route.token_id is None
        if case == "multi-ceiling-first-fails":
            assert first.status is RunStatus.FAILED
            assert first.attempts == 0
        else:
            assert first.cancel_requested_at is not None
            assert first.status is RunStatus.RUNNING
            assert first.terminal_status is None
        assert (await meter.check_ceiling(user_id=user_id, estimated_usd=0.5)).allowed
    if case not in retryable_catalog_cases:
        for ordinal, (job, route) in enumerate(zip(jobs, routes, strict=True)):
            if stopped_first and ordinal == 0:
                continue
            assert job.workflow_run_id is not None
            await service.launch(job.job_id, job.workflow_run_id)
            await session.refresh(job)
            await session.refresh(route)
            if case == "multi-ceiling-over" and ordinal == 0:
                assert job.status is RunStatus.FAILED
                assert route.token_id is None
                assert job.failure_reason == "credential_unusable"
                assert lifecycle.prepared == lifecycle.registered == []
                assert (
                    await meter.check_ceiling(user_id=user_id, estimated_usd=0.5)
                ).allowed
            if case == "multi-ceiling-within" and ordinal == 0:
                assert route.token_id is not None
                # `meter.record` injects spend to exercise the meter contract.
                # Production attribution is stored separately.
                await meter.record(
                    CostRecord(
                        trial_id=uuid4(),
                        job_id=job.job_id,
                        user_id=user_id,
                        cost_usd=0.4,
                    )
                )
                single_decision = await meter.check_ceiling(
                    user_id=user_id, estimated_usd=0.4
                )
                group_decision = await meter.check_ceiling(
                    user_id=user_id, estimated_usd=0.8
                )
                assert single_decision.allowed
                assert single_decision.remaining_usd == pytest.approx(0.55)
                assert not group_decision.allowed
                assert group_decision.remaining_usd == pytest.approx(0.55)

    should_read = (
        legacy
        or multiple_children
        or case
        in {
            "expired",
            "request-fee",
            "request-fee-two-trials",
            "provider-rate-limited-retry",
            "provider-timeout-retry",
            "provider-unavailable-retry",
            "credential-unusable",
            "unpriced",
            "over-ceiling",
            "borrowed",
            "additional-over-ceiling",
            "budget-changed-during-listing",
        }
    )
    expected_reads = (
        2 if case in retryable_catalog_cases else 1 if stopped_first else len(jobs)
    )
    assert account_calls == (
        [(credential.credential_id, False)] * expected_reads if should_read else []
    )
    assert public_calls == (
        [(None, FreshnessRequirement.ADMISSION_FRESH, False)]
        if case == "borrowed"
        else []
    )
    repriced = case in {
        "expired",
        "request-fee",
        "request-fee-two-trials",
        "borrowed",
        "legacy-lower",
        *retryable_catalog_cases,
        "multi-within",
        "multi-rounding",
        "multi-ceiling-within",
        "six-cent-ceiling",
    }
    expected_launches = (
        1
        if stopped_first or case == "multi-ceiling-over"
        else len(jobs)
        if repriced or case == "fresh"
        else 0
    )
    assert len(runner.submissions) == len(lifecycle.prepared) == expected_launches
    assert all(call.model == model for call in lifecycle.prepared)
    if not expected_launches:
        assert lifecycle.registered == []
    if case == "multi-ceiling-over":
        assert routes[0].token_id is None
        assert routes[1].token_id is not None
    if case == "multi-ceiling-within":
        assert all(route.token_id is not None for route in routes)
    if case == "six-cent-ceiling":
        assert all(route.token_id is not None for route in routes)
        assert await meter.total_spend(user_id=user_id) == 0.0
    if case == "budget-changed-during-listing":
        assert not runner.submissions
        assert not lifecycle.prepared
        assert not lifecycle.registered
        assert routes[0].token_id is None
    for job, route in zip(jobs, routes, strict=True):
        stopped = stopped_first and job is jobs[0]
        group_rejected = case == "multi-ceiling-over" and job is jobs[0]
        job_repriced = (
            repriced
            or (stopped_first and not stopped)
            or (case == "multi-ceiling-over" and job is jobs[1])
        )
        assert route.credential_secret_ref == admitted_ref
        if stopped:
            assert route.token_id is None
        elif group_rejected:
            assert route.token_id is None
            assert job.status is RunStatus.FAILED
            assert job.failure_reason == "credential_unusable"
            assert job.last_error == (
                "gateway route unusable: CredentialUnusable: "
                "CheaperInference price expired before gateway launch"
            )
        elif expected_launches:
            assert job.last_error is None
        else:
            assert job.last_error == (
                "gateway route unusable: CredentialUnusable: "
                "CheaperInference price expired before gateway launch"
            )
            assert job.failure_reason == "credential_unusable"
        assert route.catalog_observed_at == (
            now if job_repriced else initial_observed_at
        )
        assert (
            route.input_cost_per_token,
            route.output_cost_per_token,
            route.cache_read_input_token_cost,
            route.cache_creation_input_token_cost,
        ) == (
            (*refreshed_rates, *refreshed_cache_rates)
            if job_repriced
            else (*original_model_rates, *original_cache_rates)
        )
        # Review finding shown invalid: each amount is that case's quote, and the
        # order is the case order. A map would restate the same names beside the assert.
        expected_estimate = (
            0.4
            if case == "multi-ceiling-within"
            else 1.82
            if case == "request-fee-two-trials"
            else 1.81
            if case == "request-fee"
            else 1.8
            if repriced and not legacy and not multiple_children
            else original_estimate
        )
        if case in {"request-fee", "request-fee-two-trials"}:
            assert route.request_cost == pytest.approx(0.01)
        assert job.estimated_usd == pytest.approx(expected_estimate)
        if case == "multi-rounding":
            assert job.estimated_usd == original_estimate
        if case == "budget-changed-during-listing":
            assert (
                job.harbor_job_config[OWN_KEY_BUDGET_CONFIG_KEY]["estimated_tokens"]
                == 100_001
            )


@pytest.mark.parametrize("max_concurrency", [None, 1])
async def test_a_paused_group_holds_its_queued_jobs_until_resumed(
    session, users, max_concurrency
) -> None:
    """A paused group's jobs wait at admission, capped or not; a sibling runs on."""
    group_id, (job,) = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=max_concurrency,
        count=1,
    )
    _other_id, (other,) = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=max_concurrency,
        count=1,
    )
    paused = await session.get(RunGroup, group_id)
    paused.paused_at = datetime.now(UTC)
    await session.flush()

    ready = await _ready_job_ids(session)
    assert job.job_id not in ready
    assert other.job_id in ready
    assert (
        job.job_id not in (await run_group_concurrency_for_tick(session)).reservations
    )

    paused.paused_at = None
    await session.flush()

    assert job.job_id in await _ready_job_ids(session)


@pytest.mark.parametrize("hold", ["paused", "filling"])
async def test_held_rows_keep_stale_runner_proof_until_released(
    session, users, bundle_storage, tmp_path, hold
) -> None:
    """A new runner identity re-prepares only rows a claim could take; a held row
    keeps its proof and its look until its release."""
    group_id, (job,) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=None, count=1
    )
    proof = job.runner_image_workflow_id
    group = await session.get(RunGroup, group_id)
    campaign_id = None
    if hold == "paused":
        group.paused_at = datetime.now(UTC)
    else:
        campaign_id = await _share_campaign(session, group_id, status="filling")
    await session.flush()
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "data", storage=bundle_storage
    )
    assert job.deployment == service.deployment

    await service._invalidate_runner_preparations(session, {"gcpbatch": "current"})
    await session.refresh(job)

    assert job.wait_reason == "capacity"
    assert job.runner_image_workflow_id == proof
    assert job.look_at is None

    if hold == "paused":
        group.paused_at = None
    else:
        await session.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == campaign_id)
            .values(status="open")
        )
    await session.flush()
    await service._invalidate_runner_preparations(session, {"gcpbatch": "current"})
    await session.refresh(job)

    assert job.wait_reason == "runner_image"
    assert job.runner_image_workflow_id is None
    # Review finding shown invalid: this look is the wake; `dispatch_wake_due` signals
    # every row whose look is due (`test_look_at.py`), and `admit` runs this call.
    assert job.look_at is not None


async def test_a_pause_after_admission_returns_the_claim_unlaunched(
    session, users, bundle_storage, tmp_path
) -> None:
    """A pause committed between claim and launch wins, as a cancel does: the claim
    goes back to the queue unlaunched and keeps its attempt."""
    group_id, (job,) = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=None,
        count=1,
        environment="docker",
    )
    job.status = RunStatus.RUNNING
    job.attempts = 1
    paused = await session.get(RunGroup, group_id)
    paused.paused_at = datetime.now(UTC)
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )

    assert job.workflow_run_id is not None
    await service.claim_and_launch(session, claimed_job=job, run_id=job.workflow_run_id)

    assert job.status is RunStatus.PENDING
    assert job.attempts == 0
    assert runner.submissions == []


@pytest.mark.parametrize("pause_on_call", [1, 2])
async def test_a_pause_during_launch_preparation_stops_the_submit(
    session, users, bundle_storage, tmp_path, monkeypatch, pause_on_call
) -> None:
    """A pause landing during preparation (call 1) or just before submit (call 2)
    hands the claim back unlaunched, as a cancel in those windows stops it."""
    group_id, (job,) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=None, count=1
    )
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001
    capture = service._capture_log_redaction_context  # noqa: SLF001
    calls = 0

    async def pause_while_preparing(session_arg, launched_job, spec, *ids):
        """Capture as usual, then pause the group on the chosen preparation step."""
        nonlocal calls
        await capture(session_arg, launched_job, spec, *ids)
        calls += 1
        if calls == pause_on_call:
            (await session_arg.get(RunGroup, group_id)).paused_at = datetime.now(UTC)

    monkeypatch.setattr(
        service, "_capture_log_redaction_context", pause_while_preparing
    )

    assert job.workflow_run_id is not None
    await service.claim_and_launch(session, claimed_job=job, run_id=job.workflow_run_id)

    assert calls == pause_on_call
    assert job.status is RunStatus.PENDING
    assert job.attempts == 0
    assert runner.submissions == []


async def test_a_paused_hand_back_drops_the_activated_gateway_key(
    session, users, bundle_storage, tmp_path
) -> None:
    """A pause has no end and a minted key lasts 16 days, so the hand-back clears the
    route's agent and judge tokens; the resumed launch's `prepare` mints fresh keys."""

    from test_studio_lane_admission import _GATEWAY_ID

    from ge_api.db.tables import JobGatewayRoute

    group_id, (job,) = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=None,
        count=1,
        environment="docker",
    )
    route = JobGatewayRoute(
        job_id=job.job_id,
        gateway_id=_GATEWAY_ID,
        key_alias=f"ge-job-{job.job_id}",
        model="openai/gpt-4.1",
        secret_ref=f"secret://gateway/{job.job_id}",
        token_id="tok-activated",
        judge_secret_ref=f"secret://gateway/{job.job_id}-judge",
        judge_token_id="tok-judge-activated",
    )
    session.add(route)
    job.status = RunStatus.RUNNING
    job.attempts = 1
    (await session.get(RunGroup, group_id)).paused_at = datetime.now(UTC)
    await session.flush()
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "data", storage=bundle_storage
    )

    assert job.workflow_run_id is not None
    await service.claim_and_launch(session, claimed_job=job, run_id=job.workflow_run_id)
    await session.refresh(route)

    assert job.status is RunStatus.PENDING
    assert route.token_id is None
    assert route.judge_token_id is None


async def test_a_pause_during_runner_preparation_stops_the_submit(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The last stop read follows runner preparation, the last await before submit,
    so a pause landing during its image inspection still hands the claim back."""
    group_id, (job,) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=None, count=1
    )
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001
    prepare = service._prepared_launch_runner  # noqa: SLF001

    async def pause_while_inspecting(launched_job, session_arg):
        """Pause the group while the runner image is inspected, then prepare."""
        # Flushed, as the API's committed pause is already in the table.
        (await session_arg.get(RunGroup, group_id)).paused_at = datetime.now(UTC)
        await session_arg.flush()
        return await prepare(launched_job, session_arg)

    monkeypatch.setattr(service, "_prepared_launch_runner", pause_while_inspecting)

    assert job.workflow_run_id is not None
    await service.claim_and_launch(session, claimed_job=job, run_id=job.workflow_run_id)

    assert job.status is RunStatus.PENDING
    assert job.attempts == 0
    assert runner.submissions == []


async def test_a_cancel_during_the_last_pause_lookup_stops_the_submit(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The cancel read follows the pause lookup, so a cancel committed while the
    last lookup before submit runs still seals the job unlaunched."""
    from ge_worker import store as worker_store

    _group_id, (job,) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=None, count=1
    )
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001
    prepare = service._prepared_launch_runner  # noqa: SLF001
    lookup = worker_store.held_by_a_paused_group
    prepared = False

    async def mark_prepared(launched_job, session_arg):
        """Prepare as usual, then note that only the final stop read remains."""
        nonlocal prepared
        runner_for_job = await prepare(launched_job, session_arg)
        prepared = True
        return runner_for_job

    async def cancel_during_lookup(session_arg, job_id):
        """Commit a cancel, as the API would, during the lookup after preparation."""
        if prepared:
            await session_arg.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(cancel_requested_at=datetime.now(UTC))
            )
        return await lookup(session_arg, job_id)

    monkeypatch.setattr(service, "_prepared_launch_runner", mark_prepared)
    monkeypatch.setattr(worker_store, "held_by_a_paused_group", cancel_during_lookup)

    assert job.workflow_run_id is not None
    await service.claim_and_launch(session, claimed_job=job, run_id=job.workflow_run_id)

    assert prepared
    assert runner.submissions == []
    assert job.cancel_requested_at is not None


async def test_one_persons_campaign_pieces_share_one_cap(session, users) -> None:
    """Two pieces of one person's range admit one job between them on a cap of one."""
    first, _jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=1
    )
    second, _jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=1
    )
    await _share_campaign(session, first, second)

    admission = await run_group_concurrency_for_tick(session)

    assert len(admission.reservations) == 1
    assert len(admission.blocked_job_ids) == 1


async def test_a_running_campaign_piece_fills_the_cap_for_the_next(
    session, users
) -> None:
    """A trial running in one piece holds the next piece back at a full cap."""
    first, (running,) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=1
    )
    second, (pending,) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=1
    )
    await _share_campaign(session, first, second)
    running.status = RunStatus.RUNNING
    running.harbor_job_config = {**running.harbor_job_config, "n_concurrent_trials": 1}
    await session.flush()

    admission = await run_group_concurrency_for_tick(session)

    assert admission.cap_full_job_ids == [pending.job_id]
    assert admission.reservations == {}


async def test_two_people_in_a_campaign_keep_their_own_caps(session, users) -> None:
    """A campaign shares a cap per person, never across its contributors."""
    first, _jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=1
    )
    second, _jobs = await _seed_capped_group(
        session, submitted_by=users["reviewer"], max_concurrency=1, count=1
    )
    await _share_campaign(session, first, second)

    admission = await run_group_concurrency_for_tick(session)

    assert len(admission.reservations) == 2
    assert admission.blocked_job_ids == []


async def test_a_quota_waiting_trial_still_counts_against_the_cap(
    session, users
) -> None:
    """429 controller review: red before -- a job waiting on GCP quota was
    charged zero, so more jobs were admitted and all ran once quota freed."""
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    waiting, pending = jobs
    waiting.status = RunStatus.RUNNING
    waiting.harbor_job_config = {**waiting.harbor_job_config, "n_concurrent_trials": 1}
    waiting.external_ref = batch_handle_json(
        waiting.job_id, quota_held_at=datetime(2026, 9, 17, 12, tzinfo=UTC)
    )
    await session.flush()

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}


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


async def test_a_job_bound_to_several_slots_is_judged_once(session, users) -> None:
    """Codex (PR 433): a job with two execution rows was reserved then blocked."""
    group_id, jobs = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=2,
        count=1,
        n_attempts=2,
    )
    await _add_second_sample(session, group_id, jobs[0])

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == []
    assert admission.reservations == {jobs[0].job_id: 2}


async def test_a_running_job_bound_to_several_slots_is_charged_once(
    session, users
) -> None:
    group_id, jobs = await _seed_capped_group(
        session,
        submitted_by=users["contributor"],
        max_concurrency=3,
        count=2,
        n_attempts=2,
    )
    running, pending = jobs
    await _add_second_sample(session, group_id, running)
    await _add_second_sample(session, group_id, pending)
    running.status = RunStatus.RUNNING
    running.harbor_job_config = {**running.harbor_job_config, "n_concurrent_trials": 2}
    await session.flush()

    admission = await run_group_concurrency_for_tick(session)

    assert admission.reservations == {pending.job_id: 1}


async def test_the_worker_trial_limit_caps_the_group_reservation(
    session, users
) -> None:
    """Codex (PR 433): the stamp never exceeds the runner's own trial limit."""
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=5, count=1
    )
    jobs[0].harbor_job_config = {"n_attempts": 3, "agents": [{"name": "nop"}]}
    await session.flush()

    admission = await run_group_concurrency_for_tick(session, runner_cap=1)

    assert admission.reservations == {jobs[0].job_id: 1}


async def test_a_studio_blocked_job_does_not_hold_the_group_cap(session, users) -> None:
    """Codex (PR 433): the oldest job waits on Studio, so the next one takes the cap."""
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    admission = await run_group_concurrency_for_tick(session)
    oldest = next(iter(admission.reservations))
    younger = next(job.job_id for job in jobs if job.job_id != oldest)
    studio = StudioTickAdmission(blocked_job_ids=[oldest], reservations={younger: 1})

    joint = await run_group_concurrency_for_tick(session, studio=studio)

    assert joint.reservations == {younger: 1}
    assert joint.blocked_job_ids == []


async def test_a_studio_reservation_limits_what_the_group_is_charged(
    session, users
) -> None:
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=3, count=2
    )
    for job in jobs:
        job.harbor_job_config = {"n_attempts": 2, "agents": [{"name": "nop"}]}
    await session.flush()
    first = (await run_group_concurrency_for_tick(session)).reservations
    oldest = next(job_id for job_id, count in first.items() if count == 2)
    younger = next(job.job_id for job in jobs if job.job_id != oldest)
    studio = StudioTickAdmission(reservations={oldest: 1, younger: 2})

    joint = await run_group_concurrency_for_tick(session, studio=studio)

    assert joint.reservations == {oldest: 1, younger: 2}


async def test_an_uncapped_group_is_never_managed_by_this_admission(
    session, users
) -> None:
    """`max_concurrency IS NULL` leaves a group entirely off this admission's
    candidate query -- ordinary `store.claim` decides it, unaffected."""
    await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=None, count=3
    )

    admission = await run_group_concurrency_for_tick(session)

    assert admission.blocked_job_ids == []
    assert admission.reservations == {}


async def test_a_group_blocked_job_releases_its_studio_lane_to_a_younger_job(
    session, users, bundle_storage, tmp_path
) -> None:
    """Codex (PR 433): with the group at its cap, the lane must go to the next
    job on that endpoint instead of both being blocked."""

    from test_job_submission import FakeRunner, make_service
    from test_studio_lane_admission import _GATEWAY_ID, _endpoint, _job

    from ge_api.db.tables import JobGatewayRoute

    alias = "sh-00000429-model"
    await _endpoint(session, users, label="studio-cap", alias=alias, parallel_slots=1)
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    holder, capped = jobs
    holder.status = RunStatus.RUNNING
    holder.harbor_job_config = {**holder.harbor_job_config, "n_concurrent_trials": 1}
    session.add(
        JobGatewayRoute(
            job_id=capped.job_id,
            gateway_id=_GATEWAY_ID,
            key_alias=f"ge-job-{capped.job_id}",
            model=alias,
            secret_ref=f"secret://gateway/{capped.job_id}",
        )
    )
    await session.flush()
    free = _job(status=RunStatus.PENDING, alias=alias)
    session.add(free)
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    # 423 filters Studio candidates to the lanes this worker claims.
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001

    studio, group, blocked = await service._joint_admission(session)  # noqa: SLF001

    assert capped.job_id in blocked
    assert free.job_id not in blocked
    assert free.job_id in studio.reservations
    assert group.reservations == {}


async def test_a_requeued_claim_drops_its_admission_stamp(session, users) -> None:
    """Codex (PR 433): the stamp is one tick's admission, so a transient
    launch failure must not pin the job to that reduced trial count."""

    from ge_worker import store as worker_store

    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=2, count=1
    )
    job = jobs[0]
    job.harbor_job_config = {**job.harbor_job_config, "n_concurrent_trials": 1}
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()

    await worker_store.nack(session, job, error="runner unavailable")

    assert job.status is RunStatus.PENDING
    assert "n_concurrent_trials" not in job.harbor_job_config


async def test_a_deferred_launch_drops_its_admission_stamp(session, users) -> None:
    """CodeRabbit (PR 433): `defer_unstarted_launch` requeues too, so it must
    not leave the last tick's reduced trial count behind either."""

    from ge_worker import store as worker_store

    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=2, count=1
    )
    job = jobs[0]
    job.harbor_job_config = {**job.harbor_job_config, "n_concurrent_trials": 1}
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()

    await worker_store.defer_unstarted_launch(
        session, job, error="cleanup pending", retry_in_seconds=5
    )

    assert job.status is RunStatus.PENDING
    assert "n_concurrent_trials" not in job.harbor_job_config


async def test_a_requeued_launch_drops_its_admission_stamp(session, users) -> None:
    """CodeRabbit (PR 433): an interrupted launch returns the job to the queue,
    and that path must clear the stamp the same way `nack` does."""

    from ge_worker import store as worker_store

    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=2, count=1
    )
    job = jobs[0]
    job.harbor_job_config = {**job.harbor_job_config, "n_concurrent_trials": 1}
    job.status = RunStatus.RUNNING
    job.attempts = 1
    job.max_attempts = 3
    await session.flush()

    worker_store.requeue_interrupted_launch(job)
    await session.flush()

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert "n_concurrent_trials" not in job.harbor_job_config


async def test_a_cap_of_two_never_lets_a_third_trial_claim(
    session, users, bundle_storage, tmp_path
) -> None:
    """Placement test (429): a group capped at 2 never admits a third trial
    in one worker tick. The fake gcpbatch runner resolves synchronously (one
    tick both launches and ingests, as the durability suite's own fixtures
    note), so "never more than 2 running" is observed as "never more than 2
    leave PENDING in one tick" -- the exact quantity `max_concurrency` gates."""
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=2, count=5
    )
    job_ids = [job.job_id for job in jobs]

    runner = FakeRunner()
    data_dir = tmp_path / "data"
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})

    async def pending_count() -> int:
        statuses = (
            (
                await session.execute(
                    sa.select(JobSubmission.status).where(
                        JobSubmission.job_id.in_(job_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        return sum(1 for status in statuses if status is RunStatus.PENDING)

    before = await pending_count()
    max_admitted_in_one_tick = 0
    for _ in range(len(jobs) + 2):
        await drive(service)
        after = await pending_count()
        admitted_this_tick = before - after
        max_admitted_in_one_tick = max(max_admitted_in_one_tick, admitted_this_tick)
        assert admitted_this_tick <= 2, "max_concurrency=2 must never admit a third"
        before = after
    assert max_admitted_in_one_tick >= 1, "the fixture should have admitted something"
    assert await pending_count() == 0, "every job should eventually launch"


async def test_temporal_jobs_becoming_ready_during_admission_keep_the_group_cap(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A workflow may mark more jobs ready after the cap pass reads its candidates."""
    import ge_worker.store as worker_store

    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=6, count=50
    )
    submitted_at = datetime.now(UTC)
    for job in jobs:
        job.orchestration = "temporal"
        job.submitted_at = submitted_at
        job.available_at = submitted_at
        # The API's task_job_config writes this one-task Harbor shape.
        job.harbor_job_config = {
            "tasks": [{"path": f"/bundles/{job.task_id}"}],
            "agents": [
                {
                    "name": "antigravity-cli",
                    "model_name": "antigravity/gemini-3.8-flash-high",
                }
            ],
            "n_attempts": 1,
        }
    for job in jobs[6:]:
        job.wait_reason = None
    await session.flush()

    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "data",
        storage=bundle_storage,
        worker_settings=WorkerSettings(max_launches_per_tick=50, max_concurrent_vms=50),
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})
    real_claim = worker_store.claim
    became_ready = False

    async def claim_after_workflows_mark_waiting(*args, **kwargs):
        nonlocal became_ready
        if not became_ready:
            became_ready = True
            for job in jobs[6:]:
                job.wait_reason = "capacity"
            await session.flush()
        return await real_claim(*args, **kwargs)

    monkeypatch.setattr(worker_store, "claim", claim_after_workflows_mark_waiting)
    admitted = await service.admit()

    assert became_ready
    assert len(admitted) == 6
    assert sum(job.status is RunStatus.PENDING for job in jobs) == 44
    assert all(
        job.wait_reason == "capacity" for job in jobs if job.status is RunStatus.PENDING
    )
    assert all(
        job.harbor_job_config.get("n_concurrent_trials") == 1
        for job in jobs
        if job.job_id in admitted
    )
    assert await service.admit() == []


async def test_a_large_admission_snapshot_does_not_exhaust_sql_parameters(
    session, users
) -> None:
    import ge_worker.store as worker_store

    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=6, count=1
    )
    other_ids = [uuid4() for _ in range(17_000)]

    claimed = await worker_store.claim(
        session,
        job_ids=[jobs[0].job_id, *other_ids],
        exclude_job_ids=other_ids,
    )

    assert claimed is not None
    assert claimed.job_id == jobs[0].job_id


async def test_more_capped_jobs_than_the_old_pass_cap_still_free_the_lane(
    session, users, bundle_storage, tmp_path
) -> None:
    """Codex P1 (PR 433): with more group-blocked jobs than the old fixed 64
    passes, the loop quit early and starved every younger runnable job."""

    from test_job_submission import FakeRunner, make_service
    from test_studio_lane_admission import _GATEWAY_ID, _endpoint, _job

    from ge_api.db.tables import JobGatewayRoute

    alias = "sh-00000433-model"
    await _endpoint(
        session, users, label="studio-starve", alias=alias, parallel_slots=1
    )
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=70
    )
    holder, *capped = jobs
    holder.status = RunStatus.RUNNING
    holder.harbor_job_config = {**holder.harbor_job_config, "n_concurrent_trials": 1}
    for job in capped:
        session.add(
            JobGatewayRoute(
                job_id=job.job_id,
                gateway_id=_GATEWAY_ID,
                key_alias=f"ge-job-{job.job_id}",
                model=alias,
                secret_ref=f"secret://gateway/{job.job_id}",
            )
        )
    await session.flush()
    free = _job(status=RunStatus.PENDING, alias=alias)
    session.add(free)
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    # 423 filters Studio candidates to the lanes this worker claims.
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001

    studio, _group, blocked = await service._joint_admission(session)  # noqa: SLF001

    assert free.job_id not in blocked
    assert free.job_id in studio.reservations


async def test_a_group_blocked_job_never_starts_a_studio_load(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """423 meets 433: Studio admission starts model loads, and joint admission
    calls it once per pass, so a job its group will block must not load."""

    from test_job_submission import FakeRunner, make_service
    from test_studio_lane_admission import _GATEWAY_ID, _endpoint, _job

    from ge_api.db.tables import JobGatewayRoute

    attempted: list[str] = []

    async def _record(*args, **kwargs):
        attempted.append(args[7])  # begin_load(..., endpoint, gateway_alias, ...)
        raise EndpointRefused("recorded, not sent")

    from ge_api.services.endpoints import EndpointRefused

    monkeypatch.setattr("ge_worker.studio_admission.begin_load", _record)

    capped_alias = "sh-00000433-capped"
    free_alias = "sh-00000433-free"
    await _endpoint(
        session,
        users,
        label="studio-capped",
        alias=capped_alias,
        parallel_slots=None,
        loaded=False,
    )
    await _endpoint(
        session,
        users,
        label="studio-free",
        alias=free_alias,
        parallel_slots=None,
        loaded=False,
    )
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    holder, capped = jobs
    holder.status = RunStatus.RUNNING
    holder.harbor_job_config = {**holder.harbor_job_config, "n_concurrent_trials": 1}
    session.add(
        JobGatewayRoute(
            job_id=capped.job_id,
            gateway_id=_GATEWAY_ID,
            key_alias=f"ge-job-{capped.job_id}",
            model=capped_alias,
            secret_ref=f"secret://gateway/{capped.job_id}",
        )
    )
    await session.flush()
    free = _job(status=RunStatus.PENDING, alias=free_alias)
    session.add(free)
    await session.flush()
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001

    _studio, _group, blocked = await service._joint_admission(session)  # noqa: SLF001

    assert capped.job_id in blocked
    # The free job's model loads; the group-blocked job's never does.
    assert attempted == [free_alias]


async def test_jobs_whose_cap_is_already_full_cost_no_extra_admission_passes(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Codex P1 (PR 433): one pass per blocked job is quadratic under the claim
    lock. A cap filled by RUNNING trials is known up front, so skip those first."""

    from test_job_submission import FakeRunner, make_service
    from test_studio_lane_admission import _GATEWAY_ID, _endpoint, _job

    import ge_worker.service as worker_service
    from ge_api.db.tables import JobGatewayRoute

    alias = "sh-00000433-passes"
    await _endpoint(
        session, users, label="studio-passes", alias=alias, parallel_slots=1
    )
    _group_id, jobs = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=70
    )
    holder, *capped = jobs
    holder.status = RunStatus.RUNNING
    holder.harbor_job_config = {**holder.harbor_job_config, "n_concurrent_trials": 1}
    for job in capped:
        session.add(
            JobGatewayRoute(
                job_id=job.job_id,
                gateway_id=_GATEWAY_ID,
                key_alias=f"ge-job-{job.job_id}",
                model=alias,
                secret_ref=f"secret://gateway/{job.job_id}",
            )
        )
    free = _job(status=RunStatus.PENDING, alias=alias)
    session.add(free)
    await session.flush()

    passes = 0
    real = worker_service.studio_admission_for_tick

    async def _counted(*args, **kwargs):
        nonlocal passes
        passes += 1
        return await real(*args, **kwargs)

    monkeypatch.setattr(worker_service, "studio_admission_for_tick", _counted)
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001

    studio, _group, blocked = await service._joint_admission(session)  # noqa: SLF001

    assert free.job_id in studio.reservations
    assert {job.job_id for job in capped} <= set(blocked)
    assert passes <= 3


async def test_joint_admission_passes_share_one_studio_refresh_window(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Joint admission runs a settling pass and a load pass; with two hanging Studio
    endpoints the second pass must not open a fresh window for the one never reached."""
    import asyncio

    from test_job_submission import FakeRunner, make_service
    from test_studio_lane_admission import _endpoint, _job

    from ge_worker import service as worker_service
    from ge_worker import studio_admission

    for n in (1, 2):
        alias = f"sh-0000045{n}-hang"
        await _endpoint(
            session, users, label=f"studio-hang-{n}", alias=alias, parallel_slots=4
        )
        session.add(_job(status=RunStatus.PENDING, alias=alias))
    await session.flush()
    # 0.3s expired before the first refresh when the gate's queries ran long.
    monkeypatch.setattr(worker_service, "STUDIO_LANE_REFRESH_SECONDS", 5)
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 5)
    reached: list = []

    async def _hang(endpoint, **_kwargs):
        """Record the endpoint, then hold its check open for good."""
        reached.append(endpoint.endpoint_id)
        await asyncio.Event().wait()

    monkeypatch.setattr(studio_admission, "_refresh_one", _hang)
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})  # noqa: SLF001

    await asyncio.wait_for(service._joint_admission(session), timeout=15)  # noqa: SLF001

    assert len(reached) == 1
