"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    EnvironmentImage,
    Job,
    JobCredential,
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
    JobSandboxImage,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupOperatorRetryReason,
    RunGroupOperatorRetryRequest,
    RunGroupPlacementDecision,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
    TaskEnvironmentImage,
    Trial,
    TrialReward,
    User,
    UserCredential,
)
from ge_api.deps import get_session
from ge_api.schemas import RunGroupComparisonSubmitRequest, RunGroupSubmitRequest
from ge_api.services import run_group_lanes as _run_group_lanes
from ge_api.services import run_groups as run_groups_service
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_retries import (
    AttemptRetryPolicy,
    AutomaticRetryBatchResult,
    RunGroupRetryPending,
    create_run_group_attempt_replacement,
    read_run_group_attempt_execution_history,
    schedule_automatic_run_group_retries,
)
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    cancel_run_group,
    canonical_run_group_digest,
    read_run_group_attempt_slots,
)
from ge_api.testing import allow_only_lanes, as_user
from ge_core.aws_batch.models import AwsBatchSettings
from ge_core.config import Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.model_gateway import GatewayKind
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    RetryClassification,
    RetryDisposition,
    RetryScheduleReason,
    SystemErrorKind,
    decide_retry_schedule,
)

USER = "dev-contributor"


#: The real probe, captured before the autouse fixture stubs it.
_REAL_REQUIRE_LOCAL_DOCKER = _run_group_lanes.require_local_docker


@pytest.fixture(autouse=True)
def _ready_local_docker(monkeypatch) -> None:
    async def ready() -> None:
        return None

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", ready)


class _RetryGatewayLifecycle:
    gateway_id = "https://gateway.example"

    def secret_ref(self, job_id: UUID) -> str:
        return f"secret://gateway/{job_id}"


def _retry_policy(max_retries: int, spend_ceiling: str) -> AttemptRetryPolicy:
    return AttemptRetryPolicy(max_retries, Decimal(spend_ceiling))


def _request_with_retry(
    dataset_id: UUID,
    tasks: list[Task],
    *,
    key: str,
    max_retries: int,
    spend_ceiling: str,
) -> dict[str, object]:
    request = _request(dataset_id, tasks, key=key)
    run = request["run"]
    assert isinstance(run, dict)
    run["automatic_retry"] = {
        "max_retries": max_retries,
        "spend_ceiling_usd": spend_ceiling,
    }
    return request


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _benchmark(
    session: AsyncSession, *, count: int = 5
) -> tuple[UUID, list[Task]]:
    dataset = Dataset(
        name="ticket-154/benchmark",
        org="ticket-154",
        version="1.0.0",
        description="Run-group fixture",
        content_hash=_digest("dataset"),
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
            source_revision_value=hashlib.sha256(b"source").hexdigest()[:40],
            manifest_digest=_digest("manifest"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="ticket-test",
            converter_version="1.0.0",
            converter_source_commit=None,
            converter_mapping_digest=_digest("mapping"),
            harbor_version="0.21.0",
            harbor_source_commit=None,
            source_upstream="https://example.invalid/ticket-154",
            source_digest=_digest("source"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by="dev-admin",
        )
    )
    tasks: list[Task] = []
    for ordinal in range(count):
        task = Task(
            org="ticket-154",
            name=f"task-{ordinal}",
            version=1,
            digest=_digest(f"task-{ordinal}"),
            archive_digest=_digest(f"archive-{ordinal}"),
            contributor_id="dev-admin",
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
                harbor_name=f"ticket-154/task-{ordinal}",
                bundle_path=f"tasks/task-{ordinal}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{ordinal}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
        tasks.append(task)
    await session.commit()
    return dataset.dataset_id, tasks


def _request(dataset_id: UUID, tasks: list[Task], *, key: str) -> dict[str, object]:
    return {
        "dataset_id": str(dataset_id),
        "selection": {
            "mode": "subset",
            "task_ids": [str(task.task_id) for task in tasks],
        },
        "idempotency_key": key,
        "run": {"agents": ["nop"], "n_attempts": 4, "sandbox": {"provider": "docker"}},
    }


def _replacement_config(source: JobSubmission, target_ordinal: int) -> dict:
    config = copy.deepcopy(source.harbor_job_config)
    config["agents"] = [config["agents"][target_ordinal]]
    config["n_attempts"] = 1
    return config


def _model_route(credential_id: UUID, *, model: str) -> JobModelRoute:
    observed_at = datetime(2026, 8, 31, tzinfo=UTC)
    return JobModelRoute(
        route_id=uuid4(),
        gateway_kind=GatewayKind.DIRECT_OPENROUTER,
        provider=CredentialProvider.OPENROUTER,
        credential_id=credential_id,
        credential_source=CredentialSource.BYO_API_KEY,
        endpoint="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        base_url_env="OPENROUTER_BASE_URL",
        catalog_observed_at=observed_at,
        fresh_until=observed_at + timedelta(hours=1),
        total_estimated_usd=Decimal("0.25"),
        targets=[
            JobModelTarget(
                ordinal=0,
                harness_name="nop",
                provider_model_id=model,
                harbor_model_name=f"openrouter/{model}",
                input_usd_per_token=Decimal("0.000001"),
                output_usd_per_token=Decimal("0.000002"),
                price_observed_at=observed_at,
            )
        ],
    )


async def _finish_with_receipt_evidence(
    session: AsyncSession,
    group: dict[str, object],
    tasks: list[Task],
) -> None:
    task_by_id = {str(task.task_id): task for task in tasks}
    children = group["children"]
    assert isinstance(children, list) and children
    slots_per_child = int(group["planned_trial_count"]) // len(children)
    for child in children:
        assert isinstance(child, dict)
        job_id = UUID(child["job_id"])
        task = task_by_id[child["task_id"]]
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = RunStatus.SUCCEEDED
        session.add(Job(job_id=job_id, harbor_payload={}))
        for ordinal in range(slots_per_child):
            session.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=job_id,
                    trial_name=f"receipt-{job_id}-{ordinal}",
                    task_id=task.task_id,
                    task_name=task.name,
                    task_digest=task.digest,
                    agent_name="nop",
                    submitted_by=group["submitted_by"],
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={"_ge_evidence_authority": "host_attested"},
                )
            )
    await session.commit()


async def test_subset_submission_creates_one_group_with_planned_trials(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session)

    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="three-by-four"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    group = response.json()
    assert group["dataset_id"] == str(dataset_id)
    assert group["selected_task_count"] == 3
    assert group["total_task_count"] == 5
    assert group["target_count"] == 1
    assert group["n_attempts"] == 4
    assert group["planned_trial_count"] == 12
    assert [child["task_id"] for child in group["children"]] == [
        str(task.task_id) for task in tasks[:3]
    ]
    assert len({child["job_id"] for child in group["children"]}) == 3

    stored = await session.get(RunGroup, UUID(group["group_id"]))
    assert stored is not None
    assert stored.dataset_manifest_digest == _digest("manifest")
    assert stored.environment == "docker"
    assert group["comparison_fingerprint"] == {
        "version": "ge.comparison-fingerprint/v1",
        "digest": stored.comparison_fingerprint_digest,
    }
    assert stored.comparison_fingerprint_version == "ge.comparison-fingerprint/v1"
    assert stored.comparison_fingerprint_digest is not None
    assert stored.comparison_fingerprint_digest.startswith("sha256:")
    persisted_tasks = tuple(
        await session.scalars(
            sa.select(RunGroupTask)
            .where(RunGroupTask.group_id == stored.group_id)
            .order_by(RunGroupTask.ordinal)
        )
    )
    assert [row.task_id for row in persisted_tasks] == [
        task.task_id for task in tasks[:3]
    ]
    assert [row.task_digest for row in persisted_tasks] == [
        task.digest for task in tasks[:3]
    ]
    persisted_targets = tuple(
        await session.scalars(
            sa.select(RunGroupTarget).where(RunGroupTarget.group_id == stored.group_id)
        )
    )
    assert [(row.harness, row.model_name) for row in persisted_targets] == [
        ("nop", None)
    ]

    read = await client.get(f"/run-groups/{group['group_id']}", headers=as_user(USER))
    assert read.status_code == 200
    assert read.json() == group


async def test_run_group_propagates_cheaperinference_rollout_switch(
    client, api_app, session, users, monkeypatch
) -> None:
    from ge_api.routers import run_groups as run_groups_router

    dataset_id, tasks = await _benchmark(session, count=1)
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    real_submit = run_groups_router.submit_task_job
    observed: list[bool] = []

    async def submit(*args, **kwargs):
        observed.append(kwargs["cheaperinference_byok_enabled"])
        return await real_submit(*args, **kwargs)

    monkeypatch.setattr(run_groups_router, "submit_task_job", submit)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="cheaperinference-rollout-switch"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert observed == [True]


async def test_run_group_requires_an_explicit_execution_lane(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="missing-lane")
    del request["run"]["sandbox"]

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422
    assert "sandbox" in response.text


async def test_stopped_docker_refuses_before_a_group_is_visible(
    client, session, users, monkeypatch
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)

    async def stopped() -> None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon is not running; start Docker"
        )

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", stopped)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="docker-stopped"),
        headers=as_user(USER),
    )
    groups = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user(USER),
    )

    assert response.status_code == 409
    assert "Docker daemon is not running" in response.json()["detail"]
    assert groups.status_code == 200
    assert groups.json()["items"] == []


def _lanes(response) -> dict[str, dict]:
    return {lane["provider"]: lane for lane in response.json()["lanes"]}


async def test_lane_readiness_names_both_server_owned_boundaries(
    client, monkeypatch
) -> None:
    async def stopped() -> None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: Docker daemon is not running; start Docker"
        )

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", stopped)
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *_args, **_kwargs: ["GE_GCPBATCH__PROJECT is unset"],
    )
    response = await client.get("/run-groups/readiness", headers=as_user(USER))

    assert response.status_code == 200
    lanes = _lanes(response)
    assert lanes["docker"]["ready"] is False
    assert lanes["docker"]["reason"] == (
        "Local Docker is unavailable: Docker daemon is not running; start Docker"
    )
    assert lanes["gcpbatch"]["ready"] is False
    assert "GE_GCPBATCH__PROJECT" in lanes["gcpbatch"]["reason"]


async def test_lane_readiness_lists_every_registered_lane_in_order(
    client, api_app, monkeypatch
) -> None:
    """248: the launcher renders the registry, so AWS Batch appears as a row."""
    from ge_api.services.run_group_lanes import EXECUTION_LANES

    services = api_app.state.services
    monkeypatch.setattr(
        api_app.state,
        "services",
        replace(
            services,
            settings=services.settings.model_copy(
                update={"awsbatch": AwsBatchSettings()}
            ),
        ),
    )
    response = await client.get("/run-groups/readiness", headers=as_user(USER))

    assert response.status_code == 200
    lanes = response.json()["lanes"]
    assert [lane["provider"] for lane in lanes] == [
        lane.provider for lane in EXECUTION_LANES
    ]
    aws = _lanes(response)["awsbatch"]
    assert aws["label"] == "AWS Batch"
    assert aws["supports_parallelism"] is True
    # 415: only the VM-booting lane offers a boot disk size.
    assert _lanes(response)["gcpbatch"]["sizes_boot_disk"] is True
    assert aws["sizes_boot_disk"] is False
    assert aws["ready"] is False
    assert "GE_AWSBATCH__ENABLED is false" in aws["reason"]


async def test_sandbox_provider_must_be_a_registered_lane() -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.run_group_lanes import lane_providers

    for provider in lane_providers():
        assert SandboxSelection(provider=provider).provider == provider
    with pytest.raises(ValueError, match="unknown execution lane"):
        SandboxSelection(provider="modal")


async def test_local_docker_refuses_when_the_worker_does_not_serve_docker(
    client, session, users, api_app
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    original_services = api_app.state.services
    api_app.state.services = replace(
        original_services,
        settings=Settings(runner={"environment": "gke"}),
    )
    try:
        readiness = await client.get("/run-groups/readiness", headers=as_user(USER))
        response = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key="docker-unserved"),
            headers=as_user(USER),
        )
        groups = await client.get(
            "/run-groups",
            params={"dataset_id": str(dataset_id)},
            headers=as_user(USER),
        )
    finally:
        api_app.state.services = original_services

    assert readiness.status_code == 200
    assert _lanes(readiness)["docker"]["ready"] is False
    assert (
        _lanes(readiness)["docker"]["reason"]
        == "Local Docker is unavailable: no worker serves Docker jobs"
    )
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Local Docker is unavailable: no worker serves Docker jobs"
    )
    assert groups.json()["items"] == []


async def test_broken_docker_cli_refuses_readiness_and_submission(
    client, session, users, monkeypatch
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)

    async def broken_cli(*_args, **_kwargs):
        raise OSError("cannot execute")

    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.shutil.which",
        lambda *_args, **_kwargs: "docker",
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.asyncio.create_subprocess_exec", broken_cli
    )
    # The autouse fixture stubbed the probe; put the real one back for this test.
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.require_local_docker",
        _REAL_REQUIRE_LOCAL_DOCKER,
    )
    readiness = await client.get("/run-groups/readiness", headers=as_user(USER))
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="docker-broken-cli"),
        headers=as_user(USER),
    )
    groups = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user(USER),
    )

    assert readiness.status_code == 200
    assert _lanes(readiness)["docker"]["ready"] is False
    assert "cannot start Docker CLI" in _lanes(readiness)["docker"]["reason"]
    assert response.status_code == 409
    assert "cannot start Docker CLI" in response.json()["detail"]
    assert groups.json()["items"] == []


async def test_receipt_eligible_groups_pool_across_attributed_users(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    first = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="first-owner"),
        headers=as_user(USER),
    )
    second = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="second-owner"),
        headers=as_user("dev-reviewer"),
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert (
        first.json()["comparison_fingerprint"]
        == second.json()["comparison_fingerprint"]
    )
    await _finish_with_receipt_evidence(session, first.json(), tasks)
    await _finish_with_receipt_evidence(session, second.json(), tasks)

    response = await client.get(
        f"/run-groups/{first.json()['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    expected_members = sorted(
        [
            {
                "group_id": first.json()["group_id"],
                "submitted_by": USER,
                "created_at": first.json()["created_at"],
            },
            {
                "group_id": second.json()["group_id"],
                "submitted_by": "dev-reviewer",
                "created_at": second.json()["created_at"],
            },
        ],
        key=lambda member: (member["created_at"], member["group_id"]),
    )
    assert response.json() == {
        "comparison_fingerprint": first.json()["comparison_fingerprint"],
        "contributor_count": 2,
        "run_count": 2,
        "limit": 50,
        "offset": 0,
        "members": expected_members,
    }
    hidden = await client.get(
        f"/run-groups/{first.json()['group_id']}/cohort",
        headers=as_user("dev-reviewer"),
    )
    assert hidden.status_code == 404
    paged = await client.get(
        f"/run-groups/{first.json()['group_id']}/cohort",
        params={"limit": 1, "offset": 1},
        headers=as_user(USER),
    )
    assert paged.status_code == 200, paged.text
    assert paged.json()["run_count"] == 2
    assert paged.json()["contributor_count"] == 2
    assert paged.json()["limit"] == 1
    assert paged.json()["offset"] == 1
    assert paged.json()["members"] == expected_members[1:]


async def test_task_scoped_batch_images_are_frozen_without_blocking_multi_task_groups(
    client, session, users, monkeypatch
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)

    async def task_scoped_sandboxes(_selection, *, tasks, **_kwargs):
        return [
            (
                "gcpbatch",
                {
                    "images": {
                        f"task-{task.name[-1]}:latest": (
                            "registry.example/"
                            f"task-{task.name[-1]}@sha256:{task.name[-1] * 64}"
                        )
                    }
                },
            )
            for task in tasks
        ]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        task_scoped_sandboxes,
    )
    request = _request(dataset_id, tasks, key="task-scoped-images")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post(
        "/run-groups",
        json=request,
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["environment"] == "gcpbatch"
    for child in response.json()["children"]:
        retained = await client.get(f"/jobs/{child['job_id']}", headers=as_user(USER))
        assert retained.status_code == 200, retained.text
        assert retained.json()["environment"] == "gcpbatch"
    assert response.json()["comparison_fingerprint"]["digest"].startswith("sha256:")


def _stub_lane_reasons(monkeypatch, provider: str, reasons: list[str]) -> None:
    """233c-2b: swap one lane's readiness for a fixed answer, everything
    else (slot_ceiling, images, ...) untouched."""

    async def readiness(_services, _session) -> list[str]:
        return reasons

    real = _run_group_lanes.lane_for(provider)
    stub = replace(real, readiness=readiness)

    def fake_lane_for(candidate: str):
        return stub if candidate == provider else _run_group_lanes.lane_for(candidate)

    monkeypatch.setattr("ge_api.routers.run_groups.lane_for", fake_lane_for)


async def _bare_sandboxes(_selection, *, tasks, **_kwargs):
    return [("gcpbatch", {}) for _task in tasks]


async def test_a_gcpbatch_launch_behind_its_toolchain_refuses_with_the_rebuild(
    client, session, users, monkeypatch
) -> None:
    """Code ships per job, so only a toolchain change leaves an image behind;
    the launch refuses as readiness reports, and queues no job."""
    dataset_id, tasks = await _benchmark(session, count=1)
    reason = (
        "runner_image_behind_contract: ge/batch-runner@sha256:aa has contract old, "
        "worker wants new; rebuild with `make build-batch-runner`"
    )
    _stub_lane_reasons(monkeypatch, "gcpbatch", [reason])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-behind-contract")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 409, response.text
    assert "make build-batch-runner" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_gcpbatch_launch_still_refuses_for_a_non_contract_reason(
    client, session, users, monkeypatch
) -> None:
    """Isolated from the real gcpbatch preflight (patched to pass) so this
    409 can only come from the lane's own readiness reason, not settings."""
    dataset_id, tasks = await _benchmark(session, count=1)
    _stub_lane_reasons(
        monkeypatch, "gcpbatch", ["a marker reason unrelated to any contract"]
    )
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-other-reason")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 409, response.text
    assert "a marker reason unrelated to any contract" in response.json()["detail"]


async def test_catalog_image_digest_changes_separate_docker_fingerprints(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    session.add(
        EnvironmentImage(
            reference="mutable:latest",
            repository="mutable",
            tag="latest",
            resolved_digest="sha256:" + "a" * 64,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
            image_origin=ImageOrigin.IMPORTED,
            imported_from_dataset_id=dataset_id,
        )
    )
    await session.flush()
    first = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="local-image-a"),
        headers=as_user(USER),
    )
    assert first.status_code == 202, first.text
    session.add(
        EnvironmentImage(
            reference="mutable:latest",
            repository="mutable",
            tag="latest",
            resolved_digest="sha256:" + "b" * 64,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
            image_origin=ImageOrigin.IMPORTED,
            imported_from_dataset_id=dataset_id,
        )
    )
    await session.flush()

    second = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="local-image-b"),
        headers=as_user(USER),
    )

    assert second.status_code == 202, second.text
    assert (
        first.json()["comparison_fingerprint"]
        != second.json()["comparison_fingerprint"]
    )


async def test_unselected_task_unresolved_image_does_not_block_a_subset(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    unresolved = EnvironmentImage(
        reference="unselected:latest",
        repository="unselected",
        tag="latest",
        resolved_digest=None,
        digest_source=ImageDigestSource.UNRESOLVED,
        image_origin=ImageOrigin.IMPORTED,
        imported_from_dataset_id=dataset_id,
    )
    session.add(unresolved)
    await session.flush()
    session.add(
        TaskEnvironmentImage(
            task_id=tasks[1].task_id,
            image_id=unresolved.image_id,
            role="agent",
        )
    )
    await session.flush()

    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:1], key="selected-runnable-task"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text


async def test_near_match_and_ineligible_groups_do_not_enter_a_cohort(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    base_request = _request(dataset_id, tasks, key="base")
    near_request = _request(dataset_id, tasks, key="near-attempt-policy")
    near_run = near_request["run"]
    assert isinstance(near_run, dict)
    near_run["n_attempts"] = 3
    harness_request = _request(dataset_id, tasks, key="near-harness")
    harness_run = harness_request["run"]
    assert isinstance(harness_run, dict)
    harness_run["agents"] = ["oracle"]
    pending_request = _request(dataset_id, tasks, key="pending-same-fingerprint")
    base = await client.post("/run-groups", json=base_request, headers=as_user(USER))
    near = await client.post(
        "/run-groups", json=near_request, headers=as_user("dev-reviewer")
    )
    harness = await client.post(
        "/run-groups", json=harness_request, headers=as_user("dev-reviewer")
    )
    pending = await client.post(
        "/run-groups", json=pending_request, headers=as_user("dev-reviewer")
    )
    assert (
        base.status_code
        == near.status_code
        == harness.status_code
        == pending.status_code
        == 202
    )
    assert (
        base.json()["comparison_fingerprint"]
        == pending.json()["comparison_fingerprint"]
    )
    assert (
        base.json()["comparison_fingerprint"] != near.json()["comparison_fingerprint"]
    )
    assert (
        base.json()["comparison_fingerprint"]
        != harness.json()["comparison_fingerprint"]
    )
    await _finish_with_receipt_evidence(session, base.json(), tasks)
    await _finish_with_receipt_evidence(session, near.json(), tasks)
    await _finish_with_receipt_evidence(session, harness.json(), tasks)

    response = await client.get(
        f"/run-groups/{base.json()['group_id']}/cohort", headers=as_user(USER)
    )
    pending_anchor = await client.get(
        f"/run-groups/{pending.json()['group_id']}/cohort",
        headers=as_user("dev-reviewer"),
    )

    assert response.status_code == 200, response.text
    assert [member["group_id"] for member in response.json()["members"]] == [
        base.json()["group_id"]
    ]
    assert pending_anchor.status_code == 409


async def test_partial_retry_keeps_complete_current_slot_receipts_eligible(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="partial-retry-cohort",
            max_retries=1,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group = created.json()
    await _finish_with_receipt_evidence(session, group, tasks)
    source = await session.get(JobSubmission, UUID(group["children"][0]["job_id"]))
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == UUID(group["group_id"]))
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    assert source is not None and slot is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="partial-retry-cohort-slot",
        policy=_retry_policy(1, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, replacement_result.execution.job_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(Job(job_id=replacement.job_id, harbor_payload={}))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=replacement.job_id,
            trial_name=f"receipt-{replacement.job_id}-0",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_evidence_authority": "host_attested"},
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{group['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["run_count"] == 1


async def test_submission_freezes_explicit_automatic_retry_authority(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-authority")
    run = request["run"]
    assert isinstance(run, dict)
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "1.25",
    }

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    group = response.json()
    assert group["automatic_retry"] == {
        "max_retries": 2,
        "spend_ceiling_usd": "1.25",
    }
    stored = await session.get(RunGroup, UUID(group["group_id"]))
    assert stored is not None
    assert stored.retry_max_retries == 2
    assert stored.retry_spend_ceiling_usd == Decimal("1.25")


async def test_submission_defaults_to_one_automatic_retry(
    client, session, users
) -> None:
    """194: the default budget is 1 (principal, 2026-09-08); `nop` costs $0, so
    the derived ceiling stays 0 and a free job needs no spend authority."""
    dataset_id, tasks = await _benchmark(session, count=1)

    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="automatic-retry-default"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["automatic_retry"] == {
        "max_retries": 1,
        "spend_ceiling_usd": "0",
    }


async def test_legacy_retry_spend_remains_readable_across_group_routes(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="legacy-retry-spend-read")
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    group = await session.get(RunGroup, group_id)
    assert group is not None
    group.retry_spend_ceiling_usd = Decimal("1234567890123.123456789")
    await session.flush()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    listing = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user(USER),
    )
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert detail.status_code == 200, detail.text
    assert listing.status_code == 200, listing.text
    assert cancelled.status_code == 202, cancelled.text
    assert replay.status_code == 202, replay.text
    assert detail.json()["automatic_retry"]["spend_ceiling_usd"] == (
        "1234567890123.123456789"
    )


async def test_an_effortless_replay_matches_a_group_hashed_before_model_effort_existed(
    client, session, users
) -> None:
    """Devin (PR 384): a pre-PR group's digest has no `model_effort` key at all;
    an identical effort-less replay must still return that group, not 409."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="pre-effort-digest")
    body = RunGroupSubmitRequest.model_validate(request)
    pre_pr_intent = body.model_dump(mode="json")
    pre_pr_intent["run"]["sandbox"].pop("disk_gb")  # 415: absent pre-415
    del pre_pr_intent["run"]["model_effort"]
    # Layer 2 of the launch-options stack added `agent_options`; same rule.
    del pre_pr_intent["run"]["agent_options"]
    # Harness versions added `harness_versions`; same rule.
    del pre_pr_intent["run"]["harness_versions"]
    if body.run.parallelism is None:
        pre_pr_intent["run"].pop("parallelism", None)
    pre_pr_intent["run"].pop("max_concurrency")  # 429: absent pre-429
    pre_pr_intent["selection"]["task_ids"] = sorted(
        pre_pr_intent["selection"]["task_ids"]
    )
    pre_pr_digest = canonical_run_group_digest(pre_pr_intent)
    assert run_groups_service.request_intent_digest(body) == pre_pr_digest
    legacy_intent = dict(pre_pr_intent, run=dict(pre_pr_intent["run"]))
    legacy_intent["run"].pop("automatic_retry")
    assert run_groups_service._legacy_default_retry_digest(body) == (
        canonical_run_group_digest(legacy_intent)
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group = await session.get(RunGroup, UUID(created.json()["group_id"]))
    assert group is not None
    group.request_digest = pre_pr_digest
    await session.flush()

    replay = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == created.json()["group_id"]


async def test_default_retry_authority_accepts_a_legacy_request_digest(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="legacy-default-retry-digest")
    body = RunGroupSubmitRequest.model_validate(request)
    legacy_intent = body.model_dump(mode="json")
    legacy_intent["run"].pop("automatic_retry")
    legacy_intent["run"].pop("parallelism")
    legacy_intent["run"].pop("max_concurrency")  # 429: absent pre-429
    # A genuine pre-154 row predates `model_effort` (PR 384) and has no key at all.
    legacy_intent["run"].pop("model_effort")
    legacy_intent["run"].pop("agent_options")
    legacy_intent["run"].pop("harness_versions")
    legacy_intent["run"]["sandbox"].pop("disk_gb")  # 415: absent pre-415
    legacy_intent["selection"]["task_ids"] = sorted(
        legacy_intent["selection"]["task_ids"]
    )
    legacy_digest = canonical_run_group_digest(legacy_intent)
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group = await session.get(RunGroup, UUID(created.json()["group_id"]))
    assert group is not None
    group.request_digest = legacy_digest
    # 194: the legacy-digest fallback recognizes the pre-154 backfill shape 0/0,
    # not today's default (1, derived ceiling); simulate a genuine pre-154 row.
    group.retry_max_retries = 0
    group.retry_spend_ceiling_usd = Decimal(0)
    await session.flush()

    replay = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == created.json()["group_id"]


async def test_automatic_retry_refuses_a_copied_image_the_registry_lost(
    client, session, users
) -> None:
    # Unattended retries copy the source's resolved images; with the liveness
    # checker wired through the scheduler, a GC'd digest is refused at requeue
    # instead of being cloned and dying mid-trial (179; PR 230, Macroscope).
    from ge_api.db.tables import JobSandboxImage

    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-dead-image")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    gone = "us-east1-docker.pkg.dev/p/ge/ds-env@sha256:" + "e" * 64
    await session.refresh(source, ["sandbox_images"])
    source.sandbox_images.append(
        JobSandboxImage(reference="ds-env:1", registry_reference=gone)
    )
    await session.flush()

    async def liveness(_refs: set[str]) -> set[str]:
        return {gone}  # the registry lost this one

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10, image_liveness=liveness
    )
    assert (result.evaluated, result.created, result.refused) == (1, 0, 1)


@pytest.mark.parametrize(
    ("stage", "reason", "retained"),
    [
        ("agent", "runner_transport", None),
        ("grader", "capacity_unavailable", "cas:" + "a" * 64),
    ],
)
async def test_automatic_retry_sweep_evaluates_only_its_own_deployments_sources(
    client, session, users, stage: str, reason: str, retained: str | None
) -> None:
    """A stack sharing the database never retries another stack's job."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-deployment")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.deployment = "prod"
    source.status = RunStatus.FAILED
    source.failure_stage = stage
    source.failure_reason = reason
    source.failure_retryable = True
    source.retained_output_ref = retained
    await session.flush()

    elsewhere = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10, deployment="local-djb"
    )
    own = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10, deployment="prod"
    )

    assert elsewhere.evaluated == 0
    assert (own.evaluated, own.created) == (1, 1)
    # The replacement belongs to its source's stack, not the default one here.
    replacement = await session.scalar(
        sa.select(JobSubmission).where(
            JobSubmission.task_id == source.task_id,
            JobSubmission.job_id != source.job_id,
        )
    )
    assert replacement is not None and replacement.deployment == "prod"


async def test_automatic_retry_of_a_child_that_died_while_held_keeps_the_hold(
    client, session, users
) -> None:
    """Codex security r2, PR 425: the run-group replacement inherits the
    publish hold like `/retry-agent` does, so the worker rechecks and remaps
    before launch. Red before: the clone carried none of it."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-held-child")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.wait_reason = "image_publish"
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created) == (1, 1)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None and current.job_id != source.job_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    from ge_api.db.tables import Task

    org = await session.scalar(
        sa.select(Task.org).where(Task.task_id == replacement.task_id)
    )
    assert replacement.wait_reason == "image_publish"
    assert (
        replacement.last_error
        == f"waiting for image publish dataset-images/plain/{org}"
    )


async def test_automatic_retry_replaces_each_current_failed_slot_once(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-current-slot")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "0",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    now = datetime.now(UTC)

    first = await schedule_automatic_run_group_retries(session, now=now, limit=10)
    second = await schedule_automatic_run_group_retries(
        session, now=now + timedelta(seconds=1), limit=10
    )

    assert (first.evaluated, first.created, first.exhausted) == (1, 1, 0)
    assert (second.evaluated, second.created, second.exhausted) == (0, 0, 0)
    source_execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert source_execution is not None
    assert source_execution.automatic_retry_decision == "scheduled"
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    await session.flush()
    shown = await client.get(
        f"/run-groups/{response.json()['group_id']}", headers=as_user(USER)
    )
    assert shown.status_code == 200, shown.text
    [child] = shown.json()["children"]
    # The drill-down follows the execution the status describes (Codex review).
    assert child["job_id"] == str(source_id)
    assert child["current_job_id"] == str(current.job_id)


async def test_default_automatic_retry_budget_schedules_exactly_one_retry(
    client, session, users
) -> None:
    """194: default `max_retries` is 1 (principal, 2026-09-08): one scheduled
    replacement for a rate-limited attempt, and its own rate limit exhausts it."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-default-budget")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    assert response.json()["automatic_retry"]["max_retries"] == 1
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    # Shape matches the worker's own failure writes (ge_worker/store.py).
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "rate_limit"
    source.failure_retryable = True

    first = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (first.evaluated, first.created, first.exhausted) == (1, 1, 0)
    source_execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert source_execution is not None
    assert source_execution.automatic_retry_decision == "scheduled"
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None and current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    replacement.status = RunStatus.FAILED
    replacement.failure_stage = "agent"
    replacement.failure_reason = "rate_limit"
    replacement.failure_retryable = True

    second = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC) + timedelta(seconds=1), limit=10
    )

    assert (second.evaluated, second.created, second.exhausted) == (1, 0, 1)
    replacement_execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == current.job_id
        )
    )
    assert replacement_execution is not None
    assert replacement_execution.automatic_retry_decision == "retry_count_exhausted"


async def test_default_ceiling_survives_the_initial_attempts_actual_cost(
    client, session, users
) -> None:
    """194 (Devin, PR 268): the ceiling is extra retry spend, so a $2 launch that
    actually spent $3 before a rate limit still affords its $2 retry."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-costed-launch")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["estimated_usd"] = 2.0
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    assert response.json()["automatic_retry"] == {
        "max_retries": 1,
        "spend_ceiling_usd": "2.0",
    }
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None and source.estimated_usd == 2.0
    # Shape matches the worker's own failure writes (ge_worker/store.py) and
    # the ingested Harbor cost row (Job.cost_usd) for the initial attempt.
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "rate_limit"
    source.failure_retryable = True
    session.add(
        Job(
            job_id=source_id,
            n_total_trials=1,
            n_completed_trials=0,
            cost_usd=3.0,
            started_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
            finished_at=datetime(2026, 9, 8, 12, 1, tzinfo=UTC),
            harbor_payload={},
        )
    )
    await session.flush()

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert execution is not None
    assert execution.automatic_retry_decision == "scheduled"


def test_default_retry_spend_ceiling_derives_a_positive_budget_from_launch_cost() -> (
    None
):
    """194 scope 2, direction 2: a costed launch must not derive a $0 ceiling;
    a $2 launch with one retry may spend $2 more than its own attempts."""
    job = JobSubmission(estimated_usd=2.0)
    snapshot = run_groups_service.ExecutionSnapshot(
        targets=(("aider", "vendor/model"),),
        credentials=(),
        env=(),
        gateway=None,
        n_attempts=2,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
    )

    ceiling = run_groups_service._default_retry_spend_ceiling_usd(
        [job], snapshot, max_retries=1
    )

    assert ceiling == Decimal("2.0")
    # Direction 1: the scheduler adds the launch's own $2 to this extra authority.
    schedule = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE, SystemErrorKind.RATE_LIMIT
        ),
        retry_attempt_count=0,
        max_retries=1,
        cumulative_spend_usd=Decimal("2.00"),
        estimated_next_spend_usd=Decimal("2.00"),
        spend_ceiling_usd=ceiling + Decimal("2.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime.now(UTC),
    )
    assert schedule.reason is RetryScheduleReason.SCHEDULED


def test_default_retry_spend_ceiling_covers_every_slot_in_the_group() -> None:
    """194 (controller): the extra authority is group-wide, so two $2 tasks with
    one retry each get $4 more; the scheduler adds their own $4 of attempts."""
    jobs = [JobSubmission(estimated_usd=2.0), JobSubmission(estimated_usd=2.0)]
    snapshot = run_groups_service.ExecutionSnapshot(
        targets=(("aider", "vendor/model"),),
        credentials=(),
        env=(),
        gateway=None,
        n_attempts=1,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
    )

    ceiling = run_groups_service._default_retry_spend_ceiling_usd(
        jobs, snapshot, max_retries=1
    )

    assert ceiling == Decimal("4.00")
    second = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE, SystemErrorKind.RATE_LIMIT
        ),
        retry_attempt_count=0,
        max_retries=1,
        cumulative_spend_usd=Decimal("6.00"),
        estimated_next_spend_usd=Decimal("2.00"),
        spend_ceiling_usd=ceiling + Decimal("4.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime.now(UTC),
    )
    assert second.reason is RetryScheduleReason.SCHEDULED


def test_default_retry_spend_ceiling_stays_zero_for_a_free_launch() -> None:
    """194: a $0 job derives a $0 ceiling; no non-zero floor is invented."""
    job = JobSubmission(estimated_usd=None)
    snapshot = run_groups_service.ExecutionSnapshot(
        targets=(("nop", None),),
        credentials=(),
        env=(),
        gateway=None,
        n_attempts=1,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
    )

    ceiling = run_groups_service._default_retry_spend_ceiling_usd(
        [job], snapshot, max_retries=1
    )

    assert ceiling == Decimal(0)


async def test_operator_retry_can_replace_an_eligible_slot_after_automatic_exhaustion(
    client, session, users, engine
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        # 194: max_retries=0 is an explicit choice here (the exhausted
        # precondition this test needs), not the platform default anymore.
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-exhausted",
            max_retries=0,
            spend_ceiling="0",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic == AutomaticRetryBatchResult(4, 0, 4, 0)

    advisory_calls: list[str] = []

    def retain_advisory_call(_conn, _cursor, statement, *_args) -> None:
        if "pg_advisory_xact_lock" in statement:
            advisory_calls.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", retain_advisory_call)
    try:
        response = await client.post(
            f"/run-groups/{group_id}/retry",
            json={
                "idempotency_key": "operator-retry-1",
                "reason_codes": ["sandbox_startup_loss"],
                "max_replacements": 4,
                "spend_ceiling_usd": "1.00",
            },
            headers=as_user(USER),
        )
    finally:
        sa.event.remove(
            engine.sync_engine,
            "before_cursor_execute",
            retain_advisory_call,
        )

    assert response.status_code == 202, response.text
    assert len(advisory_calls) == 1
    payload = response.json()
    assert payload["group_id"] == str(group_id)
    assert payload["affected_count"] == 4
    assert payload["created_count"] == 4
    assert payload["skipped_count"] == 0
    assert payload["replayed"] is False
    assert len(payload["replacement_job_ids"]) == 4
    assert str(source.job_id) not in payload["replacement_job_ids"]
    operator_request = await session.scalar(
        sa.select(RunGroupOperatorRetryRequest).where(
            RunGroupOperatorRetryRequest.idempotency_key == "operator-retry-1"
        )
    )
    assert operator_request is not None
    retained_reasons = tuple(
        await session.scalars(
            sa.select(RunGroupOperatorRetryReason.reason_code).where(
                RunGroupOperatorRetryReason.request_id == operator_request.request_id
            )
        )
    )
    assert retained_reasons == (SystemErrorKind.SANDBOX_STARTUP_LOSS,)

    replay = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.0",
        },
        headers=as_user(USER),
    )
    assert replay.status_code == 202, replay.text
    replay_payload = replay.json()
    assert replay_payload == {**payload, "replayed": True}

    conflict = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 3,
            "spend_ceiling_usd": "1.0",
        },
        headers=as_user(USER),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"] == (
        "idempotency key belongs to another retry intent"
    )


async def test_operator_retry_accepts_one_maximum_atomic_source_slice(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="operator-retry-maximum-source")
    run = request["run"]
    assert isinstance(run, dict)
    run["agents"] = ["nop"] * 32
    run["n_attempts"] = 8
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.flush()

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-maximum-source-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 256,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 256
    assert response.json()["created_count"] == 256
    assert response.json()["skipped_count"] == 0


async def test_operator_retry_waits_for_automatic_authority_to_exhaust(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-before-exhaustion",
            max_retries=1,
            spend_ceiling="1.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-before-exhaustion-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 0
    assert response.json()["created_count"] == 0
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic.created == 4


async def test_operator_retry_can_add_fresh_spend_after_automatic_spend_exhaustion(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-spend-exhausted",
            max_retries=1,
            spend_ceiling="0.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    source.estimated_usd = 1.0
    session.add(
        Job(
            job_id=source.job_id,
            cost_usd=0.123456789,
            harbor_payload={},
        )
    )
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic == AutomaticRetryBatchResult(4, 0, 4, 0)
    decisions = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                RunGroupAttemptExecution.job_id == source.job_id
            )
        )
    )
    assert decisions == {"spend_ceiling_exceeded"}

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-spend-exhausted-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 4
    assert response.json()["created_count"] == 4


@pytest.mark.parametrize(
    "decision", ["schedule_window_exceeded", "replacement_refused"]
)
async def test_operator_retry_may_follow_any_finished_automatic_decision(
    client, session, users, decision
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key=f"operator-retry-{decision}"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.job_id == source.job_id)
        .values(
            automatic_retry_decision=decision,
            automatic_retry_evaluated_at=datetime.now(UTC),
            automatic_retry_error=(
                "replacement construction refused"
                if decision == "replacement_refused"
                else None
            ),
        )
    )

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": f"operator-retry-{decision}-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    # 445 reverses 154 here: once the scheduler has decided, however it decided,
    # the run is the operator's to retry ("everything should be retryable").
    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 4
    assert response.json()["created_count"] == 4


async def test_operator_retry_rejects_a_fail_fast_reason_before_group_lookup(
    client, users
) -> None:
    response = await client.post(
        f"/run-groups/{uuid4()}/retry",
        json={
            "idempotency_key": "operator-retry-auth-failure",
            "reason_codes": ["authentication_failure"],
            "max_replacements": 1,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"][-2:] == ["reason_codes", 0]


async def _ingest_failed_source(session, created) -> JobSubmission:
    """The shape the six runs of 2026-09-18 hold in the dev database: the VM
    succeeded, terminal bookkeeping gave up, and nothing classified the failure."""
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.SUCCEEDED
    source.terminalization_attempts = 3
    source.last_error = "harbor reported success but wrote no result"
    assert source.failure_stage is None and source.failure_reason is None
    assert source.failure_retryable is None
    await session.flush()
    return source


def _retry_state(response) -> dict[str, object]:
    """The retry-state body with its estimate as a number, so `0` equals `0.0`."""
    body = response.json()
    body["retryable_estimated_usd"] = Decimal(body["retryable_estimated_usd"])
    return body


async def test_an_unclassified_failed_run_is_retryable_by_the_operator(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-unclassified"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await _ingest_failed_source(session, created)

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(state) == {
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 4,
        "unavailable_count": 0,
        "recoverable_count": 4,
        "retryable_estimated_usd": Decimal(0),
    }

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-unclassified-1",
            "max_replacements": 4,
            "spend_ceiling_usd": "100.00",
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["affected_count"], body["created_count"]) == (4, 4)
    replay = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-unclassified-1",
            "max_replacements": 4,
            "spend_ceiling_usd": "100.00",
        },
        headers=as_user(USER),
    )
    assert replay.json()["replayed"] is True
    assert replay.json()["replacement_job_ids"] == body["replacement_job_ids"]
    reasons = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.reason_code).where(
                RunGroupAttemptExecution.predecessor_job_id == source.job_id
            )
        )
    )
    assert reasons == {SystemErrorKind.PLATFORM_FAILURE}


async def test_a_retry_that_creates_nothing_says_why_and_the_state_prices_it(
    client, session, users
) -> None:
    """458: run group 8f46380b. `fail_unstarted_launch` wrote `image_publish_failed`,
    not retryable, $1.50 a slot, and the runs table sent a $0 ceiling."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-zero-ceiling"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "image_publish_failed"
    source.failure_retryable = False
    source.estimated_usd = 6.0
    await session.flush()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.json()["retryable_count"] == 4
    assert Decimal(state.json()["retryable_estimated_usd"]) == Decimal("6")

    silent = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-zero-ceiling-1",
            "max_replacements": 256,
            "spend_ceiling_usd": "0",
        },
        headers=as_user(USER),
    )
    assert silent.status_code == 202, silent.text
    assert silent.json()["created_count"] == 0
    assert silent.json()["skipped_reasons"] == {"spend_ceiling_exceeded": 4}

    priced = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-zero-ceiling-2",
            "max_replacements": 256,
            "spend_ceiling_usd": state.json()["retryable_estimated_usd"],
        },
        headers=as_user(USER),
    )
    assert priced.status_code == 202, priced.text
    assert priced.json()["created_count"] == 4
    assert priced.json()["skipped_reasons"] == {}


async def test_a_tiny_retry_estimate_is_fixed_point_never_an_exponent(
    client, session, users
) -> None:
    """PR 452 Codex: `str(Decimal("4E-8") / 4)` is `1E-8`; the runs table reads a
    plain decimal, so an exponent put its limit back to 0 and every slot was skipped."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-tiny-estimate"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "image_publish_failed"
    source.failure_retryable = False
    source.estimated_usd = 0.00000004
    await session.flush()

    state = await client.get(
        f"/run-groups/{created.json()['group_id']}/retry-state", headers=as_user(USER)
    )

    text = state.json()["retryable_estimated_usd"]
    assert "e" not in text.lower(), text
    assert Decimal(text) == Decimal("0.00000004")


async def test_the_estimate_funds_every_slot_when_the_split_is_not_exact(
    client, session, users
) -> None:
    """PR 452 Codex: a replacement stores its per-slot estimate as a float, so three
    thirds of a cent add up to more than the cent the exact sum advertised."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="operator-retry-uneven-split")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 3
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "image_publish_failed"
    source.failure_retryable = False
    source.estimated_usd = 0.01
    await session.flush()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-uneven-split-1",
            "max_replacements": 256,
            "spend_ceiling_usd": state.json()["retryable_estimated_usd"],
        },
        headers=as_user(USER),
    )

    assert retried.status_code == 202, retried.text
    assert retried.json()["skipped_reasons"] == {}
    assert retried.json()["created_count"] == 3


async def test_an_operator_retry_names_a_source_that_already_holds_a_trial(
    client, session, users
) -> None:
    """A retained `Trial` row (what ingest writes) keeps its source from being rerun;
    an unlisted refusal is one fixed code, never the refusal's own text."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-retained-trial"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "image_publish_failed"
    source.failure_retryable = False
    source.estimated_usd = 6.0
    session.add(Job(job_id=source_id, harbor_payload={}))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=source_id,
            trial_name="retained-success",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.flush()

    # PR 452 Codex: the retry skips this source, so the estimate must not price it.
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert Decimal(state.json()["retryable_estimated_usd"]) == 0

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-retained-trial-1",
            "max_replacements": 256,
            "spend_ceiling_usd": "100.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 0
    assert response.json()["skipped_reasons"] == {"retained_trials": 4}


def test_a_refusal_outside_the_registry_is_one_fixed_code() -> None:
    """Review 6: a dead-image refusal's text names image references, and a map keyed
    by free text grows with every distinct failure."""
    from ge_api.services.run_group_retries import _refusal_code

    refused = RunGroupRefused("sandbox image us-east1-docker.pkg.dev/p/ge/x@sha256:ab")
    assert _refusal_code(refused) == "refused"


async def test_a_run_whose_vm_succeeded_is_recovered_without_a_new_job(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="recover-results"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await _ingest_failed_source(session, created)
    # What the runner's terminal proof recorded on the six runs of 2026-09-18.
    source.terminal_error = "output not materialised: unexpected files under /runs/x"
    await session.flush()
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.json()["recoverable_count"] == 4

    hidden = await client.post(
        f"/run-groups/{group_id}/recover-results", headers=as_user("dev-reviewer")
    )
    assert hidden.status_code == 404
    response = await client.post(
        f"/run-groups/{group_id}/recover-results", headers=as_user(USER)
    )
    assert response.status_code == 202, response.text
    assert response.json()["recovered_job_ids"] == [str(source.job_id)]

    await session.refresh(source)
    # Exactly what a new workflow enters TERMINALIZE on, once one is started.
    assert source.status is RunStatus.RUNNING
    assert source.terminal_status is RunStatus.SUCCEEDED
    assert source.terminalization_attempts == 0
    assert source.workflow_run_id is None and source.finished_at is None
    # Walk, 2026-09-18: the recovered runs succeeded but still showed this text,
    # because the lane re-stamps `last_error` from the terminal proof's error.
    assert source.terminal_error is None and source.last_error is None
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
        == jobs_before
    )
    again = await client.post(
        f"/run-groups/{group_id}/recover-results", headers=as_user(USER)
    )
    assert again.json()["recovered_job_ids"] == []


async def test_an_operator_rerun_is_held_to_the_account_ceiling(
    client, api_app, session, users
) -> None:
    """Codex security, PR 441: the first submit calls the meter on the aggregate
    estimate; a rerun inserted replacement jobs without asking. Red before: 202."""
    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings

    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="rerun-over-ceiling"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await _ingest_failed_source(session, created)
    source.estimated_usd = 5.0
    await session.flush()
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )
    api_app.state.services = replace(
        api_app.state.services,
        meter=NoopCostMeter(MeterSettings(default_max_job_usd=0.01)),
    )

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "rerun-over-ceiling-1",
            "max_replacements": 4,
            "spend_ceiling_usd": "100.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 402, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
        == jobs_before
    )


@pytest.mark.parametrize("first", ["recover", "rerun"])
async def test_free_recovery_and_a_paid_rerun_never_both_act_on_one_run(
    client, session, users, first
) -> None:
    """Review finding 10 (445) said nothing coordinates the two. Both take the run
    group's row lock, and each removes the run from the other's selection: recovery
    makes it RUNNING (a rerun needs FAILED); a rerun makes its replacement the slot's
    current execution (recovery reads only current executions)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key=f"recover-or-rerun-{first}"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    source = await _ingest_failed_source(session, created)
    rerun_body = {
        "idempotency_key": f"recover-or-rerun-{first}-1",
        "max_replacements": 4,
        "spend_ceiling_usd": "100.00",
    }

    async def recover() -> list[str]:
        response = await client.post(
            f"/run-groups/{group_id}/recover-results", headers=as_user(USER)
        )
        assert response.status_code == 202, response.text
        return response.json()["recovered_job_ids"]

    async def rerun() -> int:
        response = await client.post(
            f"/run-groups/{group_id}/retry", json=rerun_body, headers=as_user(USER)
        )
        assert response.status_code in (202, 409), response.text
        return response.json().get("created_count", 0)

    if first == "recover":
        assert await recover() == [str(source.job_id)]
        assert await rerun() == 0
    else:
        assert await rerun() > 0
        assert await recover() == []


async def test_operator_retry_openapi_advertises_only_retryable_reasons(client) -> None:
    response = await client.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()["components"]["schemas"]["OperatorRetryReason"]
    assert schema["enum"] == [
        "rate_limit",
        "transient_provider_5xx",
        "sandbox_startup_loss",
        "worker_lease_loss",
        "capacity_unavailable",
        "platform_failure",
    ]


async def test_retry_spend_authority_rejects_context_exceeding_decimals(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    launch = _request_with_retry(
        dataset_id,
        tasks,
        key="automatic-retry-huge-spend",
        max_retries=1,
        spend_ceiling="1e1000000",
    )

    automatic = await client.post("/run-groups", json=launch, headers=as_user(USER))
    operator = await client.post(
        f"/run-groups/{uuid4()}/retry",
        json={
            "idempotency_key": "operator-retry-huge-spend",
            "reason_codes": ["rate_limit"],
            "max_replacements": 1,
            "spend_ceiling_usd": "1e1000000",
        },
        headers=as_user(USER),
    )

    assert automatic.status_code == 422, automatic.text
    assert operator.status_code == 422, operator.text
    assert automatic.json()["detail"][0]["loc"][-1] == "spend_ceiling_usd"
    assert operator.json()["detail"][0]["loc"][-1] == "spend_ceiling_usd"


async def test_operator_retry_rolls_back_a_partially_affordable_source(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-atomic-spend"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    source.estimated_usd = 4.0
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic == AutomaticRetryBatchResult(4, 0, 4, 0)

    bounded = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-too-few",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 3,
            "spend_ceiling_usd": "4.00",
        },
        headers=as_user(USER),
    )
    assert bounded.status_code == 202, bounded.text
    assert bounded.json()["affected_count"] == 4
    assert bounded.json()["created_count"] == 0
    assert bounded.json()["skipped_count"] == 4
    assert bounded.json()["skipped_reasons"] == {"replacement_limit": 4}

    refused = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-too-cheap",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "3.00",
        },
        headers=as_user(USER),
    )
    assert refused.status_code == 202, refused.text
    assert refused.json() == {
        "group_id": str(group_id),
        "affected_count": 4,
        "created_count": 0,
        "skipped_count": 4,
        "replayed": False,
        "replacement_job_ids": [],
        "skipped_reasons": {"spend_ceiling_exceeded": 4},
    }

    accepted = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-affordable",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "4.00",
        },
        headers=as_user(USER),
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["created_count"] == 4


async def test_a_dev_cannot_retry_a_group_that_spends_the_platform_key(
    client, api_app, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-platform-funded"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    # The row PlatformGatewayIntent.route_row writes for a no-credential route.
    session.add(
        JobGatewayRoute(
            job_id=source_id,
            gateway_id="litellm-test",
            key_alias=f"ge-job-{source_id}",
            model="openrouter/deepseek/deepseek-chat",
            secret_ref=f"litellm-test/ge-job-{source_id}",
            funding_route="platform",
        )
    )
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-platform-funded-dev",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user("dev-dev"),
    )

    assert response.status_code == 409, response.text
    assert "your own provider credential" in response.json()["detail"]
    assert not await session.scalar(
        sa.select(RunGroupOperatorRetryRequest).where(
            RunGroupOperatorRetryRequest.idempotency_key
            == "operator-retry-platform-funded-dev"
        )
    )


async def test_operator_retry_conceals_another_principals_group(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-private"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-private-other",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user("dev-lab"),
    )

    assert response.status_code == 404, response.text


async def test_operator_retry_selects_a_model_failure(client, session, users) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-model-failure"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "model_execution"
    source.failure_retryable = False

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-model-failure-1",
            # Principal, 2026-09-18: "models are non deterministic one fail today
            # might be one that passes in 5 mins" -- a model failure is retryable.
            "reason_codes": ["platform_failure"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["affected_count"], body["created_count"]) == (4, 4)
    assert len(body["replacement_job_ids"]) == 4


async def test_operator_retry_selects_only_requested_retryable_reasons(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        # 194: max_retries=0 is an explicit choice here (the exhausted
        # precondition this test needs), not the platform default anymore.
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-filter",
            max_retries=0,
            spend_ceiling="0",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for source_id, reason in zip(
        source_ids,
        ["bundle_unavailable", "gateway_transport", "rate_limit"],
        strict=True,
    ):
        source = await session.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = reason
        source.failure_retryable = True
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic == AutomaticRetryBatchResult(12, 0, 12, 0)

    sandbox = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-filter-sandbox",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )
    provider = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-filter-provider",
            "reason_codes": ["transient_provider_5xx"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )
    rate_limit = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-filter-rate-limit",
            "reason_codes": ["rate_limit"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert sandbox.status_code == 202, sandbox.text
    assert provider.status_code == 202, provider.text
    assert sandbox.json()["affected_count"] == 4
    assert sandbox.json()["created_count"] == 4
    assert provider.json()["affected_count"] == 4
    assert provider.json()["created_count"] == 4
    assert rate_limit.status_code == 202, rate_limit.text
    assert rate_limit.json()["affected_count"] == 4
    assert rate_limit.json()["created_count"] == 4
    assert set(sandbox.json()["replacement_job_ids"]).isdisjoint(
        provider.json()["replacement_job_ids"]
    )
    assert set(rate_limit.json()["replacement_job_ids"]).isdisjoint(
        sandbox.json()["replacement_job_ids"] + provider.json()["replacement_job_ids"]
    )


async def test_concurrent_operator_retry_replay_returns_one_replacement_set(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as setup_client:
            created = await setup_client.post(
                "/run-groups",
                json=_request(dataset_id, tasks, key="operator-retry-race"),
                headers=as_user(USER),
            )
        assert created.status_code == 202, created.text
        async with factory.begin() as evidence:
            source = await evidence.get(
                JobSubmission, UUID(created.json()["children"][0]["job_id"])
            )
            assert source is not None
            source.status = RunStatus.FAILED
            source.terminal_status = RunStatus.FAILED
            source.failure_stage = "agent"
            source.failure_reason = "bundle_unavailable"
            source.failure_retryable = True
        request = {
            "idempotency_key": "operator-retry-race-1",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        }
        path = f"/run-groups/{created.json()['group_id']}/retry"
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as one,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as two,
        ):
            first, second = await asyncio.gather(
                one.post(path, json=request, headers=as_user(USER)),
                two.post(path, json=request, headers=as_user(USER)),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert sorted([first.json()["replayed"], second.json()["replayed"]]) == [
        False,
        True,
    ]
    assert {**first.json(), "replayed": False} == {
        **second.json(),
        "replayed": False,
    }


async def test_cancelled_failed_group_does_not_automatically_retry(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request_with_retry(
        dataset_id,
        tasks,
        key="cancelled-failed-auto-retry",
        max_retries=1,
        spend_ceiling="1",
    )
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()

    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(source)
    assert source.cancel_requested_at is not None
    assert result == AutomaticRetryBatchResult(0, 0, 0, 0)
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_automatic_retry_clones_fresh_unactivated_gateway_intent(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-gateway")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "0",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias=f"ge-job-{source_id}",
        model="openrouter/example/model",
        protocol="openai_compatible",
        max_budget_usd=1.0,
        token_id="predecessor-token",
        secret_ref=f"secret://gateway/{source_id}",
    )
    lifecycle = _RetryGatewayLifecycle()
    # 461: the replacement takes the submitter's cap as set now, not the frozen 1.0.
    limit = await client.put(
        "/settings/spend-limit",
        json={"max_spend_per_run_usd": 4},
        headers=as_user(USER),
    )
    assert limit.status_code == 200, limit.text

    result = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        gateway_route_lifecycle=lifecycle,
    )

    assert result.created == 1
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    route = await session.get(JobGatewayRoute, current.job_id)
    assert route is not None
    assert route.key_alias == f"ge-job-{current.job_id}"
    assert route.secret_ref == lifecycle.secret_ref(current.job_id)
    assert route.token_id is None
    assert route.model == "openrouter/example/model"
    assert route.protocol == "openai_compatible"
    assert route.max_budget_usd == 4.0


async def test_automatic_retry_refuses_a_self_hosted_alias_no_longer_served(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-self-hosted")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    # The endpoint that served this alias is gone (revoked, silent, or unlisted).
    source.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias=f"ge-job-{source_id}",
        model="sh-deadbeef-gone",
        protocol="openai_compatible",
        max_budget_usd=1.0,
        token_id="predecessor-token",
        secret_ref=f"secret://gateway/{source_id}",
    )

    result = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=10,
        gateway_route_lifecycle=_RetryGatewayLifecycle(),
    )

    assert (result.created, result.refused) == (0, 1)
    refused = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.automatic_retry_decision == "replacement_refused"
        )
    )
    assert refused is not None
    assert refused.automatic_retry_error == (
        "self-hosted model is no longer served by one of your connected endpoints"
    )
    assert await session.scalar(sa.select(JobGatewayRoute.job_id)) == source_id


async def test_refused_automatic_candidate_does_not_block_a_sibling(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="automatic-retry-isolation")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "0",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_ids = [UUID(child["job_id"]) for child in response.json()["children"]]
    sources = [await session.get(JobSubmission, job_id) for job_id in source_ids]
    assert all(source is not None for source in sources)
    for source in sources:
        assert source is not None
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
    assert sources[0] is not None
    sources[0].harbor_job_config = {"agents": [], "n_attempts": 1}

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.refused) == (2, 1, 1)
    decisions = set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                RunGroupAttemptExecution.attempt_number == 0
            )
        )
    )
    assert decisions == {"scheduled", "replacement_refused"}
    refused = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.automatic_retry_decision == "replacement_refused"
        )
    )
    assert refused is not None
    assert refused.automatic_retry_error == (
        "retry source has no frozen spend denominator"
    )


async def test_automatic_retry_ignores_model_execution_failure(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-model-failure")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "1",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "agent_execution"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert result.evaluated == 0
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert execution is not None
    assert execution.automatic_retry_decision is None


async def test_automatic_retry_refuses_a_source_with_retained_trials(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-retained-trial")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "1",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    session.add(Job(job_id=source_id, harbor_payload={}))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=source_id,
            trial_name="retained-success",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.refused) == (2, 0, 2)
    decisions = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.automatic_retry_decision).where(
                RunGroupAttemptExecution.job_id == source_id
            )
        )
    )
    assert decisions == ("replacement_refused", "replacement_refused")
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.job_id != source_id)
        )
        == 0
    )


async def test_automatic_retry_rolls_back_a_partially_affordable_source(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="automatic-retry-atomic-budget")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "0.7",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.estimated_usd = 1.2

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (2, 0, 2)
    current_ids = set(
        await session.scalars(sa.select(RunGroupAttemptCurrentExecution.job_id))
    )
    assert current_ids == {source_id}
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


async def test_automatic_retry_defers_when_a_source_slot_is_locked(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            request = _request(dataset_id, tasks, key="automatic-retry-slot-lock")
            run = request["run"]
            assert isinstance(run, dict)
            run["n_attempts"] = 2
            run["automatic_retry"] = {
                "max_retries": 1,
                "spend_ceiling_usd": "1",
            }
            created = await independent_client.post(
                "/run-groups", json=request, headers=as_user(USER)
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True

    async with factory() as blocker, blocker.begin():
        locked = await blocker.scalar(
            sa.select(RunGroupAttemptCurrentExecution)
            .where(RunGroupAttemptCurrentExecution.job_id == source_id)
            .limit(1)
            .with_for_update()
        )
        assert locked is not None
        async with factory.begin() as retry:
            result = await schedule_automatic_run_group_retries(
                retry, now=datetime.now(UTC), limit=10
            )

    assert result == AutomaticRetryBatchResult(0, 0, 0, 0)
    async with factory() as check:
        current_ids = set(
            await check.scalars(sa.select(RunGroupAttemptCurrentExecution.job_id))
        )
        decisions = set(
            await check.scalars(
                sa.select(RunGroupAttemptExecution.automatic_retry_decision)
            )
        )
        assert current_ids == {source_id}
        assert decisions == {None}
        assert (
            await check.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 1
        )


@pytest.mark.parametrize("competing_path", ["manual", "cancel"])
async def test_automatic_retry_defers_to_group_serialized_competing_paths(
    api_app, isolated_engine, competing_path
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            created = await independent_client.post(
                "/run-groups",
                json=_request_with_retry(
                    dataset_id,
                    tasks,
                    key=f"automatic-retry-{competing_path}-lock",
                    max_retries=1,
                    spend_ceiling="1",
                ),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True

    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    async with factory() as competitor:
        group = await competitor.scalar(
            sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
        )
        assert group is not None
        async with factory.begin() as retry:
            result = await asyncio.wait_for(
                schedule_automatic_run_group_retries(
                    retry, now=datetime.now(UTC), limit=10
                ),
                timeout=1,
            )
        assert result == AutomaticRetryBatchResult(0, 0, 0, 0)
        if competing_path == "manual":
            slot = await competitor.scalar(
                sa.select(RunGroupAttemptSlot).where(
                    RunGroupAttemptSlot.group_id == group_id
                )
            )
            assert slot is not None
            await create_run_group_attempt_replacement(
                competitor,
                slot.slot_id,
                principal,
                idempotency_key="competing-manual-retry",
                policy=_retry_policy(1, "1"),
                now=datetime.now(UTC),
            )
            await competitor.commit()
        else:
            await cancel_run_group(competitor, group_id, principal)


async def test_submission_seeds_every_logical_attempt_slot_with_initial_lineage(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="slot-matrix")
    run = request["run"]
    assert isinstance(run, dict)
    run["agents"] = ["nop", "oracle"]
    run["n_attempts"] = 3

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slots = await read_run_group_attempt_slots(
        session,
        group_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    expected_keys = [
        (task.task_id, target_ordinal, sample_ordinal)
        for task in tasks
        for target_ordinal in range(2)
        for sample_ordinal in range(3)
    ]
    assert [
        (slot.task_id, slot.target_ordinal, slot.sample_ordinal) for slot in slots
    ] == expected_keys
    child_jobs = {
        UUID(child["task_id"]): UUID(child["job_id"])
        for child in response.json()["children"]
    }
    assert all(slot.initial_job_id == child_jobs[slot.task_id] for slot in slots)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupSampleOrdinal)
        )
        == 3
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupAttemptSlot)
        )
        == 12
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(RunGroupAttemptInitialJob)
        )
        == 12
    )


async def test_logical_attempt_history_starts_with_one_authoritative_execution(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="initial-authority"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None

    history = await read_run_group_attempt_execution_history(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )

    assert len(history) == 1
    assert history[0].attempt_number == 0
    assert history[0].job_id == UUID(response.json()["children"][0]["job_id"])
    assert history[0].predecessor_job_id is None
    assert history[0].is_current is True


async def test_duplicate_retry_request_reuses_one_replacement_and_advances_authority(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="replacement-lineage",
            max_retries=3,
            spend_ceiling="1.25",
        ),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None
    source_job_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_job_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    with pytest.raises(
        RunGroupRetryPending, match="terminal failure classification is still pending"
    ):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="pending-failure-classification",
            policy=_retry_policy(3, "1.25"),
            now=datetime.now(UTC),
        )
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    now = datetime.now(UTC)
    next_attempt_at = now + timedelta(seconds=10)
    first = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retry-request-1",
        policy=_retry_policy(3, "1.25"),
        now=now,
    )
    replay = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retry-request-1",
        policy=_retry_policy(3, "1.250"),
        now=now + timedelta(minutes=5),
    )
    replacement = await session.get(JobSubmission, first.execution.job_id)
    assert replacement is not None
    assert replacement.kind == "harbor_run"
    assert replacement.max_attempts == source.max_attempts
    assert replacement.retry_of_trial_id is None
    assert replacement.harbor_job_config == _replacement_config(
        source, slot.target_ordinal
    )
    assert first.replayed is False
    assert replay.execution == first.execution
    assert replay.replayed is True
    retry_request = await session.scalar(
        sa.select(RunGroupAttemptRetryRequest).where(
            RunGroupAttemptRetryRequest.replacement_job_id == replacement.job_id
        )
    )
    assert retry_request is not None
    assert retry_request.replacement_attempt_number == 1
    assert retry_request.replacement_job_id == replacement.job_id

    history = await read_run_group_attempt_execution_history(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    assert [(row.attempt_number, row.job_id, row.is_current) for row in history] == [
        (0, source.job_id, False),
        (1, replacement.job_id, True),
    ]
    assert history[1].predecessor_job_id == source.job_id
    assert history[1].reason_code is SystemErrorKind.SANDBOX_STARTUP_LOSS
    assert history[1].next_attempt_at == next_attempt_at


async def test_two_slots_covered_by_one_initial_job_can_each_be_replaced(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="sibling-slot-retries",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
            .limit(2)
        )
    )
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    now = datetime.now(UTC)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    replacements = []
    for ordinal, slot in enumerate(slots):
        if ordinal == 1:
            with pytest.raises(
                RunGroupRefused, match="differs from submitted group authority"
            ):
                await create_run_group_attempt_replacement(
                    session,
                    slot.slot_id,
                    principal,
                    idempotency_key="sibling-slot-policy-drift",
                    policy=_retry_policy(2, "6.00"),
                    now=now,
                )
        result = await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            principal,
            idempotency_key=f"sibling-slot-{ordinal}",
            policy=_retry_policy(2, "5.00"),
            now=now,
        )
        replacements.append(result.execution.job_id)

    assert len(set(replacements)) == 2
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.predecessor_job_id == source.job_id)
        )
        == 2
    )


async def test_partial_slot_retry_preserves_one_stable_task_child(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="partial-slot-retry-child",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    completed = await session.get(
        JobSubmission, UUID(created.json()["children"][1]["job_id"])
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            RunGroupAttemptSlot.task_id == tasks[0].task_id,
        )
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    assert source is not None and completed is not None and slot is not None
    completed.status = RunStatus.SUCCEEDED
    completed.terminal_status = RunStatus.SUCCEEDED
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="partial-slot-retry-child-1",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    await session.commit()

    pending = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert pending.status_code == 200, pending.text
    assert len(pending.json()["children"]) == pending.json()["selected_task_count"] == 2
    task_child = next(
        child
        for child in pending.json()["children"]
        if child["task_id"] == str(tasks[0].task_id)
    )
    assert task_child == {
        "task_id": str(tasks[0].task_id),
        "job_id": str(source_id),
        # Two current executions (the source's other slot and the replacement).
        "current_job_id": None,
        "status": "pending",
        "stage": None,
        "phase": None,
        "error": None,
    }
    assert pending.json()["progress"]["terminal_count"] == 1

    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    await session.commit()

    terminal = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert terminal.status_code == 200, terminal.text
    task_child = next(
        child
        for child in terminal.json()["children"]
        if child["task_id"] == str(tasks[0].task_id)
    )
    assert task_child == {
        "task_id": str(tasks[0].task_id),
        "job_id": str(source_id),
        "current_job_id": None,
        "status": "failed",
        "stage": None,
        "phase": None,
        "error": None,
    }
    assert terminal.json()["progress"]["terminal_count"] == 2


async def test_retry_idempotency_rejects_a_different_stable_intent(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="retry-intent-group",
            max_retries=2,
            spend_ceiling="3.00",
        ),
        headers=as_user(USER),
    )
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
            .limit(2)
        )
    )
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    now = datetime.now(UTC)
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        principal,
        idempotency_key="stable-retry-intent",
        policy=_retry_policy(2, "3.00"),
        now=now,
    )

    with pytest.raises(
        RunGroupRefused, match="idempotency key belongs to another retry intent"
    ):
        await create_run_group_attempt_replacement(
            session,
            slots[1].slot_id,
            principal,
            idempotency_key="stable-retry-intent",
            policy=_retry_policy(2, "3.00"),
            now=now,
        )
    for max_retries, ceiling in ((3, Decimal("3.00")), (2, Decimal("4.00"))):
        with pytest.raises(
            RunGroupRefused, match="differs from submitted group authority"
        ):
            await create_run_group_attempt_replacement(
                session,
                slots[0].slot_id,
                principal,
                idempotency_key="stable-retry-intent",
                policy=AttemptRetryPolicy(max_retries, ceiling),
                now=now,
            )


async def test_retry_refuses_when_the_next_slot_estimate_exceeds_the_spend_ceiling(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="retry-spend-ceiling",
            max_retries=2,
            spend_ceiling="0.50",
        ),
        headers=as_user(USER),
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"])
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert slot is not None and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.estimated_usd = 4.0

    with pytest.raises(RunGroupRefused, match="spend ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="over-budget-retry",
            policy=_retry_policy(2, "0.50"),
            now=datetime.now(UTC),
        )
    session.add(
        Job(
            job_id=source.job_id,
            n_total_trials=4,
            n_completed_trials=0,
            n_errored_trials=4,
            cost_usd=0.25,
            harbor_payload={},
        )
    )
    await session.flush()
    source.estimated_usd = 1.2
    # 194: the launch's own $0.25 is the baseline, not retry spend, so a $0.30
    # slot fits under $0.50 of extra authority and is created.
    await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="within-extra-authority-retry",
        policy=_retry_policy(2, "0.50"),
        now=datetime.now(UTC),
    )
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution).where(
            RunGroupAttemptCurrentExecution.slot_id == slot.slot_id
        )
    )
    assert current is not None and current.job_id != source.job_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    replacement.status = RunStatus.FAILED
    replacement.terminal_status = RunStatus.FAILED
    replacement.failure_stage = "agent"
    replacement.failure_reason = "runner_transport"
    replacement.failure_retryable = True
    replacement.estimated_usd = 0.3
    # Retry spend does count: $0.30 retained + $0.30 next exceeds the $0.50 extra.
    with pytest.raises(RunGroupRefused, match="spend ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="cumulative-over-budget-retry",
            policy=_retry_policy(2, "0.50"),
            now=datetime.now(UTC) + timedelta(seconds=1),
        )


async def test_retry_spend_ceiling_reserves_queued_replacement_commitments(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="queued-retry-commitments")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "1.00",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.estimated_usd = 1.2
    session.add(
        Job(
            job_id=source.job_id,
            n_total_trials=2,
            n_completed_trials=0,
            n_errored_trials=2,
            cost_usd=0.0,
            harbor_payload={},
        )
    )
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    now = datetime.now(UTC)

    first = await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        principal,
        idempotency_key="queued-retry-commitment-1",
        policy=_retry_policy(2, "1.00"),
        now=now,
    )

    assert first.replayed is False
    first_replacement = await session.get(JobSubmission, first.execution.job_id)
    assert first_replacement is not None
    assert first_replacement.status is RunStatus.PENDING
    assert first_replacement.estimated_usd == pytest.approx(0.6)
    with pytest.raises(RunGroupRefused, match="spend ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slots[1].slot_id,
            principal,
            idempotency_key="queued-retry-commitment-2",
            policy=_retry_policy(2, "1.00"),
            now=now,
        )


async def test_retry_lineage_is_owner_scoped_and_admin_readable(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-authorization"),
        headers=as_user(USER),
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"])
        )
    )
    assert slot is not None
    outsider = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
    with pytest.raises(RunGroupNotFound, match="no run-group attempt slot"):
        await read_run_group_attempt_execution_history(session, slot.slot_id, outsider)
    with pytest.raises(RunGroupNotFound, match="no run-group attempt slot"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            outsider,
            idempotency_key="hidden-retry",
            policy=_retry_policy(2, "3.00"),
            now=datetime.now(UTC),
        )
    admin_history = await read_run_group_attempt_execution_history(
        session,
        slot.slot_id,
        Principal(user_id="dev-admin", role=Role.ADMIN),
    )
    assert len(admin_history) == 1


async def test_group_lineage_route_pages_in_logical_coordinate_order(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="public-lineage-page",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert len(slots) == 4 and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement = await create_run_group_attempt_replacement(
        session,
        slots[1].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="public-lineage-replacement",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )

    first_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=3",
        headers=as_user(USER),
    )
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None
    second_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=3&cursor={cursor}",
        headers=as_user(USER),
    )

    assert first_page.status_code == 200, first_page.text
    assert second_page.status_code == 200, second_page.text
    assert first_page.json()["total"] == 5
    assert first_page.json()["limit"] == 3
    assert second_page.json()["total"] == 5
    assert second_page.json()["next_cursor"] is None
    combined = first_page.json()["items"] + second_page.json()["items"]
    assert [
        (
            row["task_ordinal"],
            row["target_ordinal"],
            row["sample_ordinal"],
            row["attempt_number"],
        )
        for row in combined
    ] == [
        (0, 0, 0, 0),
        (0, 0, 1, 0),
        (0, 0, 1, 1),
        (0, 0, 2, 0),
        (0, 0, 3, 0),
    ]
    assert combined[1]["job_id"] == str(source.job_id)
    assert combined[1]["status"] == "failed"
    assert combined[1]["is_current"] is False
    assert combined[2]["job_id"] == str(replacement.execution.job_id)
    assert combined[2]["predecessor_job_id"] == str(source.job_id)
    assert combined[2]["reason_code"] == "sandbox_startup_loss"
    assert combined[2]["is_current"] is True


async def test_group_lineage_projects_server_owned_automatic_retry_state(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="public-lineage-retry-state"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()

    pending = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    assert pending.status_code == 200, pending.text
    assert {item["automatic_retry_state"] for item in pending.json()["items"]} == {
        "pending"
    }

    source.failure_retryable = False
    await session.flush()
    not_applicable = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )
    assert not_applicable.status_code == 200, not_applicable.text
    assert {
        item["automatic_retry_state"] for item in not_applicable.json()["items"]
    } == {"not_applicable"}

    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.flush()
    evaluated = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )
    assert evaluated.status_code == 200, evaluated.text
    assert {item["automatic_retry_state"] for item in evaluated.json()["items"]} == {
        "evaluated"
    }

    source.failure_retryable = True
    await session.flush()
    eligible = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )
    assert eligible.status_code == 200, eligible.text
    assert {item["failure_reason"] for item in eligible.json()["items"]} == {
        "runner_transport"
    }
    assert {item["operator_retry_reason"] for item in eligible.json()["items"]} == {
        "sandbox_startup_loss"
    }


async def test_group_retry_state_projects_bounded_current_slot_counts(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="public-retry-state-summary"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None

    active = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert active.status_code == 200, active.text
    assert _retry_state(active) == {
        "active_count": 4,
        "pending_count": 0,
        "retryable_count": 0,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
    }

    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.flush()
    pending = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(pending) == {
        "active_count": 0,
        "pending_count": 4,
        "retryable_count": 0,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
    }

    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(
            automatic_retry_decision="retry_count_exhausted",
            automatic_retry_evaluated_at=datetime.now(UTC),
        )
    )
    await session.flush()
    retryable = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(retryable) == {
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 4,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
    }

    # 445 reverses 182 here: a failure the registry will not retry is still the
    # operator's to rerun, a model's own failure included; only a cancel is final.
    source.failure_retryable = False
    await session.flush()
    narrowed = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(narrowed) == {
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 4,
        "unavailable_count": 0,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
    }

    source.failure_reason = "agent_execution"
    await session.flush()
    model_failure = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert model_failure.json()["retryable_count"] == 4

    source.cancel_requested_at = datetime.now(UTC)
    await session.flush()
    unavailable = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert _retry_state(unavailable) == {
        "active_count": 0,
        "pending_count": 0,
        "retryable_count": 0,
        "unavailable_count": 4,
        "recoverable_count": 0,
        "retryable_estimated_usd": Decimal(0),
    }
    hidden = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user("dev-reviewer")
    )
    assert hidden.status_code == 404


async def test_group_lineage_cursor_ignores_an_earlier_intervening_retry(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="public-lineage-stable-cursor",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert len(slots) == 4 and source is not None

    first_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=2",
        headers=as_user(USER),
    )
    assert first_page.status_code == 200, first_page.text
    original_first_ids = [row["slot_id"] for row in first_page.json()["items"]]
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None

    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="earlier-intervening-replacement",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )

    second_page = await client.get(
        f"/run-groups/{group_id}/lineage?limit=2&cursor={cursor}",
        headers=as_user(USER),
    )
    assert second_page.status_code == 200, second_page.text
    traversed_ids = original_first_ids + [
        row["slot_id"] for row in second_page.json()["items"]
    ]
    assert traversed_ids == [str(slot.slot_id) for slot in slots]


async def test_group_lineage_route_is_owner_scoped_and_admin_readable(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="public-lineage-authorization"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]

    outsider = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user("dev-reviewer")
    )
    admin = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user("dev-admin")
    )

    assert outsider.status_code == 404
    assert admin.status_code == 200, admin.text
    assert admin.json()["total"] == 4


async def test_concurrent_retry_replay_creates_one_physical_replacement(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            created = await independent_client.post(
                "/run-groups",
                json=_request_with_retry(
                    dataset_id,
                    tasks,
                    key="concurrent-retry-group",
                    max_retries=2,
                    spend_ceiling="3.00",
                ),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    group_id = UUID(created.json()["group_id"])
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        slot = await seed.scalar(
            sa.select(RunGroupAttemptSlot).where(
                RunGroupAttemptSlot.group_id == group_id
            )
        )
        assert source is not None and slot is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
        slot_id = slot.slot_id

    now = datetime.now(UTC)

    async def create():
        async with factory.begin() as db:
            return await create_run_group_attempt_replacement(
                db,
                slot_id,
                Principal(user_id=USER, role=Role.CONTRIBUTOR),
                idempotency_key="same-concurrent-retry",
                policy=_retry_policy(2, "3.00"),
                now=now,
            )

    first, second = await asyncio.gather(create(), create())

    assert first.execution.job_id == second.execution.job_id
    assert {first.replayed, second.replayed} == {False, True}
    async with factory() as check:
        assert (
            await check.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroupAttemptExecution)
                .where(RunGroupAttemptExecution.predecessor_job_id == source_id)
            )
            == 1
        )
    first_replacement_id = first.execution.job_id
    async with factory.begin() as seed:
        replacement = await seed.get(JobSubmission, first_replacement_id)
        assert replacement is not None
        replacement.status = RunStatus.FAILED
        replacement.terminal_status = RunStatus.FAILED
        replacement.failure_stage = "agent"
        replacement.failure_reason = "runner_transport"
        replacement.failure_retryable = True

    async def create_with_key(key: str):
        async with factory.begin() as db:
            return await create_run_group_attempt_replacement(
                db,
                slot_id,
                Principal(user_id=USER, role=Role.CONTRIBUTOR),
                idempotency_key=key,
                policy=_retry_policy(2, "3.00"),
                now=now,
            )

    raced = await asyncio.gather(
        create_with_key("different-concurrent-retry-a"),
        create_with_key("different-concurrent-retry-b"),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, RunGroupRefused) for outcome in raced) == 1
    assert sum(not isinstance(outcome, Exception) for outcome in raced) == 1
    async with factory() as check:
        assert (
            await check.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroupAttemptExecution)
                .where(
                    RunGroupAttemptExecution.predecessor_job_id == first_replacement_id
                )
            )
            == 1
        )


async def test_replacement_uses_retained_failure_evidence_and_full_frozen_identity(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="replacement-config",
            max_retries=2,
            spend_ceiling="2.00",
        ),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "agent_execution"
    source.failure_retryable = True
    credential = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="frozen route",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-or-test",
    )
    session.add(credential)
    await session.flush()
    source.credential_source = CredentialSource.BYO_API_KEY
    source.estimated_usd = 1.0
    source.credentials.append(
        JobCredential(role=CredentialRole.AGENT, credential_id=credential.credential_id)
    )
    source.model_route = _model_route(credential.credential_id, model="model-a")
    source.sandbox_images.append(
        JobSandboxImage(reference="env:latest", registry_reference="env@sha256:abc")
    )
    now = datetime.now(UTC)
    with pytest.raises(RunGroupRefused, match="no retained retryable system failure"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="unclassified-agent-failure",
            policy=_retry_policy(2, "2.00"),
            now=now,
        )
    source.failure_reason = "runner_transport"
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retry-config-2",
        policy=_retry_policy(2, "2.00"),
        now=now,
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    assert replacement.kind == "harbor_run"
    assert replacement.max_attempts == source.max_attempts
    assert replacement.retry_of_job_id is None
    assert replacement.retry_of_trial_id is None
    assert replacement.credential_source is CredentialSource.BYO_API_KEY
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.AGENT, credential.credential_id)
    ]
    assert replacement.model_route is not None
    assert replacement.estimated_usd == 0.25
    assert replacement.model_route.total_estimated_usd == Decimal("0.25")
    assert [row.provider_model_id for row in replacement.model_route.targets] == [
        "model-a"
    ]
    assert [
        (row.reference, row.registry_reference) for row in replacement.sandbox_images
    ] == [("env:latest", "env@sha256:abc")]


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("retrying_user", [USER, "dev-admin"])
async def test_a_model_route_retry_keeps_the_original_agent_credential(
    client, session, users, revoked, retrying_user
) -> None:
    """Owner and admin retries preserve bindings or refuse before allocation."""
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="model-route-credential-substitution",
            max_retries=1,
            spend_ceiling="2.00",
        ),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    stale = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="frozen route (old)",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-or-old",
        revoked_at=datetime.now(UTC) if revoked else None,
    )
    fresh = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="frozen route",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-or-fresh",
        is_default=True,
    )
    session.add_all([stale, fresh])
    await session.flush()
    source.credential_source = CredentialSource.BYO_API_KEY
    source.estimated_usd = 1.0
    source.credentials.append(
        JobCredential(role=CredentialRole.AGENT, credential_id=stale.credential_id)
    )
    source.model_route = _model_route(stale.credential_id, model="model-a")
    now = datetime.now(UTC)
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )
    principal = Principal(
        user_id=retrying_user,
        role=Role.ADMIN if retrying_user == "dev-admin" else Role.CONTRIBUTOR,
    )
    if revoked:
        with pytest.raises(
            RunGroupRefused, match="retry requires the original credential"
        ):
            await create_run_group_attempt_replacement(
                session,
                slot.slot_id,
                principal,
                idempotency_key="retry-preserves-route-credential",
                policy=_retry_policy(1, "2.00"),
                now=now,
            )
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == jobs_before
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupAttemptRetryRequest)
            )
            == 0
        )
        assert source.model_route.credential_id == stale.credential_id
        return
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="retry-preserves-route-credential",
        policy=_retry_policy(1, "2.00"),
        now=now,
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.AGENT, stale.credential_id)
    ]
    assert replacement.model_route is not None
    assert replacement.model_route.credential_id == stale.credential_id


async def test_replacing_a_replacement_preserves_the_same_nonzero_target_slot(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="replacement-chain")
    run = request["run"]
    assert isinstance(run, dict)
    run["agents"] = ["nop", "oracle"]
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "4.00",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == group_id,
            RunGroupAttemptSlot.target_ordinal == 1,
            RunGroupAttemptSlot.sample_ordinal == 0,
        )
    )
    assert slot is not None
    initial = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert initial is not None
    initial.status = RunStatus.FAILED
    initial.terminal_status = RunStatus.FAILED
    initial.failure_stage = "agent"
    initial.failure_reason = "prelaunch_cleanup"
    initial.failure_retryable = True
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    first_now = datetime.now(UTC)
    first = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="replacement-chain-1",
        policy=_retry_policy(2, "4.00"),
        now=first_now,
    )
    first_replacement = await session.get(JobSubmission, first.execution.job_id)
    assert first_replacement is not None
    first_replacement.status = RunStatus.FAILED
    first_replacement.terminal_status = RunStatus.FAILED
    first_replacement.failure_stage = "agent"
    first_replacement.failure_reason = "prelaunch_cleanup"
    first_replacement.failure_retryable = True

    second_now = datetime.now(UTC)
    with pytest.raises(RunGroupRefused, match="differs from submitted group authority"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            principal,
            idempotency_key="replacement-chain-policy-change",
            policy=_retry_policy(3, "4.00"),
            now=second_now,
        )
    second = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="replacement-chain-2",
        policy=_retry_policy(2, "4.00"),
        now=second_now,
    )
    second_replacement = await session.get(JobSubmission, second.execution.job_id)
    assert second_replacement is not None
    stale_replay = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="replacement-chain-1",
        policy=_retry_policy(2, "4.00"),
        now=first_now + timedelta(minutes=1),
    )
    second_replacement.status = RunStatus.FAILED
    second_replacement.terminal_status = RunStatus.FAILED
    second_replacement.failure_stage = "agent"
    second_replacement.failure_reason = "prelaunch_cleanup"
    second_replacement.failure_retryable = True
    with pytest.raises(RunGroupRefused, match="retry count ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            principal,
            idempotency_key="replacement-chain-exhausted",
            policy=_retry_policy(2, "4.00"),
            now=datetime.now(UTC),
        )
    history = await read_run_group_attempt_execution_history(
        session, slot.slot_id, principal
    )

    assert first.execution.is_current is True
    assert stale_replay.execution.is_current is False
    assert [(row.attempt_number, row.job_id, row.is_current) for row in history] == [
        (0, initial.job_id, False),
        (1, first_replacement.job_id, False),
        (2, second_replacement.job_id, True),
    ]
    assert history[2].predecessor_job_id == first_replacement.job_id


async def test_replacement_lineage_constraints_reject_authority_corruption(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="replacement-integrity",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    group_id = UUID(created.json()["group_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
            .limit(2)
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert len(slots) == 2 and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement = await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="replacement-integrity-first",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                RunGroupAttemptExecution(
                    slot_id=slots[1].slot_id,
                    attempt_number=1,
                    group_id=group_id,
                    task_id=slots[1].task_id,
                    job_id=replacement.execution.job_id,
                    predecessor_attempt_number=0,
                    predecessor_job_id=source.job_id,
                    reason_code=SystemErrorKind.SANDBOX_STARTUP_LOSS,
                    next_attempt_at=datetime.now(UTC),
                )
            )
            await session.flush()

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.slot_id == slots[1].slot_id)
                .values(attempt_number=99, job_id=replacement.execution.job_id)
            )

    corrupt_job = JobSubmission(
        submitted_by=USER,
        task_id=slots[0].task_id,
        status=RunStatus.PENDING,
        harbor_job_config={"agents": ["nop"], "n_attempts": 1},
    )
    session.add(corrupt_job)
    await session.flush()
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                RunGroupAttemptExecution(
                    slot_id=slots[0].slot_id,
                    attempt_number=2,
                    group_id=group_id,
                    task_id=slots[0].task_id,
                    job_id=corrupt_job.job_id,
                    predecessor_attempt_number=1,
                    predecessor_job_id=corrupt_job.job_id,
                    reason_code=SystemErrorKind.SANDBOX_STARTUP_LOSS,
                    next_attempt_at=datetime.now(UTC),
                )
            )
            await session.flush()


async def test_slot_rejects_sample_ordinal_equal_to_group_attempt_count(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="sample-domain-bound"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                RunGroupAttemptSlot(
                    slot_id=uuid4(),
                    group_id=group_id,
                    task_id=tasks[0].task_id,
                    target_ordinal=0,
                    sample_ordinal=4,
                )
            )
            await session.flush()


async def test_initial_job_association_rejects_foreign_task_and_group_jobs(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="initial-job-binding"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            RunGroupAttemptSlot.task_id == tasks[0].task_id,
        )
        .limit(1)
    )
    foreign_job_id = await session.scalar(
        sa.select(RunGroupJob.job_id).where(
            RunGroupJob.group_id == group_id,
            RunGroupJob.task_id == tasks[1].task_id,
        )
    )
    assert slot is not None
    assert foreign_job_id is not None

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(RunGroupAttemptInitialJob)
                .where(RunGroupAttemptInitialJob.slot_id == slot.slot_id)
                .values(job_id=foreign_job_id)
            )

    retained = await session.get(RunGroupAttemptInitialJob, slot.slot_id)
    assert retained is not None
    assert retained.job_id != foreign_job_id

    other = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="initial-job-other-group"),
        headers=as_user(USER),
    )
    assert other.status_code == 202, other.text
    other_job_id = UUID(other.json()["children"][0]["job_id"])
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(RunGroupAttemptInitialJob)
                .where(RunGroupAttemptInitialJob.slot_id == slot.slot_id)
                .values(job_id=other_job_id)
            )


async def test_grouped_child_agent_retry_is_refused_without_a_replacement(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="grouped-agent-retry"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "run-group child retries are not supported; submit a new run group instead"
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source_id)
        )
        == 0
    )


async def test_grouped_replacement_cannot_escape_through_standalone_retry(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="grouped-replacement-agent-retry",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"])
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert slot is not None and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="grouped-replacement",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    replacement.status = RunStatus.FAILED
    replacement.terminal_status = RunStatus.FAILED
    replacement.failure_stage = "agent"
    replacement.failure_reason = "runner_transport"
    replacement.failure_retryable = True
    replacement.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{replacement.job_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "run-group child retries are not supported; submit a new run group instead"
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == replacement.job_id)
        )
        == 0
    )


async def test_a_failed_attempt_counts_as_failed_not_void_or_scored(
    client, session, users
) -> None:
    """166: an agent that never reached a model has errored rewards and the
    platform's `failed` classification; the group must not call it scored or void."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="failed-attempt-group")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    job_id = UUID(created.json()["children"][0]["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = RunStatus.SUCCEEDED
    job.terminal_status = RunStatus.SUCCEEDED
    job.finished_at = datetime(2026, 9, 3, 17, 39, tzinfo=UTC)
    session.add(
        Job(
            job_id=job_id,
            n_total_trials=1,
            n_completed_trials=1,
            started_at=datetime(2026, 9, 3, 17, 32, tzinfo=UTC),
            finished_at=datetime(2026, 9, 3, 17, 39, tzinfo=UTC),
            harbor_payload={},
        )
    )
    trial = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000166"),
        job_id=job_id,
        trial_name="no-model-calls",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="goose",
        model_name="openrouter/x:free",
        model_provider="openai",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        n_input_tokens=0,
        n_output_tokens=0,
        harbor_payload={
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_no_model_calls",
                "message": "Network error: could not connect",
                "retryable": True,
            },
        },
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="agent_no_model_calls",
            attempts=None,
            kind="agent_failed",
        )
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["attempts"] == {
        "complete_count": 1,
        "scored_count": 0,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 1,
        "no_answer_count": 0,
        "total_count": 1,
    }

    read = await client.get(f"/trials/{trial.trial_id}", headers=as_user(USER))
    assert read.status_code == 200, read.text
    assert read.json()["attempt_outcome"] == "failed"
    assert read.json()["attempt_failure"]["code"] == "agent_no_model_calls"
    assert read.json()["reward"] is None


async def test_replacement_is_current_slot_execution_but_task_child_identity_is_stable(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="replacement-group-authority")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "5.00",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(RunGroupAttemptSlot.group_id == group_id)
    )
    source = await session.get(JobSubmission, source_id)
    assert slot is not None and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime(2026, 8, 31, 12, 1, tzinfo=UTC)
    session.add(
        Job(
            job_id=source_id,
            n_total_trials=1,
            n_completed_trials=1,
            cost_usd=0.25,
            started_at=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
            finished_at=datetime(2026, 8, 31, 12, 1, tzinfo=UTC),
            harbor_payload={
                "stats": {
                    "evals": {"source": {"metrics": [{"reward": 0.0}], "pass_at_k": {}}}
                }
            },
        )
    )
    source_trial = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000061"),
        job_id=source_id,
        trial_name="source-lineage",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        model_name=None,
        model_provider=None,
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(source_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=source_trial.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="runner lost",
            attempts=1,
            kind="runner_error",
        )
    )
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="replacement-group-authority-1",
        policy=_retry_policy(2, "5.00"),
        now=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
    )
    replacement_id = replacement_result.execution.job_id
    replacement = await session.get(JobSubmission, replacement_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    replacement.finished_at = datetime(2026, 8, 31, 12, 4, tzinfo=UTC)
    session.add(
        Job(
            job_id=replacement_id,
            n_total_trials=1,
            n_completed_trials=1,
            cost_usd=0.5,
            started_at=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
            finished_at=datetime(2026, 8, 31, 12, 4, tzinfo=UTC),
            harbor_payload={
                "stats": {
                    "evals": {
                        "replacement": {
                            "metrics": [{"reward": 1.0}],
                            "pass_at_k": {"1": 1.0},
                        }
                    }
                }
            },
        )
    )
    replacement_trial = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000062"),
        job_id=replacement_id,
        trial_name="replacement-lineage",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        model_name=None,
        model_provider=None,
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(replacement_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=replacement_trial.trial_id,
            dimension="reward",
            value=1.0,
            status="scored",
        )
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert detail.status_code == 200, detail.text
    assert detail.json()["children"] == [
        {
            "task_id": str(tasks[0].task_id),
            "job_id": str(source_id),
            "current_job_id": str(replacement_id),
            "status": "succeeded",
            "stage": None,
            "phase": None,
            "error": None,
        }
    ]
    assert detail.json()["progress"] == {
        "queued_count": 0,
        "running_count": 0,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 0,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 1,
        "succeeded_count": 1,
        "failed_count": 0,
        "cancelled_count": 0,
    }
    assert detail.json()["attempts"] == {
        "complete_count": 1,
        "scored_count": 1,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 0,
        "no_answer_count": 0,
        "total_count": 1,
    }
    assert detail.json()["cost_usd"] == 0.75
    assert detail.json()["elapsed_seconds"] == 240.0
    assert {row["job_id"] for row in detail.json()["harbor_aggregates"]} == {
        str(replacement_id)
    }

    replacement.status = RunStatus.PENDING
    replacement.terminal_status = None
    await session.commit()
    grouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    ungrouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )
    active = await client.get(
        "/jobs/active", params={"task_id": str(tasks[0].task_id)}, headers=as_user(USER)
    )
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )

    assert grouped.status_code == 200, grouped.text
    assert {row["job_id"] for row in grouped.json()["items"]} == {
        str(source_id),
        str(replacement_id),
    }
    assert ungrouped.status_code == 200, ungrouped.text
    assert ungrouped.json()["items"] == []
    assert active.status_code == 404, active.text
    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(replacement)
    assert replacement.cancel_requested_at is not None


async def test_partially_replaced_source_is_excluded_from_metric_authority(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="partial-metric-authority")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "1",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    source = await session.get(JobSubmission, source_id)
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    session.add(
        Job(
            job_id=source_id,
            harbor_payload={
                "stats": {"evals": {"source": {"metrics": [{"reward": 0.5}]}}}
            },
        )
    )
    source_trial = Trial(
        trial_id=uuid4(),
        job_id=source_id,
        trial_name="ambiguous-source-trial",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(source_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=source_trial.trial_id,
            dimension="reward",
            value=0.5,
            status="scored",
        )
    )
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="partial-metric-replacement",
        policy=_retry_policy(1, "1"),
        now=datetime.now(UTC),
    )
    replacement_id = replacement_result.execution.job_id
    replacement = await session.get(JobSubmission, replacement_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(
        Job(
            job_id=replacement_id,
            harbor_payload={
                "stats": {"evals": {"replacement": {"metrics": [{"reward": 1.0}]}}}
            },
        )
    )
    replacement_trial = Trial(
        trial_id=uuid4(),
        job_id=replacement_id,
        trial_name="replacement-trial",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(replacement_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=replacement_trial.trial_id,
            dimension="reward",
            value=1.0,
            status="scored",
        )
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert detail.status_code == 200, detail.text
    assert detail.json()["attempts"] == {
        "complete_count": 1,
        "scored_count": 1,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 0,
        "no_answer_count": 0,
        "total_count": 2,
    }
    assert {row["job_id"] for row in detail.json()["harbor_aggregates"]} == {
        str(replacement_id)
    }


async def test_dataset_run_groups_are_owner_scoped_newest_first_and_paginated(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    first = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="first-group"),
        headers=as_user(USER),
    )
    second = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:1], key="second-group"),
        headers=as_user(USER),
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    first_row = await session.get(RunGroup, UUID(first.json()["group_id"]))
    second_row = await session.get(RunGroup, UUID(second.json()["group_id"]))
    assert first_row is not None
    assert second_row is not None
    first_row.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    first_row.total_task_count = None
    second_row.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    await session.commit()

    first_page = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id), "limit": 1},
        headers=as_user(USER),
    )
    next_page = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id), "limit": 1, "offset": 1},
        headers=as_user(USER),
    )
    hidden = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user("dev-reviewer"),
    )

    assert first_page.status_code == 200, first_page.text
    assert first_page.json()["total"] == 2
    assert first_page.json()["limit"] == 1
    assert first_page.json()["offset"] == 0
    assert first_page.json()["items"][0]["group_id"] == second.json()["group_id"]
    assert first_page.json()["items"][0]["selected_task_count"] == 1
    assert first_page.json()["items"][0]["total_task_count"] == 2
    assert next_page.status_code == 200, next_page.text
    assert next_page.json()["total"] == 2
    assert next_page.json()["limit"] == 1
    assert next_page.json()["offset"] == 1
    assert next_page.json()["items"][0]["group_id"] == first.json()["group_id"]
    assert next_page.json()["items"][0]["selected_task_count"] == 2
    assert next_page.json()["items"][0]["total_task_count"] is None
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["items"] == []
    assert hidden.json()["total"] == 0


async def test_run_group_reports_exact_child_and_job_progress(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="mixed-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id, status_ in zip(
        child_ids,
        (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.SUCCEEDED),
        strict=True,
    ):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = status_
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["targets"] == [
        {
            "harness": "nop",
            "model_name": None,
            "harness_version": None,
            "reasoning_effort": None,
            "model_provider": None,
            "credential_source": None,
            "judge": None,
        }
    ]
    assert response.json()["environment"] == "docker"
    assert [child["status"] for child in response.json()["children"]] == [
        "pending",
        "running",
        "succeeded",
    ]
    assert response.json()["progress"] == {
        "queued_count": 1,
        "running_count": 1,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 1,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 1,
        "succeeded_count": 1,
        "failed_count": 0,
        "cancelled_count": 0,
    }


async def test_a_provisioning_gcpbatch_child_reports_acquiring_capacity_not_running(
    client, session, users
) -> None:
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="stage-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id, state in zip(child_ids, ("SCHEDULED", "RUNNING"), strict=True):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = RunStatus.RUNNING
        job.environment = "gcpbatch"
        job.external_ref = GcpBatchHandle(
            job_id=job_id,
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name=f"ge-{job_id}-agent", state=state),
        ).model_dump_json()
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert [
        (child["status"], child["stage"]) for child in response.json()["children"]
    ] == [("running", "acquiring_capacity"), ("running", "running")]
    progress = response.json()["progress"]
    assert progress["running_count"] == 2
    assert progress["acquiring_capacity_count"] == 1
    assert progress["booting_count"] == 0
    assert progress["placing_count"] == 0
    assert progress["grading_count"] == 0


async def test_progress_reports_agent_and_grader_stages_separately(
    client, session, users
) -> None:
    """428: the ticket 428 scenario -- agent VMs finished and reached
    running, while sibling trials' grader VMs are now placing, booting, and
    quota-paced. The old pooled stage counts would read as the group
    'looping' back through placing/booting; the phase-tagged counts must
    show the agent and grader VMs' progress apart."""
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    dataset_id, tasks = await _benchmark(session, count=4)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="phase-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]

    def agent_running(job_id: UUID) -> str:
        return GcpBatchHandle(
            job_id=job_id,
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name=f"ge-{job_id}-agent", state="RUNNING"),
        ).model_dump_json()

    def grader_phase(
        job_id: UUID,
        *,
        state: str | None,
        quota_held: bool = False,
        capacity_acquired: bool = False,
    ) -> str:
        from ge_core.gcp_batch.manifest import BatchPhase

        return GcpBatchHandle(
            job_id=job_id,
            project="p",
            region="us-east1",
            bucket="b",
            phase=BatchPhase.GRADER,
            agent=PhaseRecord(job_name=f"ge-{job_id}-agent", state="RUNNING"),
            grader=PhaseRecord(
                job_name=f"ge-{job_id}-grader" if state is not None else None,
                state=state,
                quota_held_at=(
                    datetime(2026, 9, 17, tzinfo=UTC) if quota_held else None
                ),
                capacity_acquired_at=(
                    datetime(2026, 9, 17, tzinfo=UTC) if capacity_acquired else None
                ),
            ),
        ).model_dump_json()

    refs = [
        agent_running(child_ids[0]),
        grader_phase(child_ids[1], state=None, quota_held=True),
        grader_phase(child_ids[2], state="QUEUED", capacity_acquired=True),
        grader_phase(child_ids[3], state="RUNNING"),
    ]
    for job_id, ref in zip(child_ids, refs, strict=True):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = RunStatus.RUNNING
        job.environment = "gcpbatch"
        job.external_ref = ref
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert [
        (child["phase"], child["stage"]) for child in response.json()["children"]
    ] == [
        ("agent", "running"),
        ("grader", "acquiring_capacity"),
        ("grader", "booting"),
        ("grader", "grading"),
    ]
    progress = response.json()["progress"]
    assert progress["running_count"] == 4
    assert progress["agent_running_count"] == 1
    assert progress["agent_placing_count"] == 0
    assert progress["grader_acquiring_capacity_count"] == 1
    assert progress["grader_booting_count"] == 1
    assert progress["grading_count"] == 1
    assert progress["grader_running_count"] == 1
    # The pooled fields still report the total across both VMs (backward
    # compatible for any reader that only wants a coarse count).
    assert progress["acquiring_capacity_count"] == 1
    assert progress["booting_count"] == 1


async def test_phase_counts_include_every_current_execution_of_a_task(
    client, session, users, monkeypatch
) -> None:
    """Codex (PR 435): one task's agent and grader executions are both counted."""
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import BatchPhase

    dataset_id, tasks = await _benchmark(session, count=1)

    async def resolve(selection, *, tasks, **kwargs):
        return [
            (
                "awsbatch",
                {"resources": {"vcpus": 4, "memory_mib": 8192, "disk_gib": 100}},
            )
        ] * len(tasks)

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    body = _request(dataset_id, tasks, key="phase-per-execution")
    body["run"].update(
        sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=1
    )
    created = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == group_id)
            .order_by(JobSubmission.job_id)
        )
    )
    assert len(jobs) == 2
    agent_job, grader_job = jobs
    for job in jobs:
        job.status = RunStatus.RUNNING
        job.environment = "gcpbatch"
    agent_job.external_ref = GcpBatchHandle(
        job_id=agent_job.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(job_name="ge-agent", state="RUNNING"),
    ).model_dump_json()
    grader_job.external_ref = GcpBatchHandle(
        job_id=grader_job.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(job_name="ge-agent-2", state="SUCCEEDED"),
        grader=PhaseRecord(
            job_name="ge-grader",
            state="QUEUED",
            capacity_acquired_at=datetime(2026, 9, 17, tzinfo=UTC),
        ),
    ).model_dump_json()
    await session.commit()

    response = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert response.status_code == 200, response.text
    progress = response.json()["progress"]
    assert progress["running_count"] == 1
    assert progress["agent_running_count"] == 1
    assert progress["grader_booting_count"] == 1
    assert progress["grader_running_count"] == 0


async def test_run_group_retains_originating_failure_on_child_and_group(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retained-root-error"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    failed = await session.get(JobSubmission, child_ids[0])
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.last_error = (
        "harbor exited 1: Docker daemon is not running. "
        "Please start Docker and try again."
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["root_error"] == failed.last_error
    assert detail["children"][0]["error"] == failed.last_error
    assert detail["children"][1]["error"] is None


async def test_run_group_serializes_quota_paced_from_its_placement_decision(
    client, session, users
) -> None:
    """180: a group whose placement decision is wave-paced serializes it with a
    console link; a group with no decision, or a full-fit one, serializes null."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="quota-paced-serialize"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])

    unpaced = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert unpaced.status_code == 200, unpaced.text
    assert unpaced.json()["quota_paced"] is None

    group = await session.get(RunGroup, group_id)
    assert group is not None
    group.sandbox_project_id = "ge-prod-123"
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-east1",
            zone="us-east1-b",
            machine_type="n2-standard-4",
            quota_paced_metric="CPUS_ALL_REGIONS",
            quota_paced_headroom=32.0,
            quota_paced_limit=32.0,
            quota_paced_wave_size=8,
            quota_paced_group_size=50,
        )
    )
    await session.commit()

    paced = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert paced.status_code == 200, paced.text
    quota_paced = paced.json()["quota_paced"]
    assert quota_paced is not None
    assert quota_paced["metric"] == "CPUS_ALL_REGIONS"
    assert quota_paced["headroom"] == 32.0
    assert quota_paced["limit"] == 32.0
    assert quota_paced["wave_size"] == 8
    assert quota_paced["group_size"] == 50
    assert quota_paced["quota_console_url"] == (
        "https://console.cloud.google.com/iam-admin/quotas"
        "?project=ge-prod-123&metric=compute.googleapis.com%2FCPUS_ALL_REGIONS"
    )

    # A full fit (no metric) never needs a console link.
    decision = await session.get(RunGroupPlacementDecision, group_id)
    assert decision is not None
    decision.quota_paced_metric = None
    decision.quota_paced_headroom = 0.0
    decision.quota_paced_limit = 0.0
    decision.quota_paced_wave_size = 0
    decision.quota_paced_group_size = 50
    await session.commit()
    waiting = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert waiting.status_code == 200, waiting.text
    assert waiting.json()["quota_paced"]["quota_console_url"] is None


async def test_run_group_serializes_a_stockout_for_its_decided_region(
    client, session, users
) -> None:
    """2026-09-28: the live decision (us-central1, n2, SSD-paced) with n2 stock-outs
    in all four zones reports them, not a quota to raise; other marks are ignored."""
    from ge_worker import store

    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="stockout-serialize"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=2,
            region="us-central1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
            quota_paced_metric="SSD_TOTAL_GB",
            quota_paced_headroom=500.0,
            quota_paced_limit=500.0,
            quota_paced_wave_size=10,
            quota_paced_group_size=17,
        )
    )
    marks = [
        *((f"us-central1-{z}", "n2-standard-4") for z in ("a", "b", "c", "f")),
        ("us-central1-a", "c2d-standard-4"),  # another shape
        ("us-east1-b", "n2-standard-4"),  # another region
    ]
    for zone, machine_type in marks:
        await store.record_zone_stockout(
            session,
            zone=zone,
            machine_type=machine_type,
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
            job_id=None,
        )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    stockout = detail.json()["stockout"]
    assert stockout is not None
    assert (stockout["machine_type"], stockout["region"]) == (
        "n2-standard-4",
        "us-central1",
    )
    assert stockout["zones"] == [
        "us-central1-a",
        "us-central1-b",
        "us-central1-c",
        "us-central1-f",
    ]
    assert stockout["last_seen_at"] is not None
    assert detail.json()["quota_paced"]["metric"] == "SSD_TOTAL_GB"


async def test_an_unknown_metric_never_links_to_the_console(
    client, session, users
) -> None:
    """fobcR: `UNKNOWN` names an inconclusive sweep, not a real GCP quota —
    linking it to the console quota page would 404."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="quota-paced-unknown-metric"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])

    group = await session.get(RunGroup, group_id)
    assert group is not None
    group.sandbox_project_id = "ge-prod-123"
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-east1",
            zone="us-east1-b",
            machine_type="n2-standard-4",
            quota_paced_metric="UNKNOWN",
            quota_paced_headroom=0.0,
            quota_paced_limit=0.0,
            quota_paced_wave_size=0,
            quota_paced_group_size=50,
        )
    )
    await session.commit()

    response = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert response.status_code == 200, response.text
    quota_paced = response.json()["quota_paced"]
    assert quota_paced is not None
    assert quota_paced["metric"] == "UNKNOWN"
    assert quota_paced["quota_console_url"] is None


async def test_lane_fail_fast_cancels_only_queued_current_group_siblings(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="lane-fail-fast"),
        headers=as_user(USER),
    )
    independent = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:1], key="independent-model-failure"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    assert independent.status_code == 202, independent.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    source = await session.get(JobSubmission, child_ids[0])
    running = await session.get(JobSubmission, child_ids[1])
    assert source is not None and running is not None
    source.status = RunStatus.FAILED
    running.status = RunStatus.RUNNING
    root_reason = (
        "harbor exited 1: Docker daemon is not running. "
        "Please start Docker and try again."
    )
    source.last_error = root_reason
    await session.flush()

    outcome = await run_groups_service.fail_fast_queued_run_group_siblings(
        session, source_job=source, root_reason=root_reason
    )
    await session.commit()

    assert outcome is not None
    assert outcome.group_id == UUID(created.json()["group_id"])
    assert outcome.cancelled_job_ids == (child_ids[2],)
    await session.refresh(running)
    queued = await session.get(JobSubmission, child_ids[2])
    independent_job_id = UUID(independent.json()["children"][0]["job_id"])
    independent_job = await session.get(JobSubmission, independent_job_id)
    assert queued is not None and independent_job is not None
    assert running.status is RunStatus.RUNNING
    assert queued.status is RunStatus.CANCELLED
    assert queued.last_error == root_reason
    assert queued.finished_at is not None
    assert independent_job.status is RunStatus.PENDING


async def test_run_group_detail_reports_retained_evidence_without_deriving_scores(
    client, session, users, engine
) -> None:
    dataset_id, tasks = await _benchmark(session, count=5)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="retained-detail"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    statuses = (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.FAILED)
    for job_id, status_ in zip(child_ids, statuses, strict=True):
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = status_

    retained = Job(
        job_id=child_ids[-1],
        n_total_trials=4,
        n_completed_trials=4,
        n_errored_trials=1,
        n_running_trials=0,
        n_pending_trials=0,
        n_cancelled_trials=0,
        cost_usd=1.25,
        started_at=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        finished_at=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
        harbor_payload={
            "stats": {
                "evals": {
                    "nop__ticket-154/benchmark": {
                        "n_trials": 2,
                        "n_errors": 1,
                        "metrics": [{"reward": 0.375, "accuracy": 0.5}],
                        "pass_at_k": {"1": 0.625, "4": 0.875},
                    }
                }
            }
        },
    )
    session.add_all(
        [
            Job(
                job_id=child_ids[1],
                n_total_trials=4,
                n_completed_trials=1,
                n_errored_trials=1,
                harbor_payload={"stats": {"evals": {}}},
            ),
            retained,
        ]
    )
    for ordinal, rewards, exception_type in (
        (0, {"reward": 1.0}, None),
        (1, {"reward": 0.0}, None),
        (2, {}, "VerifierError"),
        (3, {}, None),
    ):
        trial = Trial(
            trial_id=UUID(f"00000000-0000-4000-8000-{ordinal + 1:012d}"),
            job_id=child_ids[-1],
            trial_name=f"retained-{ordinal}",
            task_id=tasks[2].task_id,
            task_name=tasks[2].name,
            task_digest=tasks[2].digest,
            agent_name="nop",
            model_name=None,
            model_provider=None,
            exception_type=exception_type,
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        session.add(trial)
        await session.flush()
        session.add_all(
            TrialReward(
                trial_id=trial.trial_id,
                dimension=dimension,
                value=value,
                status="scored",
            )
            for dimension, value in rewards.items()
        )
    grader_void = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000005"),
        job_id=child_ids[1],
        trial_name="retained-grader-void",
        task_id=tasks[1].task_id,
        task_name=tasks[1].name,
        task_digest=tasks[1].digest,
        agent_name="nop",
        model_name=None,
        model_provider=None,
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(grader_void)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=grader_void.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="judge unavailable",
            attempts=1,
            kind="provider_error",
        )
    )
    await session.commit()

    statements: list[str] = []

    def capture_sql(
        _connection, _cursor, statement, _parameters, _context, _executemany
    ) -> None:
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture_sql)
    try:
        response = await client.get(
            f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture_sql)

    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["selected_task_count"] == 3
    assert detail["total_task_count"] == 5
    assert detail["planned_trial_count"] == 12
    assert detail["progress"] == {
        "queued_count": 1,
        "running_count": 1,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 1,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 1,
        "succeeded_count": 0,
        "failed_count": 1,
        "cancelled_count": 0,
    }
    assert detail["attempts"] == {
        "complete_count": 5,
        "scored_count": 2,
        "void_count": 2,
        "unscored_count": 1,
        "failed_count": 0,
        "no_answer_count": 0,
        "total_count": 12,
    }
    assert detail["elapsed_seconds"] is None
    assert detail["cost_usd"] is None
    assert detail["harbor_aggregates"] == []
    outcome_sql = next(
        statement
        for statement in statements
        if "bool_or" in statement and "trial_rewards" in statement
    )
    assert "JOIN run_group_attempt_current_executions" in outcome_sql
    assert "run_group_attempt_executions.group_id IN" in outcome_sql
    assert ".slot_count = " in outcome_sql


async def test_run_group_detail_reports_cost_and_wall_elapsed_only_when_complete(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="complete-retained-totals"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id in child_ids:
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = RunStatus.RUNNING
        submission.terminal_status = RunStatus.SUCCEEDED
    session.add_all(
        [
            Job(
                job_id=child_ids[0],
                n_total_trials=4,
                cost_usd=0.5,
                started_at=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
                finished_at=datetime(2026, 8, 31, 12, 1, tzinfo=UTC),
                harbor_payload={
                    "stats": {
                        "evals": {
                            "nop__ticket-154/benchmark": {
                                "metrics": [{"reward": 0.75}],
                                "pass_at_k": {"4": 0.9},
                            }
                        }
                    }
                },
            ),
            Job(
                job_id=child_ids[1],
                n_total_trials=4,
                cost_usd=0.75,
                started_at=datetime(2026, 8, 31, 12, 0, 30, tzinfo=UTC),
                finished_at=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
                harbor_payload={"stats": {"evals": {}}},
            ),
        ]
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )
    listed = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user(USER),
    )

    assert response.status_code == 200, response.text
    assert listed.status_code == 200, listed.text
    assert response.json()["progress"] == {
        "queued_count": 0,
        "running_count": 2,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 2,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 0,
        "succeeded_count": 0,
        "failed_count": 0,
        "cancelled_count": 0,
    }
    assert response.json()["elapsed_seconds"] == 120.0
    assert response.json()["cost_usd"] == 1.25
    detail = response.json()
    list_row = listed.json()["items"][0]
    for field in (
        "group_id",
        "selected_task_count",
        "total_task_count",
        "planned_trial_count",
        "progress",
        "attempts",
        "harbor_aggregates",
    ):
        assert list_row[field] == detail[field]
    assert detail["harbor_aggregates"] == [
        {
            "task_id": str(tasks[0].task_id),
            "job_id": str(child_ids[0]),
            "eval_name": "nop__ticket-154/benchmark",
            "metrics": [{"reward": 0.75}],
            "pass_at_k": {"4": 0.9},
        }
    ]


async def test_run_group_cancel_marks_every_nonterminal_child_once_and_keeps_evidence(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="cancel-group"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id, status_ in zip(
        child_ids,
        (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.SUCCEEDED),
        strict=True,
    ):
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = status_
    session.add(
        Job(
            job_id=child_ids[-1],
            n_total_trials=4,
            n_completed_trials=4,
            cost_usd=0.75,
            harbor_payload={"stats": {"evals": {}}},
        )
    )
    await session.commit()
    path = f"/run-groups/{created.json()['group_id']}/cancel"

    first = await client.post(path, headers=as_user(USER))
    assert first.status_code == 202, first.text
    first_markers = []
    for job_id in child_ids:
        await session.refresh(await session.get(JobSubmission, job_id))
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        first_markers.append(submission.cancel_requested_at)
    assert first_markers[0] is not None
    assert first_markers[1] is not None
    assert first_markers[2] is None
    assert await session.get(Job, child_ids[-1]) is not None

    second = await client.post(path, headers=as_user(USER))
    assert second.status_code == 202, second.text
    second_markers = []
    for job_id in child_ids:
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        await session.refresh(submission)
        second_markers.append(submission.cancel_requested_at)
    assert second_markers == first_markers
    assert [child["status"] for child in second.json()["children"]] == [
        "pending",
        "running",
        "succeeded",
    ]

    hidden = await client.post(path, headers=as_user("dev-reviewer"))
    assert hidden.status_code == 404


async def test_run_group_cancel_serializes_with_worker_adoption(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=2)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as independent_client:
        created = await independent_client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key="cancel-worker-race"),
            headers=as_user(USER),
        )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    adopted_id, completed_id = (
        UUID(child["job_id"]) for child in created.json()["children"]
    )
    async with factory() as evidence:
        completed = await evidence.get(JobSubmission, completed_id)
        assert completed is not None
        completed.status = RunStatus.SUCCEEDED
        evidence.add(
            Job(
                job_id=completed_id,
                n_total_trials=4,
                n_completed_trials=4,
                cost_usd=0.75,
                harbor_payload={"stats": {"evals": {}}},
            )
        )
        await evidence.commit()

    worker_locked = asyncio.Event()
    release_worker = asyncio.Event()

    async def adopt_child() -> None:
        async with factory() as worker, worker.begin():
            adopted = await worker.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == adopted_id)
                .with_for_update()
            )
            assert adopted is not None
            adopted.status = RunStatus.RUNNING
            await worker.flush()
            worker_locked.set()
            await release_worker.wait()

    awaitable_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def cancellation_session():
        async with factory() as db:
            pid = await db.scalar(sa.text("SELECT pg_backend_pid()"))
            assert pid is not None
            awaitable_pid.set_result(pid)
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    worker_task = asyncio.create_task(adopt_child())
    await worker_locked.wait()
    api_app.dependency_overrides[get_session] = cancellation_session
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as cancelling_client:
        cancel_task = asyncio.create_task(
            cancelling_client.post(
                f"/run-groups/{group_id}/cancel", headers=as_user(USER)
            )
        )
        cancel_pid = await awaitable_pid

        async def cancellation_is_waiting_on_worker() -> None:
            async with factory() as observer:
                while True:
                    wait_event_type = await observer.scalar(
                        sa.text(
                            "SELECT wait_event_type FROM pg_stat_activity "
                            "WHERE pid = :pid"
                        ),
                        {"pid": cancel_pid},
                    )
                    if wait_event_type == "Lock":
                        return
                    await asyncio.sleep(0)

        await asyncio.wait_for(cancellation_is_waiting_on_worker(), timeout=3)
        release_worker.set()
        response, _ = await asyncio.gather(cancel_task, worker_task)
    api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 202, response.text
    async with factory() as verify:
        children = tuple(
            await verify.scalars(
                sa.select(JobSubmission)
                .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
                .where(RunGroupJob.group_id == group_id)
                .order_by(JobSubmission.job_id)
            )
        )
        assert len(children) == 2
        by_id = {child.job_id: child for child in children}
        assert by_id[adopted_id].status == RunStatus.RUNNING
        assert by_id[adopted_id].cancel_requested_at is not None
        assert by_id[completed_id].status == RunStatus.SUCCEEDED
        assert by_id[completed_id].cancel_requested_at is None
        assert await verify.get(Job, completed_id) is not None


async def test_run_group_detail_ignores_malformed_legacy_harbor_aggregates(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="legacy-aggregate"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_id = UUID(created.json()["children"][0]["job_id"])
    submission = await session.get(JobSubmission, child_id)
    assert submission is not None
    submission.status = RunStatus.SUCCEEDED
    session.add(
        Job(
            job_id=child_id,
            n_total_trials=4,
            harbor_payload={"stats": {"evals": ["legacy-invalid-shape"]}},
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["harbor_aggregates"] == []


async def test_runs_can_separate_grouped_children_from_legacy_runs(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="grouped-filter"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    grouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    ungrouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )
    active_grouped = await client.get(
        "/runs/active",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    active_ungrouped = await client.get(
        "/runs/active",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )

    assert grouped.status_code == 200, grouped.text
    assert grouped.json()["total"] == 2
    assert {item["job_id"] for item in grouped.json()["items"]} == {
        child["job_id"] for child in created.json()["children"]
    }
    assert ungrouped.status_code == 200, ungrouped.text
    assert ungrouped.json()["items"] == []
    assert ungrouped.json()["total"] == 0
    assert active_grouped.status_code == 200, active_grouped.text
    assert active_grouped.json()["total"] == 2
    assert active_ungrouped.status_code == 200, active_ungrouped.text
    assert active_ungrouped.json()["items"] == []
    assert active_ungrouped.json()["total"] == 0


async def test_idempotency_replays_exact_group_and_refuses_changed_intent(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session)
    request = _request(dataset_id, tasks[:3], key="stable-key")

    first = await client.post("/run-groups", json=request, headers=as_user(USER))
    first_group_id = UUID(first.json()["group_id"])
    initial_slot_ids = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot.slot_id)
            .where(RunGroupAttemptSlot.group_id == first_group_id)
            .order_by(RunGroupAttemptSlot.slot_id)
        )
    )
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))
    changed = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:2], key="stable-key"),
        headers=as_user(USER),
    )
    changed_lane_request = _request(dataset_id, tasks[:3], key="stable-key")
    changed_lane_request["run"]["sandbox"] = {"provider": "gcpbatch"}
    changed_lane = await client.post(
        "/run-groups", json=changed_lane_request, headers=as_user(USER)
    )

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()
    replayed_slot_ids = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot.slot_id)
            .where(RunGroupAttemptSlot.group_id == first_group_id)
            .order_by(RunGroupAttemptSlot.slot_id)
        )
    )
    assert len(initial_slot_ids) == 12
    assert replayed_slot_ids == initial_slot_ids
    assert changed.status_code == 409
    assert changed.json()["detail"] == "idempotency key belongs to another run intent"
    assert changed_lane.status_code == 409
    assert changed_lane.json()["detail"] == (
        "idempotency key belongs to another run intent"
    )

    intentional = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="another-key"),
        headers=as_user(USER),
    )
    assert intentional.status_code == 202, intentional.text
    assert intentional.json()["group_id"] != first.json()["group_id"]


async def test_run_group_reads_have_a_principal_private_cache_boundary(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="private-read"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    path = f"/run-groups/{created.json()['group_id']}"

    owner = await client.get(path, headers=as_user(USER))
    hidden = await client.get(path, headers=as_user("dev-reviewer"))

    assert owner.status_code == 200, owner.text
    assert hidden.status_code == 404, hidden.text
    for response in (owner, hidden):
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "X-Dev-User" in response.headers["Vary"].split(", ")


async def test_replay_reads_frozen_group_after_selected_task_becomes_private(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="frozen-replay")
    first = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert first.status_code == 202, first.text

    tasks[0].visibility = TaskVisibility.PRIVATE
    tasks[0].title = "Mutable catalog title"
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    assert publication is not None
    publication.manifest_digest = _digest("changed manifest")
    dataset = await session.get(Dataset, dataset_id)
    assert dataset is not None
    dataset.task_count = 99
    await session.commit()
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()


async def test_concurrent_replay_converges_to_one_group(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed)
    request = _request(dataset_id, tasks[:3], key="concurrent-key")

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as one,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as two,
        ):
            first, second = await asyncio.gather(
                one.post("/run-groups", json=request, headers=as_user(USER)),
                two.post("/run-groups", json=request, headers=as_user(USER)),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert first.json() == second.json()
    assert len(first.json()["children"]) == 3


async def test_all_selection_is_atomic_when_one_task_is_not_visible(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    tasks[-1].visibility = TaskVisibility.PRIVATE
    await session.commit()
    request = {
        "dataset_id": str(dataset_id),
        "selection": {"mode": "all"},
        "idempotency_key": "all-tasks",
        "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
    }

    refused = await client.post("/run-groups", json=request, headers=as_user(USER))
    tasks[-1].visibility = TaskVisibility.BENCHMARK
    await session.commit()
    accepted = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert refused.status_code == 409
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["selected_task_count"] == 3


async def test_reasoning_effort_separates_run_group_fingerprints(
    client, session, users, fake_catalogs
) -> None:
    """Devin (PR 384): a different reasoning effort is a different execution
    policy, so two otherwise identical groups must not share a comparison cohort."""
    fake_catalogs(codex=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])])
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "effort cohorts",
            "secret": "sk-proj-" + "R3vTq8w" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    def request(key: str, effort: str) -> dict:
        return {
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": key,
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "model_effort": effort,
                "sandbox": {"provider": "docker"},
            },
        }

    low = await client.post(
        "/run-groups", json=request("low", "low"), headers=as_user(USER)
    )
    high = await client.post(
        "/run-groups", json=request("xhigh", "xhigh"), headers=as_user(USER)
    )

    assert low.status_code == 202, low.text
    assert high.status_code == 202, high.text
    assert low.json()["comparison_fingerprint"] != high.json()["comparison_fingerprint"]
    child = await session.get(JobSubmission, UUID(high.json()["children"][0]["job_id"]))
    assert child is not None
    assert child.harbor_job_config["agents"][0]["kwargs"] == {
        "reasoning_effort": "xhigh"
    }


async def test_run_group_target_read_projects_effort_provider_and_credential_source(
    client, session, users, fake_catalogs
) -> None:
    """430: `RunGroupTargetRead` derives `reasoning_effort` and `model_provider`
    from a representative child job's persisted `harbor_job_config`, and
    `credential_source` from that job's own `JobSubmission.credential_source`
    -- the field the worker writes from `spec.credential_source` at launch
    (`ge_worker.service`, `job.credential_source = spec.credential_source`),
    never re-derived from the credential registry. Before the worker has
    launched the job the column is still null, which the read model must
    report honestly rather than guessing a tier."""
    fake_catalogs(codex=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])])
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "target metadata",
            "secret": "sk-proj-" + "T5wMp7n" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    created = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "target-metadata",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "model_effort": "xhigh",
                "sandbox": {"provider": "docker"},
            },
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    unlaunched_target = created.json()["targets"][0]
    assert unlaunched_target["reasoning_effort"] == "xhigh"
    assert unlaunched_target["model_provider"] == "openai"
    assert unlaunched_target["credential_source"] is None

    child_job_id = UUID(created.json()["children"][0]["job_id"])
    child = await session.get(JobSubmission, child_job_id)
    assert child is not None
    child.credential_source = CredentialSource.BYO_API_KEY
    await session.commit()

    launched = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert launched.json()["targets"] == [
        {
            "harness": "codex",
            "model_name": "openai/gpt-5.4-mini",
            "harness_version": None,
            "reasoning_effort": "xhigh",
            "model_provider": "openai",
            "credential_source": "byo_api_key",
            "judge": None,
        }
    ]


async def test_run_group_target_read_projects_judge_selectors(
    client, session, users, fake_catalogs
) -> None:
    """430: the group's judge triple (`REWARDKIT_JUDGE`/`REWARDKIT_MODEL`/
    `AGY_MODEL_EFFORT`) is read back from the same representative child job's
    `JobEnv` rows `grading_source_judge` reads one trial at a time."""
    fake_catalogs(codex=[("gpt-5.4-mini", ["low", "medium", "high"])])
    dataset_id, tasks = await _benchmark(session, count=1)
    agent_credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "judge target agent",
            "secret": "sk-proj-" + "J2xLp9q" * 7,
        },
        headers=as_user(USER),
    )
    assert agent_credential.status_code == 201, agent_credential.text
    judge_credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "judge target judge",
            "secret": "sk-proj-" + "J3yMq0r" * 7,
        },
        headers=as_user(USER),
    )
    assert judge_credential.status_code == 201, judge_credential.text

    created = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "target-judge",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {"provider": "docker"},
                "env": {"REWARDKIT_JUDGE": "codex"},
                "judge_credential_id": judge_credential.json()["credential_id"],
            },
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    assert created.json()["targets"][0]["judge"] == {
        "backend": "codex",
        "model": None,
        "effort": None,
    }


async def test_agent_options_separate_fingerprints_and_alias_the_effort(
    client, session, users, fake_catalogs
) -> None:
    """Launch options (layer 2): a differing option is a different cohort, while
    `model_effort` and `agent_options` naming the same kwarg share one."""
    fake_catalogs(codex=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])])
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "option cohorts",
            "secret": "sk-proj-" + "V4nRk2p" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    def request(key: str, run: dict) -> dict:
        return {
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": key,
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {"provider": "docker"},
                **run,
            },
        }

    low = await client.post(
        "/run-groups",
        json=request("low", {"agent_options": {"reasoning_effort": "low"}}),
        headers=as_user(USER),
    )
    high = await client.post(
        "/run-groups",
        json=request("xhigh", {"agent_options": {"reasoning_effort": "xhigh"}}),
        headers=as_user(USER),
    )
    alias = await client.post(
        "/run-groups",
        json=request("alias", {"model_effort": "xhigh"}),
        headers=as_user(USER),
    )
    denied = await client.post(
        "/run-groups",
        json=request("denied", {"agent_options": {"test_cmd": "make test"}}),
        headers=as_user(USER),
    )

    assert low.status_code == 202, low.text
    assert high.status_code == 202, high.text
    assert alias.status_code == 202, alias.text
    assert denied.status_code == 409, denied.text
    assert "codex does not accept launch option test_cmd" in denied.text
    assert low.json()["comparison_fingerprint"] != high.json()["comparison_fingerprint"]
    assert (
        high.json()["comparison_fingerprint"] == alias.json()["comparison_fingerprint"]
    )
    child = await session.get(JobSubmission, UUID(high.json()["children"][0]["job_id"]))
    assert child is not None
    assert child.harbor_job_config["agents"][0]["kwargs"] == {
        "reasoning_effort": "xhigh"
    }


async def test_a_generic_effort_option_replays_a_group_launched_with_the_alias(
    client, session, users, fake_catalogs
) -> None:
    """Devin (PR 387): `model_effort` and `agent_options[<effort kwarg>]` are one
    intent, so a replay in the other syntax returns the same group, not 409."""
    fake_catalogs(codex=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])])
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "alias replay",
            "secret": "sk-proj-" + "W8kDn3s" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    def request(run: dict) -> dict:
        return {
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "alias-replay",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {"provider": "docker"},
                **run,
            },
        }

    alias = RunGroupSubmitRequest.model_validate(request({"model_effort": "xhigh"}))
    generic = RunGroupSubmitRequest.model_validate(
        request({"agent_options": {"reasoning_effort": "xhigh"}})
    )
    both = RunGroupSubmitRequest.model_validate(
        request(
            {
                "model_effort": "xhigh",
                "agent_options": {"reasoning_effort": "xhigh", "web_search": "live"},
            }
        )
    )
    assert run_groups_service.request_intent_digest(
        alias
    ) == run_groups_service.request_intent_digest(generic)
    assert run_groups_service._legacy_default_retry_digest(
        alias
    ) == run_groups_service._legacy_default_retry_digest(generic)
    # An extra generic option is a different intent.
    assert run_groups_service.request_intent_digest(
        both
    ) != run_groups_service.request_intent_digest(alias)

    created = await client.post(
        "/run-groups", json=request({"model_effort": "xhigh"}), headers=as_user(USER)
    )
    replay = await client.post(
        "/run-groups",
        json=request({"agent_options": {"reasoning_effort": "xhigh"}}),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == created.json()["group_id"]


def test_canonical_intent_folds_exact_target_aliases_and_coerced_values() -> None:
    """Devin / Codex (PR 387 r3): the sole exact target names the harness for the
    effort alias fold, and option values hash by declared kind, not JSON spelling."""

    dataset_id = str(uuid4())

    def request(run: dict) -> RunGroupSubmitRequest:
        return RunGroupSubmitRequest.model_validate(
            {
                "dataset_id": dataset_id,
                "selection": {"mode": "all"},
                "idempotency_key": "canonical",
                "run": {"sandbox": {"provider": "docker"}, **run},
            }
        )

    target = [{"harness": "codex", "provider_model_id": "openai/gpt-5.4"}]
    alias = request({"targets": target, "model_effort": "high"})
    generic = request(
        {"targets": target, "agent_options": {"reasoning_effort": "high"}}
    )
    assert run_groups_service.request_intent_digest(
        alias
    ) == run_groups_service.request_intent_digest(generic)

    typed = request({"agents": ["claude-code"], "agent_options": {"max_turns": 12}})
    spelled = request({"agents": ["claude-code"], "agent_options": {"max_turns": "12"}})
    assert run_groups_service.request_intent_digest(
        typed
    ) == run_groups_service.request_intent_digest(spelled)
    assert run_groups_service._legacy_default_retry_digest(
        typed
    ) == run_groups_service._legacy_default_retry_digest(spelled)
    # Codex (PR 387 r4): the digest is a stable JSON rule, never option discovery.
    flagged = request(
        {"agents": ["claude-code"], "agent_options": {"stream": "false", "note": "12"}}
    )
    assert run_groups_service._canonical_run_intent(flagged)["run"][
        "agent_options"
    ] == {"stream": False, "note": 12}
    import ge_api.services.run_groups as module

    assert not hasattr(module, "admit_launch_options")
    # CodeRabbit / Codex (PR 387 r5): malformed signs never raise, padded
    # booleans stay strings, exactly as admission would treat them.
    odd = request(
        {"agents": ["claude-code"], "agent_options": {"a": "--5", "b": " false "}}
    )
    assert run_groups_service._canonical_run_intent(odd)["run"]["agent_options"] == {
        "a": "--5",
        "b": " false ",
    }


async def test_group_freezes_resolved_credential_target_and_sandbox(
    client, session, users, monkeypatch, fake_catalogs
) -> None:
    fake_catalogs(codex=["gpt-5.4-mini"])
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "group auto selection",
            "secret": "sk-proj-" + "A7zQp9m" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        return [
            (
                "gcpbatch",
                {
                    "project_id": "resolved-project",
                    "region": "us-east1",
                    "machine_type": "n2-standard-8",
                    "provisioning_model": "STANDARD",
                },
            )
            for _task in tasks
        ]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        resolved_sandboxes,
    )
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[0].task_id)],
            },
            "idempotency_key": "resolved-plan",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {
                    "provider": "gcpbatch",
                    "project_id": "requested-project",
                    "region": "us-central1",
                },
            },
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text

    stored = await session.get(RunGroup, UUID(response.json()["group_id"]))
    assert stored is not None
    assert str(stored.agent_credential_id) == credential.json()["credential_id"]
    assert stored.environment == "gcpbatch"
    assert stored.sandbox_project_id == "resolved-project"
    assert stored.sandbox_region == "us-east1"
    assert stored.sandbox_machine_type == "n2-standard-8"
    assert stored.sandbox_provisioning_model == "STANDARD"
    target = await session.scalar(
        sa.select(RunGroupTarget).where(RunGroupTarget.group_id == stored.group_id)
    )
    assert target is not None
    assert (target.harness, target.model_name) == (
        "codex",
        "openai/gpt-5.4-mini",
    )


async def test_model_driven_group_without_model_is_rejected_and_rolled_back(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            credential = await independent_client.post(
                "/settings/credentials",
                json={
                    "provider": "openai",
                    "kind": "api_key",
                    "label": "missing group model",
                    "secret": "sk-proj-" + "M8vQ2rL" * 7,
                },
                headers=as_user(USER),
            )
            assert credential.status_code == 201, credential.text
            response = await independent_client.post(
                "/run-groups",
                json={
                    "dataset_id": str(dataset_id),
                    "selection": {
                        "mode": "subset",
                        "task_ids": [str(tasks[0].task_id)],
                    },
                    "idempotency_key": "missing-model",
                    "run": {
                        "agents": ["codex"],
                        "sandbox": {"provider": "docker"},
                    },
                },
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "model-driven harness codex resolved without a model"
    )
    async with factory() as verify:
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroup)
                .where(RunGroup.idempotency_key == "missing-model")
            )
            == 0
        )
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(JobSubmission)
                .where(JobSubmission.submitted_by == USER)
            )
            == 0
        )


async def test_credentialless_group_targets_allow_missing_models(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[0].task_id)],
            },
            "idempotency_key": "credentialless-targets",
            "run": {
                "agents": ["nop", "oracle"],
                "sandbox": {"provider": "docker"},
            },
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["target_count"] == 2


async def test_group_refuses_children_with_different_resolved_plans(
    api_app, isolated_engine, monkeypatch
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=2)
    calls = 0

    async def divergent_sandboxes(_selection, *, tasks, **_kwargs):
        nonlocal calls
        resolved = []
        for _task in tasks:
            calls += 1
            resolved.append(
                (
                    "gcpbatch",
                    {
                        "project_id": "project-a" if calls == 1 else "project-b",
                        "region": "us-east1",
                    },
                )
            )
        return resolved

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        divergent_sandboxes,
    )

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            response = await independent_client.post(
                "/run-groups",
                json=_request(dataset_id, tasks, key="divergent-plan"),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "child jobs resolved to different execution plans"
    )
    async with factory() as verify:
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroup)
                .where(RunGroup.idempotency_key == "divergent-plan")
            )
            == 0
        )
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(JobSubmission)
                .where(JobSubmission.submitted_by == USER)
            )
            == 0
        )


async def test_grouped_children_do_not_enter_the_ordinary_active_scope(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    first_group = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="parallel-group-one"),
        headers=as_user(USER),
    )
    second_group = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="parallel-group-two"),
        headers=as_user(USER),
    )
    assert first_group.status_code == 202, first_group.text
    assert second_group.status_code == 202, second_group.text
    first_child = first_group.json()["children"][0]["job_id"]
    second_child = second_group.json()["children"][0]["job_id"]
    assert first_child != second_child

    active = await client.get(
        "/jobs/active",
        params={"task_id": str(tasks[0].task_id)},
        headers=as_user(USER),
    )
    assert active.status_code == 404, active.text

    ordinary = await client.post(
        "/jobs",
        json={
            "task_id": str(tasks[0].task_id),
            "agents": ["nop"],
            "n_attempts": 4,
            "sandbox": {"provider": "docker"},
        },
        headers=as_user(USER),
    )
    assert ordinary.status_code == 202, ordinary.text
    ordinary_id = ordinary.json()["job_id"]
    assert ordinary_id not in {first_child, second_child}

    resolved = await client.get(
        "/jobs/active",
        params={"task_id": str(tasks[0].task_id)},
        headers=as_user(USER),
    )
    first_read = await client.get(
        f"/run-groups/{first_group.json()['group_id']}", headers=as_user(USER)
    )
    second_read = await client.get(
        f"/run-groups/{second_group.json()['group_id']}", headers=as_user(USER)
    )

    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["job_id"] == ordinary_id
    assert first_read.json()["children"][0]["job_id"] == first_child
    assert second_read.json()["children"][0]["job_id"] == second_child


def _oauth_credential(*, label: str, revoked: bool = False, default: bool = False):
    return UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=label,
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="codex",
        revoked_at=datetime.now(UTC) if revoked else None,
        is_default=default,
    )


@pytest.mark.parametrize("invalid", [None, "revoked", "other-owner"])
async def test_automatic_retry_preserves_the_original_credential_or_refuses_once(
    client, session, users, invalid
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="retry-reresolves-credential")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    stale = _oauth_credential(label="Main Sub (old)", revoked=invalid == "revoked")
    if invalid == "other-owner":
        stale.user_id = "dev-admin"
    fresh = _oauth_credential(label="Main Sub", default=True)
    session.add_all([stale, fresh])
    await session.flush()
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=stale.credential_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    await session.commit()

    scheduled = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    if invalid:
        assert scheduled == AutomaticRetryBatchResult(1, 0, 0, 1)
        assert current.job_id == source_id
        execution = await session.scalar(sa.select(RunGroupAttemptExecution))
        assert execution.automatic_retry_decision == "replacement_refused"
        assert "original credential" in execution.automatic_retry_error
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 1
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupAttemptRetryRequest)
            )
            == 0
        )
        assert await schedule_automatic_run_group_retries(
            session, now=datetime.now(UTC), limit=10
        ) == AutomaticRetryBatchResult(0, 0, 0, 0)
        return
    assert scheduled.created == 1
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.JUDGE, stale.credential_id)
    ]


@pytest.mark.parametrize(
    "invalid", ["revoked", "expired", "unsupported", "other-owner"]
)
async def test_retry_binding_refuses_invalid_identity_without_oauth_funding_fallback(
    session, users, invalid
) -> None:
    from ge_api.services.credentials import (
        CredentialForbidden,
        CredentialUnusable,
        reresolve_for_retry,
    )

    original = _oauth_credential(label="Original OAuth")
    if invalid == "revoked":
        original.revoked_at = datetime.now(UTC)
    elif invalid == "expired":
        original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    elif invalid == "unsupported":
        original.provider = CredentialProvider.OPENROUTER
    else:
        original.user_id = "dev-admin"
    alternative = _oauth_credential(label="Saved API key", default=True)
    alternative.kind = CredentialKind.API_KEY
    session.add_all([original, alternative])
    await session.flush()
    with pytest.raises(
        CredentialForbidden if invalid == "other-owner" else CredentialUnusable
    ):
        await reresolve_for_retry(
            session,
            user_id=USER,
            bindings=[(CredentialRole.JUDGE, original.credential_id)],
        )


async def test_retry_binding_retains_all_roles_despite_a_new_default(
    session, users
) -> None:
    from ge_api.services.credentials import reresolve_for_retry

    agent = _oauth_credential(label="Agent")
    judge = _oauth_credential(label="Judge")
    new_default = _oauth_credential(label="New default", default=True)
    session.add_all([agent, judge, new_default])
    await session.flush()
    bindings = [
        (CredentialRole.AGENT, agent.credential_id),
        (CredentialRole.JUDGE, judge.credential_id),
    ]
    assert (
        await reresolve_for_retry(session, user_id=USER, bindings=bindings) == bindings
    )


async def test_a_retry_with_no_usable_replacement_credential_is_refused(
    session, users
) -> None:
    from ge_api.services.credentials import CredentialUnusable, reresolve_for_retry

    stale = _oauth_credential(label="Main Sub", revoked=True)
    session.add(stale)
    await session.flush()

    with pytest.raises(
        CredentialUnusable, match="retry requires the original credential"
    ):
        await reresolve_for_retry(
            session,
            user_id=USER,
            bindings=[(CredentialRole.JUDGE, stale.credential_id)],
        )


async def test_the_partition_holds_with_mixed_outcomes_on_both_axes(
    client, session, users
) -> None:
    """Review I12/C1: one scored trial, one failed attempt, one job that never
    produced a trial. The attempt axis counts trials; the task axis counts
    jobs; neither borrows from the other."""
    dataset_id, tasks = await _benchmark(session, count=3)
    request = _request(dataset_id, tasks, key="mixed-outcomes-group")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    children = {
        UUID(c["task_id"]): UUID(c["job_id"]) for c in created.json()["children"]
    }
    started = datetime(2026, 9, 4, 5, 0, tzinfo=UTC)
    finished = datetime(2026, 9, 4, 5, 9, tzinfo=UTC)

    async def terminal(job_id: UUID, status: RunStatus, *, reason: str | None = None):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = status
        job.terminal_status = status
        job.finished_at = finished
        if reason is not None:
            job.failure_stage = "agent"
            job.failure_reason = reason
        session.add(
            Job(
                job_id=job_id,
                n_total_trials=1,
                n_completed_trials=1 if status is RunStatus.SUCCEEDED else 0,
                started_at=started,
                finished_at=finished,
                harbor_payload={},
            )
        )

    def trial(job_id: UUID, task, *, payload: dict) -> Trial:
        return Trial(
            trial_id=uuid4(),
            job_id=job_id,
            trial_name=f"trial-{job_id}",
            task_id=task.task_id,
            task_name=task.name,
            task_digest=task.digest,
            agent_name="goose",
            model_name="openrouter/x:free",
            model_provider="openai",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            n_input_tokens=100,
            n_output_tokens=10,
            harbor_payload=payload,
        )

    scored_job, failed_attempt_job, capacity_job = (children[t.task_id] for t in tasks)
    await terminal(scored_job, RunStatus.SUCCEEDED)
    scored = trial(scored_job, tasks[0], payload={})
    session.add(scored)
    await terminal(failed_attempt_job, RunStatus.FAILED, reason="agent_no_model_calls")
    failed = trial(
        failed_attempt_job,
        tasks[1],
        payload={
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_no_model_calls",
                "message": None,
                "retryable": True,
            },
        },
    )
    session.add(failed)
    await terminal(capacity_job, RunStatus.FAILED, reason="capacity_unavailable")
    await session.flush()
    session.add_all(
        [
            TrialReward(
                trial_id=scored.trial_id, dimension="reward", value=1.0, status="scored"
            ),
            TrialReward(
                trial_id=failed.trial_id,
                dimension="reward",
                value=None,
                status="errored",
                error="agent_no_model_calls",
                kind="agent_failed",
            ),
        ]
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["attempts"] == {
        "complete_count": 2,
        "scored_count": 1,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 1,
        "no_answer_count": 0,
        "total_count": 3,
    }
    assert body["progress"]["succeeded_count"] == 1
    assert body["progress"]["failed_count"] == 2
    assert body["progress"]["terminal_count"] == 3


async def test_aws_run_group_targets_read_their_own_child_jobs(
    client, session, users, monkeypatch
):
    """430 controller review: red before -- one child job stood for every
    target, but an AWS group launches one target per child job."""
    dataset_id, tasks = await _benchmark(session, count=1)

    async def resolve(selection, *, tasks, **kwargs):
        return [
            (
                "awsbatch",
                {"resources": {"vcpus": 4, "memory_mib": 8192, "disk_gib": 100}},
            )
            for _ in tasks
        ]

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    body = _request(dataset_id, tasks, key="aws-per-target-snapshot")
    body["run"].update(sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"])
    response = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot_jobs = await session.execute(
        sa.select(RunGroupAttemptSlot.target_ordinal, RunGroupAttemptInitialJob.job_id)
        .join(
            RunGroupAttemptInitialJob,
            RunGroupAttemptInitialJob.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id == group_id)
    )
    by_ordinal: dict[int, list[UUID]] = {}
    for ordinal, job_id in slot_jobs.all():
        by_ordinal.setdefault(ordinal, []).append(job_id)
    for ordinal, source in (
        (0, CredentialSource.PLATFORM),
        (1, CredentialSource.BYO_API_KEY),
    ):
        for job_id in by_ordinal[ordinal]:
            job = await session.get(JobSubmission, job_id)
            assert job is not None
            job.credential_source = source
        await session.flush()
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    targets = detail.json()["targets"]
    assert [(t["harness"], t["credential_source"]) for t in targets] == [
        ("nop", "platform"),
        ("oracle", "byo_api_key"),
    ]


async def test_aws_slots_get_distinct_physical_jobs(
    client, session, users, monkeypatch
):
    dataset_id, tasks = await _benchmark(session, count=2)

    async def resolve(selection, *, tasks, **kwargs):
        assert selection.provider == "awsbatch"
        return [
            (
                "awsbatch",
                {"resources": {"vcpus": 4, "memory_mib": 8192, "disk_gib": 100}},
            )
            for _ in tasks
        ]

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    body = _request(dataset_id, tasks, key="aws-physical-slots")
    body["run"].update(
        sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=2
    )
    response = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group = response.json()
    assert group["planned_trial_count"] == 8
    assert len(group["children"]) == 2
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == UUID(group["group_id"]))
        )
    )
    assert len(jobs) == 8
    assert all(
        job.harbor_job_config["n_attempts"] == 1
        and len(job.harbor_job_config["agents"]) == 1
        for job in jobs
    )
    slots = list(
        await session.scalars(
            sa.select(RunGroupAttemptInitialJob).where(
                RunGroupAttemptInitialJob.group_id == UUID(group["group_id"])
            )
        )
    )
    assert len({slot.job_id for slot in slots}) == 8
    assert all(job.environment_kwargs["resources"]["vcpus"] == 4 for job in jobs)

    from types import SimpleNamespace

    from ge_core.config import Settings
    from ge_worker.service import JobService

    worker = object.__new__(JobService)
    worker._services = SimpleNamespace(settings=Settings())
    await worker._start_aws_admission(session, [jobs[0].job_id])
    stored_group = await session.get(RunGroup, UUID(group["group_id"]))
    first_deadline = stored_group.aws_admission_deadline
    assert first_deadline is not None
    await worker._start_aws_admission(session, [jobs[1].job_id])
    assert stored_group.aws_admission_deadline == first_deadline


@pytest.mark.parametrize(
    "phase,reason",
    [
        ("agent", "capacity_unavailable"),
        ("grader", "grader_capacity_unavailable"),
    ],
)
async def test_aws_waves_are_explicit_and_capacity_retries_follow_group_budget(
    client, session, users, monkeypatch, phase, reason
):
    from ge_api.services.run_group_retries import read_run_group_operator_retry_state
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    dataset_id, tasks = await _benchmark(session, count=1)

    async def resolve(selection, *, tasks, **kwargs):
        return [
            (
                "awsbatch",
                {
                    "resources": {
                        "vcpus": 4,
                        "memory_mib": 8192,
                        "disk_gib": 100,
                    }
                },
            )
            for _ in tasks
        ]

    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolve
    )
    request = _request(dataset_id, tasks, key="aws-waves")
    request["run"].update(
        sandbox={"provider": "awsbatch"},
        parallelism=2,
        n_attempts=4,
        automatic_retry={"max_retries": 0},
    )
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == group_id)
        )
    )
    from types import SimpleNamespace

    from ge_core.config import Settings

    service = object.__new__(JobService)
    service._settings = WorkerSettings(kinds=["harbor_run"])
    service._services = SimpleNamespace(settings=Settings())
    # Each job's workflow marks it waiting for capacity before admission.
    from ge_worker.testing import make_admissible

    await make_admissible(session)
    first_wave = await service._aws_claimable_ids(session)
    assert len(first_wave) == 2
    for job in jobs:
        if job.job_id in first_wave:
            job.status = RunStatus.RUNNING
    await session.flush()
    assert await service._aws_claimable_ids(session) == []
    for job in jobs:
        if job.job_id == first_wave[0]:
            job.status = RunStatus.SUCCEEDED
    await session.flush()
    assert len(await service._aws_claimable_ids(session)) == 1
    for job in jobs:
        job.status = job.terminal_status = RunStatus.FAILED
        job.failure_stage = phase
        job.failure_reason = reason
        job.failure_retryable = True
    await session.flush()
    automatic = await schedule_automatic_run_group_retries(
        session,
        now=datetime.now(UTC),
        limit=100,
    )
    assert automatic == AutomaticRetryBatchResult(4, 0, 4, 0)
    state = await read_run_group_operator_retry_state(
        session,
        group_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
    )
    assert state.retryable_count == 4
    assert state.pending_count == 0


@pytest.mark.parametrize("automatic_budget", [0, 1])
@pytest.mark.parametrize("grader_regrade", [False, True])
async def test_http_retry_reports_credential_refusal_and_recovers_same_binding(
    client,
    api_app,
    session,
    users,
    automatic_budget,
    grader_regrade,
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="credential-recovery")
    request["run"]["n_attempts"] = 1
    request["run"]["automatic_retry"] = {
        "max_retries": automatic_budget,
        "spend_ceiling_usd": "0",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    private_label = "Private customer billing account: ACME-9147"
    original = _oauth_credential(label=private_label)
    original.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    alternative = _oauth_credential(label="Different default", default=True)
    session.add_all([original, alternative])
    await session.flush()
    original_id = original.credential_id
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=original_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "grader" if grader_regrade else "agent"
    source.failure_reason = (
        "capacity_unavailable" if grader_regrade else "runner_transport"
    )
    if grader_regrade:
        source.retained_output_ref = "cas:sha256:" + "a" * 64 + f":{source_id}"
        unused_agent = _oauth_credential(label="Unused revoked agent", revoked=True)
        session.add(unused_agent)
        await session.flush()
        source.credentials.append(
            JobCredential(
                role=CredentialRole.AGENT, credential_id=unused_agent.credential_id
            )
        )
    source.failure_retryable = True
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic.created == 0
    assert automatic.refused == automatic_budget
    if automatic_budget:
        execution = await session.scalar(sa.select(RunGroupAttemptExecution))
        assert "judge credential is expired" in execution.automatic_retry_error
        assert private_label not in execution.automatic_retry_error
    assert await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    ) == AutomaticRetryBatchResult(0, 0, 0, 0)

    async def transactional_request_session():
        async with session.begin_nested():
            yield session

    api_app.dependency_overrides[get_session] = transactional_request_session

    async def retained_state():
        return (
            frozenset(
                await session.execute(
                    sa.select(JobSubmission.job_id, JobSubmission.status)
                )
            ),
            frozenset(
                await session.execute(
                    sa.select(UserCredential.credential_id, UserCredential.expires_at)
                )
            ),
            frozenset(
                await session.execute(
                    sa.select(RunGroupAttemptCurrentExecution.__table__)
                )
            ),
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupOperatorRetryRequest)
            ),
        )

    baseline = await retained_state()
    for retrying_user in (USER, "dev-admin"):
        for infer_reasons in (False, True):
            async with session.begin_nested() as scenario:
                try:
                    state = await client.get(
                        f"/run-groups/{group_id}/retry-state",
                        headers=as_user(retrying_user),
                    )
                    assert state.status_code == 200, state.text
                    assert state.json()["retryable_count"] == 1
                    retry_request = {
                        "idempotency_key": "same-credential-recovery",
                        "reason_codes": [
                            "capacity_unavailable"
                            if grader_regrade
                            else "sandbox_startup_loss"
                        ],
                        "max_replacements": 1,
                        "spend_ceiling_usd": "0",
                    }
                    if infer_reasons:
                        retry_request.pop("reason_codes")
                    refused = await client.post(
                        f"/run-groups/{group_id}/retry",
                        json=retry_request,
                        headers=as_user(retrying_user),
                    )
                    assert refused.status_code == 409, refused.text
                    assert "judge credential is expired" in refused.json()["detail"]
                    assert private_label not in refused.text
                    assert refused.json()["detail"].startswith(
                        "credential_unavailable: "
                    )
                    assert (
                        "explicitly select a credential for a new run"
                        in refused.json()["detail"]
                    )
                    assert (
                        await session.scalar(
                            sa.select(sa.func.count()).select_from(JobSubmission)
                        )
                        == 1
                    )
                    assert (
                        await session.scalar(
                            sa.select(sa.func.count()).select_from(
                                RunGroupOperatorRetryRequest
                            )
                        )
                        == 0
                    )
                    await session.execute(
                        sa.update(UserCredential)
                        .where(UserCredential.credential_id == original_id)
                        .values(expires_at=None)
                    )
                    recovered = await client.post(
                        f"/run-groups/{group_id}/retry",
                        json=retry_request,
                        headers=as_user(retrying_user),
                    )
                    assert recovered.status_code == 202, recovered.text
                    assert recovered.json()["created_count"] == 1
                    replacement_id = UUID(recovered.json()["replacement_job_ids"][0])
                    bindings = (
                        await session.execute(
                            sa.select(
                                JobCredential.role, JobCredential.credential_id
                            ).where(JobCredential.job_id == replacement_id)
                        )
                    ).all()
                    assert bindings == [(CredentialRole.JUDGE, original_id)]
                    replacement = await session.get(JobSubmission, replacement_id)
                    if grader_regrade:
                        assert "agents" not in replacement.harbor_job_config
                        assert (
                            replacement.harbor_job_config["source_jobs"][0]["action"]
                            == "regrade"
                        )
                    else:
                        assert replacement.harbor_job_config["agents"]
                    replay = await client.post(
                        f"/run-groups/{group_id}/retry",
                        json=retry_request,
                        headers=as_user(retrying_user),
                    )
                    assert replay.status_code == 202, replay.text
                    assert replay.json()["replayed"] is True
                    assert replay.json()["replacement_job_ids"] == [str(replacement_id)]
                except AssertionError as exc:
                    exc.add_note(
                        f"retrying_user={retrying_user}, infer_reasons={infer_reasons}"
                    )
                    raise
                finally:
                    await scenario.rollback()
            assert await retained_state() == baseline, (retrying_user, infer_reasons)


async def test_partial_http_retry_retains_credential_diagnosis_for_skipped_source(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="partial-credential-recovery")
    request["run"]["n_attempts"] = 1
    # 194: the default budget is 1 now; this test is about the operator path
    # after automatic exhaustion, so it opts out of automatic retries explicitly.
    request["run"]["automatic_retry"] = {"max_retries": 0, "spend_ceiling_usd": "0"}
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    private_label = "Private customer billing account: ACME-9150"
    credential = _oauth_credential(label=private_label)
    credential.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    session.add(credential)
    await session.flush()
    for index, source_id in enumerate(source_ids):
        source = await session.get(JobSubmission, source_id)
        source.status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "runner_transport"
        source.failure_retryable = True
        if index == 0:
            source.credentials.append(
                JobCredential(
                    role=CredentialRole.JUDGE, credential_id=credential.credential_id
                )
            )
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert automatic.exhausted == 2
    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "partial-retry",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 2,
            "spend_ceiling_usd": "0",
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    assert response.json()["created_count"] == 1
    assert response.json()["skipped_count"] == 1
    assert response.json()["skipped_reasons"] == {"credential_unavailable": 1}
    assert private_label not in response.text
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_ids[0]
        )
    )
    assert execution.automatic_retry_decision == "replacement_refused"
    assert execution.automatic_retry_error.startswith("credential_unavailable: ")
    assert private_label not in execution.automatic_retry_error
    assert (
        "explicitly select a credential for a new run"
        in execution.automatic_retry_error
    )
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.status_code == 200, state.text
    assert state.json()["retryable_count"] == 1


async def test_automatic_retry_replaces_a_capacity_unavailable_agent_slot(
    client, session, users
) -> None:
    """182: capacity_unavailable is in the retry-policy registry, so a
    runner-reported retryable=True is honored (2026-09-05 launch 14e197cc:
    4/50 trials failed capacity_unavailable in the agent phase)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-agent")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    assert replacement.source_agent_job_id is None
    assert "agents" in replacement.harbor_job_config


async def test_automatic_retry_regrades_a_grader_stage_capacity_failure(
    client, session, users
) -> None:
    """182 scope item 2: a grader-stage capacity failure regrades the
    retained agent output instead of re-running the agent (launch 14e197cc)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-grader")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    assert "agents" in source.harbor_job_config
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    assert current.job_id != source_id
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    assert replacement.source_agent_job_id == source_id
    assert "agents" not in replacement.harbor_job_config
    assert replacement.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "cas", "path": source.retained_output_ref}
    ]


async def test_two_consecutive_grader_stage_capacity_failures_both_regrade(
    client, session, users
) -> None:
    """The grading replacement omits `agents`/`n_attempts`; a second grader
    failure must still classify as a regrade with a spend denominator (PR 244)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-grader-twice")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 3, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    retained = "cas:sha256:" + "a" * 64 + f":{source_id}"
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = retained
    first = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert (first.evaluated, first.created) == (1, 1)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.retained_output_ref == retained
    replacement.status = RunStatus.FAILED
    replacement.failure_stage = "grader"
    replacement.failure_reason = "capacity_unavailable"
    replacement.failure_retryable = True

    second = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (second.evaluated, second.created, second.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None and current.job_id != replacement.job_id
    third = await session.get(JobSubmission, current.job_id)
    assert third is not None
    assert third.source_agent_job_id == source_id
    assert "agents" not in third.harbor_job_config
    assert third.harbor_job_config["source_jobs"] == [
        {"action": "regrade", "type": "cas", "path": retained}
    ]


async def test_automatic_retry_falls_back_to_full_rerun_for_a_multi_slot_source(
    client, session, users
) -> None:
    """182 finding #3: a multi-slot source must not regrade the full
    retained output per failed slot -- it falls back to a full rerun
    instead (Macroscope PR 244 review)."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-multi-slot")
    run = request["run"]
    assert isinstance(run, dict)
    # Leave n_attempts at its default of 4: one source job backs 4 slots.
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    assert source.harbor_job_config.get("n_attempts") == 4
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (4, 4, 0)
    executions = (
        await session.scalars(
            sa.select(RunGroupAttemptCurrentExecution).order_by(
                RunGroupAttemptCurrentExecution.slot_id
            )
        )
    ).all()
    assert len(executions) == 4
    for current in executions:
        assert current.job_id != source_id
        replacement = await session.get(JobSubmission, current.job_id)
        assert replacement is not None
        assert replacement.status is RunStatus.PENDING
        # The full-rerun fallback, not a grading-only regrade.
        assert "agents" in replacement.harbor_job_config
        assert replacement.harbor_job_config["n_attempts"] == 1


async def test_grader_regrade_ignores_a_revoked_agent_credential(
    client, session, users
) -> None:
    """182 finding #4 (Macroscope PR 244 review): the agent never runs on a
    grader-only regrade, so a revoked/expired AGENT-role credential must not
    block re-resolution -- only the JUDGE binding needs to be usable."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-agent-revoked")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    # Revoked, and no other anthropic/oauth_subscription credential to
    # fall back to -- unresolvable unless filtered out before the regrade.
    stale_agent = UserCredential(
        user_id=USER,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="Agent Sub (revoked)",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="claude",
        revoked_at=datetime.now(UTC),
        is_default=False,
    )
    judge = _oauth_credential(label="Judge Sub", default=True)
    session.add_all([stale_agent, judge])
    await session.flush()
    source.credentials.append(
        JobCredential(
            role=CredentialRole.AGENT, credential_id=stale_agent.credential_id
        )
    )
    source.credentials.append(
        JobCredential(role=CredentialRole.JUDGE, credential_id=judge.credential_id)
    )
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64
    await session.commit()

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 1, 0)
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    replacement = await session.get(JobSubmission, current.job_id)
    assert replacement is not None
    assert replacement.status is RunStatus.PENDING
    assert "agents" not in replacement.harbor_job_config
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.JUDGE, judge.credential_id)
    ]


async def test_automatic_retry_exhausts_a_capacity_unavailable_slot_at_zero_retries(
    client, session, users
) -> None:
    """182: exhaustion applies to capacity_unavailable the same as every
    other registered reason."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="capacity-unavailable-exhausted")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 0, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source_id = UUID(response.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert (result.evaluated, result.created, result.exhausted) == (1, 0, 1)
    execution = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.job_id == source_id
        )
    )
    assert execution is not None
    assert execution.automatic_retry_decision == "retry_count_exhausted"


async def test_operator_retry_without_reason_codes_retries_every_registered_failure(
    client, session, users
) -> None:
    """182 scope item 3: omitting reason_codes is "retry retryable
    failures" -- every registry-retryable reason present is selected in
    one click, retroactively covering tonight's 14e197cc failures."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        # 194: max_retries=0 is an explicit choice here (the exhausted
        # precondition this test needs), not the platform default anymore.
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="operator-retry-one-click",
            max_retries=0,
            spend_ceiling="0",
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for source_id, reason in zip(
        source_ids, ["capacity_unavailable", "rate_limit"], strict=True
    ):
        source = await session.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = reason
        source.failure_retryable = True
    automatic = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    # The default n_attempts=4 request means each task's one source job
    # backs 4 attempt slots, all evaluated together.
    assert automatic == AutomaticRetryBatchResult(8, 0, 8, 0)

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-one-click",
            "max_replacements": 8,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 8
    assert response.json()["created_count"] == 8

    # 182 finding #5: nothing is retryable now, but a replay of the same
    # key must still return the original result (Macroscope PR 244).
    replay = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-one-click",
            "max_replacements": 8,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["affected_count"] == 8
    assert replay.json()["created_count"] == 8
    assert (
        replay.json()["replacement_job_ids"] == response.json()["replacement_job_ids"]
    )


async def test_operator_retry_without_reason_codes_refuses_when_nothing_is_retryable(
    client, session, users
) -> None:
    """182/445: the one-click default refuses cleanly rather than silently doing
    nothing; since 445 "nothing" means no failed run at all, not a model failure."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-one-click-empty"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-one-click-empty",
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 409, response.text


async def _aws_resolver(selection, *, tasks, **kwargs):
    assert selection.provider == "awsbatch"
    return [
        ("awsbatch", {"resources": {"vcpus": 4, "memory_mib": 8192, "disk_gib": 100}})
        for _ in tasks
    ]


async def test_aws_physical_slots_are_capped_by_the_lane_ceiling(
    client, session, users, monkeypatch, api_app
):
    """Codex security review PR 248: NULL parallelism made a 480-task group with
    n_attempts=8 create 3,840 hosts; the ceiling is GE_AWSBATCH__MAX_GROUP_SLOTS."""
    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _aws_resolver
    )
    dataset_id, tasks = await _benchmark(session, count=2)
    original_services = api_app.state.services
    api_app.state.services = replace(
        original_services,
        settings=original_services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_group_slots=4)}
        ),
    )
    try:
        body = _request(dataset_id, tasks, key="aws-slot-ceiling")
        body["run"].update(
            sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=2
        )
        refused = await client.post("/run-groups", json=body, headers=as_user(USER))
        body["run"].update(n_attempts=1)
        body["idempotency_key"] = "aws-slot-ceiling-fits"
        accepted = await client.post("/run-groups", json=body, headers=as_user(USER))
    finally:
        api_app.state.services = original_services
    assert refused.status_code == 409, refused.text
    assert "8 physical executions" in refused.json()["detail"]
    assert "max_group_slots" in refused.json()["detail"]
    assert accepted.status_code == 202, accepted.text
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .join(RunGroupJob)
        .where(RunGroupJob.group_id == UUID(accepted.json()["group_id"]))
    )
    assert count == 4


async def test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix(
    client, session, users, monkeypatch, api_app
):
    """229d: an oversized request must be refused before the target matrix is
    built or sandboxes are resolved, not merely before jobs are created."""

    async def _resolver_must_not_be_called(*args, **kwargs):
        raise AssertionError(
            "resolve_run_group_sandboxes ran for a request the ceiling refuses"
        )

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        _resolver_must_not_be_called,
    )
    dataset_id, tasks = await _benchmark(session, count=2)
    original_services = api_app.state.services
    api_app.state.services = replace(
        original_services,
        settings=original_services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_group_slots=4)}
        ),
    )
    try:
        body = _request(dataset_id, tasks, key="aws-ceiling-before-expansion")
        body["run"].update(
            sandbox={"provider": "awsbatch"}, agents=["nop", "oracle"], n_attempts=2
        )
        refused = await client.post("/run-groups", json=body, headers=as_user(USER))
    finally:
        api_app.state.services = original_services
    assert refused.status_code == 409, refused.text
    assert "8 physical executions" in refused.json()["detail"]


async def test_aws_explicit_estimate_is_prorated_across_physical_slots(
    client, session, users, monkeypatch
):
    """Codex PR 248: the per-task estimate was copied to every slot, multiplying
    the reserved spend by the fan-out."""
    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _aws_resolver
    )
    dataset_id, tasks = await _benchmark(session, count=2)
    body = _request(dataset_id, tasks, key="aws-prorated-estimate")
    body["run"].update(
        sandbox={"provider": "awsbatch"},
        agents=["nop", "oracle"],
        n_attempts=2,
        estimated_usd=8.0,
    )
    response = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert response.status_code == 202, response.text
    estimates = list(
        await session.scalars(
            sa.select(JobSubmission.estimated_usd)
            .join(RunGroupJob)
            .where(RunGroupJob.group_id == UUID(response.json()["group_id"]))
        )
    )
    assert len(estimates) == 8
    assert all(estimate == pytest.approx(2.0) for estimate in estimates)


@pytest.mark.parametrize("phase,stage", [("agent", "agent"), ("verifier", "grader")])
def test_source_builder_setup_failure_enters_bounded_group_retry(phase, stage):
    from ge_api.services.run_group_retries import _retained_retry_classification
    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        classify_verifier_phase,
    )
    from ge_core.retry_policy import RetryDisposition, SystemErrorKind

    role = "environment" if phase == "agent" else "tests"
    record = {
        "exception_info": {
            "exception_type": "TaskImageBuildSetupError",
            "exception_message": f"{role}: setup failed",
        }
    }
    failure = (
        classify_agent_record(record)
        if phase == "agent"
        else classify_verifier_phase(record, None)
    )
    classification = _retained_retry_classification(
        JobSubmission(
            failure_reason=failure.code,
            failure_stage=stage,
            failure_retryable=failure.retryable,
        )
    )
    assert classification.disposition is RetryDisposition.RETRY_ELIGIBLE
    assert classification.reason is SystemErrorKind.SANDBOX_STARTUP_LOSS


@pytest.mark.parametrize(
    "lineage", ["verified", "historical", "mismatched", "unlinked"]
)
async def test_automatic_grader_retry_launch_keeps_no_key_copy_for_any_lineage(
    client, session, users, tmp_path, lineage
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import JobLogRedactionContext
    from ge_api.services.job_log_redaction import (
        load_job_log_redaction_materials,
        record_job_log_redaction_context,
    )
    from ge_core.adapters.factory import build_services
    from ge_core.models.credential import CredentialMaterial
    from ge_core.ports.runner import JobSpec
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="grader-log-lineage")
    request["run"]["n_attempts"] = 1
    request["run"]["automatic_retry"] = {"max_retries": 2, "spend_ceiling_usd": "0"}
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = "cas:" + "a" * 64
    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert result.created == 1
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    job = await session.get(JobSubmission, current.job_id)
    assert job is not None and job.retry_of_trial_id is None
    services = build_services(Settings(data_dir=tmp_path / "lineage-context"))
    service = JobService(
        async_sessionmaker(bind=session.bind), services, WorkerSettings()
    )
    original = "sk-source-log-context-A9x_Kd3Qw8Ex2mQw8Ex2m"
    judge = "sk-new-judge-context-A9x_Kd3Qw8Ex2mQw8Ex2m"
    if lineage != "historical":
        await record_job_log_redaction_context(
            session, services.secrets, source.job_id, [original]
        )
    if lineage == "mismatched":
        job.retained_output_ref = "cas:" + "b" * 64
        job.harbor_job_config = {
            "source_jobs": [
                {"action": "regrade", "type": "cas", "path": job.retained_output_ref}
            ]
        }
    elif lineage == "unlinked":
        job = JobSubmission(
            job_id=uuid4(),
            task_id=source.task_id,
            submitted_by=source.submitted_by,
            retained_output_ref=source.retained_output_ref,
            harbor_job_config=job.harbor_job_config,
        )
        session.add(job)
        await session.flush()
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config=job.harbor_job_config,
        judge_credential=CredentialMaterial(env={"OPENAI_API_KEY": judge}),
    )

    await service._capture_log_redaction_context(session, job, spec)

    # No lineage inherits a copy any more (2026-09-29); the source's stays readable.
    assert job.log_redaction_by_pattern
    assert not await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobLogRedactionContext)
        .where(JobLogRedactionContext.job_id == job.job_id)
    )
    assert await load_job_log_redaction_materials(
        session, services.secrets, source.job_id
    ) == (None if lineage == "historical" else [original])


def test_sandbox_disk_gb_is_gcpbatch_only_and_bounded() -> None:
    """Ticket 415: a launch may size the gcpbatch boot disk (30..2000 GB, the
    stock image is 30); other lanes take no disk, and the kwargs carry it."""
    import pydantic

    from ge_api.schemas import SandboxSelection

    sized = SandboxSelection(provider="gcpbatch", disk_gb=80)
    assert sized.kwargs()["disk_gb"] == 80
    assert "disk_gb" not in SandboxSelection(provider="gcpbatch").kwargs()
    with pytest.raises(pydantic.ValidationError):
        SandboxSelection(provider="docker", disk_gb=80)
    with pytest.raises(pydantic.ValidationError):
        SandboxSelection(provider="gcpbatch", disk_gb=20)


def test_a_job_row_disk_reaches_runner_kwargs_and_the_fingerprint_only_when_set() -> (
    None
):
    """Ticket 415: the stored `sandbox_disk_gib` rides back to the runner as
    `disk_gb`; the comparison fingerprint names it only when set, so historical
    groups keep their digests."""
    from ge_api.db.tables import JobSubmission

    row = JobSubmission(
        environment="gcpbatch",
        sandbox_project_id="proj",
        sandbox_region="us-east1",
        sandbox_disk_gib=80,
    )
    assert row.environment_kwargs["disk_gb"] == 80
    bare = JobSubmission(
        environment="gcpbatch", sandbox_project_id="proj", sandbox_region="us-east1"
    )
    assert "disk_gb" not in bare.environment_kwargs

    def snapshot(disk: int | None) -> run_groups_service.ExecutionSnapshot:
        return run_groups_service.ExecutionSnapshot(
            targets=(("codex", "openai/gpt-5.5"),),
            credentials=(),
            env=(),
            gateway=None,
            n_attempts=1,
            environment="gcpbatch",
            sandbox_project_id="proj",
            sandbox_region="us-east1",
            sandbox_machine_type=None,
            sandbox_provisioning_model=None,
            sandbox_disk_gb=disk,
        )

    sized = run_groups_service._canonical_environment(snapshot(80), [], [])
    plain = run_groups_service._canonical_environment(snapshot(None), [], [])
    assert sized["disk_gb"] == 80
    assert "disk_gb" not in plain
    assert set(plain) == {
        "provider",
        "project_id",
        "region",
        "machine_type",
        "provisioning_model",
        "task_images",
        "dataset_images",
    }


def test_canonical_intent_drops_an_unset_disk_and_keeps_a_named_one() -> None:
    """Ticket 415: `sandbox.disk_gb: null` never enters the request digest, so a
    replay of a pre-415 group still matches; a named disk is intent."""
    dataset_id = str(uuid4())

    def request(sandbox: dict) -> RunGroupSubmitRequest:
        return RunGroupSubmitRequest.model_validate(
            {
                "dataset_id": dataset_id,
                "selection": {"mode": "all"},
                "idempotency_key": "k",
                "run": {"agents": ["codex"], "sandbox": sandbox},
            }
        )

    plain = run_groups_service._canonical_run_intent(request({"provider": "gcpbatch"}))
    assert plain["run"]["sandbox"]["provider"] == "gcpbatch"
    assert "disk_gb" not in plain["run"]["sandbox"]
    sized = run_groups_service._canonical_run_intent(
        request({"provider": "gcpbatch", "disk_gb": 80})
    )
    assert sized["run"]["sandbox"]["disk_gb"] == 80


async def test_a_task_whose_publish_started_is_held_while_its_siblings_launch(
    client, session, users, monkeypatch
) -> None:
    """422 router wiring: one task's held entry never blocks the group, and
    only that task's children carry the publish markers."""
    from ge_api.services.sandbox import ImagePublishPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        assert len(tasks) == 2
        return [
            ("gcpbatch", {}),
            ImagePublishPending(
                dataset="example",
                workflow_id="dataset-images/plain/example",
                run_id="run-7",
                environment_kwargs={},
            ),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-held-task")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    held: dict[UUID, bool] = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.status is RunStatus.PENDING
        assert job.environment == "gcpbatch"
        held.setdefault(job.task_id, job.wait_reason == "image_publish")
        assert held[job.task_id] == (job.wait_reason == "image_publish")
    assert held == {tasks[0].task_id: False, tasks[1].task_id: True}


# --- 427: defer the gcpbatch registry liveness probe to the worker ----------


async def test_group_refuses_a_deferred_liveness_task_with_a_different_plan(
    client, session, users, monkeypatch
) -> None:
    """427 controller review: a liveness-deferred task skips the router's plan
    check, and the service-level check on created jobs still refuses a mix."""
    from ge_api.services.sandbox import SandboxPreflightPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        return [
            ("gcpbatch", {"project_id": "project-a", "region": "us-east1"}),
            SandboxPreflightPending(
                environment_kwargs={"project_id": "project-b", "region": "us-east1"}
            ),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-deferred-divergent")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "child jobs resolved to different execution plans"
    )


async def test_a_deferred_liveness_task_is_held_while_its_siblings_launch(
    client, session, users, monkeypatch
) -> None:
    """427 router wiring: a task whose registry mapping is unverified never
    blocks the group, and only that task's children carry the preflight-hold
    marker; a sibling that resolved cleanly launches normally."""
    from ge_api.services.sandbox import SandboxPreflightPending

    dataset_id, tasks = await _benchmark(session, count=2)
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])

    async def sandboxes(_selection, *, tasks, **_kwargs):
        assert len(tasks) == 2
        return [
            ("gcpbatch", {}),
            SandboxPreflightPending(environment_kwargs={}),
        ]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-deferred-task")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    held: dict[UUID, bool] = {}
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.status is RunStatus.PENDING
        assert job.environment == "gcpbatch"
        held.setdefault(job.task_id, job.wait_reason == "sandbox_preflight")
        assert held[job.task_id] == (job.wait_reason == "sandbox_preflight")
        # 427 Codex: the hold is a stage, never a run error.
        assert job.last_error is None
    assert held == {tasks[0].task_id: False, tasks[1].task_id: True}
    stages = {child["task_id"]: child["stage"] for child in response.json()["children"]}
    assert stages[str(tasks[0].task_id)] is None
    assert stages[str(tasks[1].task_id)] == "checking_images"


async def test_gcpbatch_submit_returns_promptly_with_a_slow_registry_liveness_probe(
    client, session, users, api_app, monkeypatch, tmp_path
) -> None:
    """427 red-then-green: before this ticket, the request called
    `image_liveness` inline and blocked on it (`_SUBMIT_PROBES`, up to 30s a
    call, ~76s observed with several stacked calls). Now the registry probe
    never runs in the request at all -- the liveness the test wires up sleeps
    20s and the POST still returns in well under 2s, because the group is
    accepted with the liveness check deferred to the worker's claim tick."""
    import time
    from unittest.mock import AsyncMock

    dataset_id, tasks = await _benchmark(session, count=1)
    task = tasks[0]
    task.runtime_verifier_environment_mode = "separate"
    task.runtime_has_explicit_steps = False
    # Pre-set so submit skips `runtime_from_storage` (a different read path
    # than the `materialise_bundle` this test stubs); `root is not None`
    # below re-derives the real value from the task.toml this test writes.
    task.runtime_image_references = ["worker-image:latest"]
    (tmp_path / "task.toml").write_text(
        'schema_version = "1.4"\n'
        '[task]\nname = "t"\nversion = "1.0.0"\ndescription = "d"\n'
        "authors = []\nkeywords = []\n[metadata]\n"
        '[environment]\ndocker_image = "worker-image:latest"\n'
    )
    monkeypatch.setattr(
        "ge_api.services.sandbox.materialise_bundle",
        AsyncMock(return_value=tmp_path),
    )
    session.add(
        EnvironmentImage(
            reference="worker-image:latest",
            repository="registry.example/worker-image",
            tag="latest",
            registry_host="registry.example",
            resolved_digest="sha256:" + "c" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.commit()
    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    # The estate (project/region/bucket/...) is deployment configuration
    # orthogonal to 427's liveness-probe deferral; bypassed the same way
    # test_sandbox_preflight.py isolates it for this exact code path.
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )

    liveness_calls: list[set[str]] = []

    async def slow_liveness(refs: set[str]) -> set[str]:
        liveness_calls.append(refs)
        await asyncio.sleep(20)
        return set()

    api_app.state.image_liveness = slow_liveness
    try:
        request = _request(dataset_id, tasks, key="gcpbatch-slow-liveness")
        request["run"]["sandbox"] = {"provider": "gcpbatch"}

        started = time.monotonic()
        response = await client.post("/run-groups", json=request, headers=as_user(USER))
        elapsed = time.monotonic() - started

        assert response.status_code == 202, response.text
        assert elapsed < 2.0, f"submit took {elapsed:.1f}s, expected under 2s"
        assert liveness_calls == []
        [child] = response.json()["children"]
        assert child["stage"] == "checking_images"
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        assert job.wait_reason == "sandbox_preflight"
    finally:
        api_app.state.image_liveness = None


# --- 429: user-set max concurrency for a subscription-routed run -----------


async def test_run_group_stores_and_returns_its_max_concurrency(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="subscription-cap")
    request["run"]["max_concurrency"] = 3

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    group = response.json()
    assert group["max_concurrency"] == 3

    stored = await session.get(RunGroup, UUID(group["group_id"]))
    assert stored is not None
    assert stored.max_concurrency == 3

    read = await client.get(f"/run-groups/{group['group_id']}", headers=as_user(USER))
    assert read.status_code == 200
    assert read.json()["max_concurrency"] == 3


async def test_run_group_omits_max_concurrency_by_default(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)

    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="no-cap"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["max_concurrency"] is None
    stored = await session.get(RunGroup, UUID(response.json()["group_id"]))
    assert stored is not None
    assert stored.max_concurrency is None


def test_an_unset_max_concurrency_keeps_the_pre_upgrade_intent_digest() -> None:
    """Codex (PR 433): a null cap must not change an older request's digest."""
    body = RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(uuid4()),
            "selection": {"mode": "all"},
            "idempotency_key": "cap-digest",
            "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
        }
    )
    assert (
        "max_concurrency" not in run_groups_service._canonical_run_intent(body)["run"]
    )
    capped = body.model_copy(
        update={"run": body.run.model_copy(update={"max_concurrency": 2})}
    )
    assert (
        run_groups_service._canonical_run_intent(capped)["run"]["max_concurrency"] == 2
    )


async def test_run_group_refuses_a_non_positive_max_concurrency(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="bad-cap")
    request["run"]["max_concurrency"] = 0

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422, response.text


async def test_a_max_concurrency_past_the_column_range_is_refused_not_a_500(
    client, session, users
) -> None:
    """Codex P2 (PR 433): `RunGroup.max_concurrency` is a 32-bit INTEGER, so a
    larger value used to pass validation and fail as a numeric overflow."""
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="subscription-cap-overflow")
    request["run"]["max_concurrency"] = 2_147_483_648

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 422, response.text


async def test_every_declaration_of_the_operator_retry_reasons_agrees(session) -> None:
    """Review finding 11 (445): the set lived in four places and the ORM literal had
    already drifted. Core declares it once; the API enum and the live database
    constraint are held to it here, the web list in `run-groups-client.test.ts`."""
    import re

    from ge_api.schemas import OperatorRetryReason
    from ge_core.retry_policy import OPERATOR_RETRYABLE_SYSTEM_ERRORS

    declared = [kind.value for kind in OPERATOR_RETRYABLE_SYSTEM_ERRORS]
    assert [reason.value for reason in OperatorRetryReason] == declared
    definition = await session.scalar(
        sa.text(
            "select pg_get_constraintdef(oid) from pg_constraint where conname = "
            "'ck_run_group_operator_retry_reasons_reason_retryable'"
        )
    )
    assert sorted(re.findall(r"'([a-z0-9_]+)'", definition)) == sorted(declared)


async def _versioned_codex_launch(client, session, fake_catalogs, *, enabled: bool):
    """A codex API-key launch, with codex releases cataloged and the switch set."""
    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    fake_catalogs(codex=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])])
    dataset_id, tasks = await _benchmark(session, count=2)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "harness versions",
            "secret": "sk-proj-" + "H4rnV3r" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    now = datetime.now(UTC)
    for version, days_old in (("0.156.1", 1), ("0.155.0", 6), ("0.154.0", 14)):
        session.add(
            HarnessReleaseRow(
                harness="codex",
                version=version,
                published_at=now - timedelta(days=days_old),
                source="npm",
                first_seen_at=now,
                last_seen_at=now,
            )
        )
    await session.flush()
    services = client._transport.app.state.services  # type: ignore[attr-defined]
    client._transport.app.state.services = replace(  # type: ignore[attr-defined]
        services,
        settings=services.settings.model_copy(
            update={"harness_versions_enabled": enabled}
        ),
    )

    def request(key: str, **top: object) -> dict:
        run = top.pop("run", {})
        return {
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks],
            },
            "idempotency_key": key,
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {"provider": "docker"},
                **run,
            },
            **top,
        }

    return request


async def _children(session, response) -> list[JobSubmission]:
    children = []
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        children.append(job)
    return children


async def test_a_launch_with_no_pick_freezes_the_newest_release_for_every_child(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    created = await client.post(
        "/run-groups", json=request("freeze-newest"), headers=as_user(USER)
    )

    assert created.status_code == 202, created.text
    children = await _children(session, created)
    assert len(children) == 2
    assert all(
        child.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.156.1"}
        for child in children
    )
    target = await session.get(RunGroupTarget, (UUID(created.json()["group_id"]), 0))
    assert target is not None
    assert target.harness_version == "0.156.1"


async def test_a_picked_version_runs_and_separates_the_cohort(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    newest = await client.post(
        "/run-groups", json=request("pick-newest"), headers=as_user(USER)
    )
    older = await client.post(
        "/run-groups",
        json=request("pick-older", run={"harness_versions": {"codex": "0.155.0"}}),
        headers=as_user(USER),
    )

    assert older.status_code == 202, older.text
    (child, *_) = await _children(session, older)
    assert child.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.155.0"}
    assert (
        older.json()["comparison_fingerprint"]
        != newest.json()["comparison_fingerprint"]
    )


async def test_a_version_outside_the_catalog_is_refused_before_any_job(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups",
        json=request(
            "pick-evil", run={"harness_versions": {"codex": "0.156.1; curl evil"}}
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "not a cataloged codex release" in refused.text
    assert (await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))) == 0


async def test_while_versions_are_off_a_launch_is_unpinned(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=False
    )

    created = await client.post(
        "/run-groups", json=request("versions-off"), headers=as_user(USER)
    )
    picked = await client.post(
        "/run-groups",
        json=request(
            "versions-off-pick", run={"harness_versions": {"codex": "0.155.0"}}
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    (child, *_) = await _children(session, created)
    assert "kwargs" not in child.harbor_job_config["agents"][0]
    target = await session.get(RunGroupTarget, (UUID(created.json()["group_id"]), 0))
    assert target is not None and target.harness_version is None
    assert picked.status_code == 409, picked.text
    assert "not enabled" in picked.text


def _comparison(request, key: str, *runs: dict) -> dict:
    """A comparison body built from the single-group fixture's shared fields."""
    first = request(key)
    return {
        "dataset_id": first["dataset_id"],
        "selection": first["selection"],
        "idempotency_key": key,
        "runs": [request(key, run=run)["run"] for run in runs],
    }


async def _group_count(session) -> int:
    return await session.scalar(sa.select(sa.func.count(RunGroup.group_id))) or 0


async def test_a_comparison_creates_every_sibling_under_one_comparison_id(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    groups = created.json()["groups"]
    assert len(groups) == 2
    assert {group["comparison_id"] for group in groups} == {
        created.json()["comparison_id"]
    }
    assert [group["targets"][0]["harness_version"] for group in groups] == [
        "0.156.1",
        "0.154.0",
    ]


async def test_a_refused_sibling_launches_no_group_at_all(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-refused",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.153.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "compared version 2" in refused.json()["detail"]
    assert await _group_count(session) == 0
    assert (await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))) == 0


async def test_a_replayed_comparison_returns_the_same_groups(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    body = _comparison(
        request,
        "compare-replay",
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.154.0"}},
    )

    first = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(USER)
    )
    again = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(USER)
    )

    assert again.status_code == 202, again.text
    assert again.json()["comparison_id"] == first.json()["comparison_id"]
    assert [group["group_id"] for group in again.json()["groups"]] == [
        group["group_id"] for group in first.json()["groups"]
    ]
    assert await _group_count(session) == 2


async def test_a_comparison_whose_keys_were_partly_used_is_refused(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    single = await client.post(
        "/run-groups",
        json=request(
            "compare-partial:0", run={"harness_versions": {"codex": "0.156.1"}}
        ),
        headers=as_user(USER),
    )
    assert single.status_code == 202, single.text

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-partial",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "another run intent" in refused.json()["detail"]
    assert await _group_count(session) == 1


async def test_two_identical_compared_versions_are_refused(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        # A "Newest" card and an explicit pick of the newest release are one run.
        json=_comparison(
            request, "compare-same", {}, {"harness_versions": {"codex": "0.156.1"}}
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "identical" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_a_comparison_must_change_a_harness_release(
    client, session, users, fake_catalogs
) -> None:
    """Code review 64bb60d71: one release under two settings is not a version A/B."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-same-release",
            {"harness_versions": {"codex": "0.156.1"}, "n_attempts": 1},
            {"harness_versions": {"codex": "0.156.1"}, "n_attempts": 2},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "compared version 2 runs the same harness releases as an earlier one"
    )
    assert await _group_count(session) == 0


async def test_compared_versions_must_share_one_lane(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-lanes",
            {"harness_versions": {"codex": "0.156.1"}},
            {
                "harness_versions": {"codex": "0.154.0"},
                "sandbox": {"provider": "gcpbatch"},
            },
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "one lane" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_compared_versions_must_share_one_sandbox_so_it_resolves_once(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-disks",
            {
                "harness_versions": {"codex": "0.156.1"},
                "sandbox": {"provider": "gcpbatch", "disk_gb": 50},
            },
            {
                "harness_versions": {"codex": "0.154.0"},
                "sandbox": {"provider": "gcpbatch", "disk_gb": 60},
            },
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "one lane and sandbox" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_the_concurrency_cap_is_the_comparison_total(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-cap",
            {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 5},
            {"harness_versions": {"codex": "0.154.0"}, "max_concurrency": 5},
            {"harness_versions": {"codex": "0.155.0"}, "max_concurrency": 5},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert [group["max_concurrency"] for group in created.json()["groups"]] == [
        1,
        1,
        1,
    ]


@pytest.mark.parametrize("field", ["max_concurrency", "parallelism"])
async def test_a_cap_below_the_version_count_is_refused_not_multiplied(
    client, session, users, fake_catalogs, field
) -> None:
    """Code review 64bb60d71: a total of 1 over 2 versions would run 2 at once."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    # Parallelism is a batch-lane setting; the refusal comes before any lane check.
    lane = {"sandbox": {"provider": "awsbatch"}} if field == "parallelism" else {}

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            f"compare-low-{field}",
            {"harness_versions": {"codex": "0.156.1"}, field: 1} | lane,
            {"harness_versions": {"codex": "0.154.0"}, field: 1} | lane,
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        f"a {field} of 1 cannot be shared across 2 compared versions; "
        "raise it or compare fewer versions"
    )
    assert await _group_count(session) == 0


def test_a_comparison_holds_at_most_four_versions_in_its_one_transaction() -> None:
    """Code review 64bb60d71: every version's fan-out shares one held transaction."""
    body = {
        "dataset_id": str(uuid4()),
        "selection": {"mode": "all"},
        "idempotency_key": "compare-many",
    }
    run = {"agents": ["codex"], "sandbox": {"provider": "docker"}}

    assert len(RunGroupComparisonSubmitRequest(**body, runs=[run] * 4).runs) == 4
    with pytest.raises(ValueError, match="at most 4 items"):
        RunGroupComparisonSubmitRequest(**body, runs=[run] * 5)


async def test_newest_is_resolved_once_for_the_whole_comparison(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    from ge_api.db.tables.harness_releases import HarnessReleaseRow
    from ge_api.services import harness_releases

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    real_newest = harness_releases.newest_release
    calls = 0

    async def newest_moves(session, harness):
        # A sync landing mid-request would move "newest" between siblings.
        nonlocal calls
        calls += 1
        if calls > 1:
            return await session.scalar(
                sa.select(HarnessReleaseRow).where(
                    HarnessReleaseRow.harness == harness,
                    HarnessReleaseRow.version == "0.155.0",
                )
            )
        return await real_newest(session, harness)

    monkeypatch.setattr(harness_releases, "newest_release", newest_moves)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-newest-once",
            {"harness_versions": {"codex": "0.154.0"}},
            {},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert [
        group["targets"][0]["harness_version"] for group in created.json()["groups"]
    ] == ["0.154.0", "0.156.1"]
    assert calls == 1


async def test_newest_resolves_once_across_target_and_agent_form_versions(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Codex, PR 499: an agents-only harness beside an exact-target version still
    resolves newest once for the whole comparison."""
    from ge_api.db.tables.harness_releases import HarnessReleaseRow
    from ge_api.services import harness_releases

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    now = datetime.now(UTC)
    session.add(
        HarnessReleaseRow(
            harness="claude-code",
            version="2.1.280",
            published_at=now,
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    await session.flush()
    real_newest = harness_releases.newest_release
    looked_up: list[str] = []

    async def counted(session, harness):
        looked_up.append(harness)
        return await real_newest(session, harness)

    monkeypatch.setattr(harness_releases, "newest_release", counted)
    exact = {
        "agents": [],
        "models": None,
        "targets": [{"harness": "codex", "provider_model_id": "openai/gpt-5.4-mini"}],
    }
    both = {"agents": ["claude-code", "codex"]}

    await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-mixed-forms",
            exact | {"harness_versions": {"codex": "0.154.0"}},
            both | {"harness_versions": {"codex": "0.155.0"}},
            both | {"harness_versions": {"codex": "0.156.1"}},
        ),
        headers=as_user(USER),
    )

    assert looked_up.count("claude-code") == 1


async def test_a_comparison_reads_its_groups_in_one_batch(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review, PR 499: one batched read for every sibling, not one per sibling."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    batches: list[int] = []
    real_reads = run_groups_service._run_group_reads

    async def counted(session, groups):
        batches.append(len(groups))
        return await real_reads(session, groups)

    monkeypatch.setattr(run_groups_service, "_run_group_reads", counted)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-batch-read",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert batches == [2]


async def test_reading_several_groups_costs_the_same_statements_as_one(
    client, session, users, fake_catalogs
) -> None:
    """Code review 64bb60d71: a cold batched read does not grow with the group count."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-cold-read",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    ids = [UUID(group["group_id"]) for group in created.json()["groups"]]
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    statements: list[str] = []

    def count(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        session.expunge_all()
        one = await run_groups_service.read_run_groups(session, ids[:1], principal)
        single = len(statements)
        statements.clear()
        session.expunge_all()
        both = await run_groups_service.read_run_groups(session, ids, principal)
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)

    assert [group.group_id for group in one] == ids[:1]
    assert [group.group_id for group in both] == ids
    assert len(statements) == single


async def test_a_comparison_preflights_a_shared_credential_once(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review, PR 499: the credential refresh and probe run once per request."""
    from ge_api.services import credentials as credentials_service

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    refreshed: list[list[UUID]] = []
    real_refresh = credentials_service.preflight_refresh

    async def counted(session, store, *, credential_ids, **kwargs):
        refreshed.append(list(credential_ids))
        return await real_refresh(
            session, store, credential_ids=credential_ids, **kwargs
        )

    monkeypatch.setattr(credentials_service, "preflight_refresh", counted)

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-one-probe",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert len(refreshed) == 1


async def test_a_comparison_resolves_sandboxes_once_and_never_before_a_refusal(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review, PR 499: resolution can start an image publish, so it runs once,
    after every compared version passed its checks."""
    from ge_api.routers import run_groups as run_groups_router

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    resolutions: list[int] = []
    real_resolve = run_groups_router.resolve_run_group_sandboxes

    async def counted(sandbox, **kwargs):
        resolutions.append(len(kwargs["tasks"]))
        return await real_resolve(sandbox, **kwargs)

    monkeypatch.setattr(run_groups_router, "resolve_run_group_sandboxes", counted)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-refused-late",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}, "credential_id": str(uuid4())},
        ),
        headers=as_user(USER),
    )
    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"].startswith("compared version 2: no credential")
    assert resolutions == []

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-resolve-once",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    assert resolutions == [2]


async def test_a_refusal_during_a_later_versions_fan_out_rolls_back_the_earlier_one(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review 834a36f00: version 1's rows exist when version 2 refuses."""
    from ge_api.routers import run_groups as run_groups_router

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    real_submit = run_groups_router.submit_task_job
    calls = 0

    async def refuse_third(*args, **kwargs):
        # Two tasks per version: the third submission is version 2's first job.
        nonlocal calls
        calls += 1
        if calls == 3:
            raise JobSubmissionRefused("the route refused this job")
        return await real_submit(*args, **kwargs)

    monkeypatch.setattr(run_groups_router, "submit_task_job", refuse_third)
    jobs_before = await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))

    async def rolled_back_on_refusal():
        # The suite's session never rolls back; this one does, as get_session does.
        savepoint = await session.begin_nested()
        try:
            yield session
        except Exception:
            await savepoint.rollback()
            raise

    app = client._transport.app  # type: ignore[attr-defined]
    monkeypatch.setitem(app.dependency_overrides, get_session, rolled_back_on_refusal)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-late-refusal",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "compared version 2: the route refused this job"
    assert calls == 3
    assert await _group_count(session) == 0
    assert (
        await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))
        == jobs_before
    )


async def test_a_comparisons_versions_share_one_aws_slot_ceiling(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review 08ce6138a: two versions of 2 slots each fit a ceiling of 3 alone
    but not together, so the ceiling binds their sum."""
    _stub_lane_reasons(monkeypatch, "awsbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _aws_resolver
    )
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.services = replace(
        app.state.services,
        settings=app.state.services.settings.model_copy(
            update={"awsbatch": AwsBatchSettings(max_group_slots=3)}
        ),
    )
    aws = {"sandbox": {"provider": "awsbatch"}}

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-aws-slots",
            {"harness_versions": {"codex": "0.156.1"}} | aws,
            {"harness_versions": {"codex": "0.154.0"}} | aws,
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "4 physical executions" in refused.json()["detail"]
    assert "max_group_slots" in refused.json()["detail"]
    assert await _group_count(session) == 0


async def test_a_replay_that_leaves_out_a_version_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """Codex, PR 499: the left-out version still runs, so this is a new intent."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    runs = (
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.155.0"}},
        {"harness_versions": {"codex": "0.154.0"}},
    )
    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "compare-three", *runs),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    shortened = await client.post(
        "/run-groups/comparisons",
        json=_comparison(request, "compare-three", *runs[:2]),
        headers=as_user(USER),
    )

    assert shortened.status_code == 409, shortened.text
    assert shortened.json()["detail"] == "idempotency key belongs to another run intent"


async def test_compared_versions_must_carry_the_same_cap_total(
    client, session, users, fake_catalogs
) -> None:
    """Codex, PR 499: a version with no cap beside a capped one would run unbounded."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-uneven-cap",
            {"harness_versions": {"codex": "0.156.1"}, "max_concurrency": 4},
            {"harness_versions": {"codex": "0.154.0"}},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "compared versions must share one max_concurrency total"
    )
    assert await _group_count(session) == 0


async def test_a_comparison_resolves_its_sandbox_under_any_versions_gateway(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Code review 834a36f00: resolution alone refuses an unreachable gateway, so it
    must see the gateway even when only a later version routes through it."""
    from ge_api.routers import run_groups as run_groups_router

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    services = client._transport.app.state.services  # type: ignore[attr-defined]
    client._transport.app.state.services = replace(  # type: ignore[attr-defined]
        services, gateway_route_lifecycle=object()
    )
    gateways: list[str | None] = []

    async def stop(_sandbox, **kwargs):
        gateways.append(kwargs["gateway"])
        raise RunGroupRefused("gateway address meter is not reachable")

    monkeypatch.setattr(run_groups_router, "resolve_run_group_sandboxes", stop)

    refused = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "compare-later-gateway",
            {"harness_versions": {"codex": "0.156.1"}},
            {"harness_versions": {"codex": "0.154.0"}, "gateway": "litellm"},
        ),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert gateways == ["litellm"]
    assert await _group_count(session) == 0


async def test_the_single_group_request_no_longer_takes_a_comparison_id(
    client, session, users, fake_catalogs
) -> None:
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )

    refused = await client.post(
        "/run-groups",
        json=request("single-comparison", comparison_id=str(uuid4())),
        headers=as_user(USER),
    )

    assert refused.status_code == 422, refused.text
    assert await _group_count(session) == 0


async def test_a_retry_runs_the_frozen_version_after_a_newer_release_lands(
    client, session, users, fake_catalogs
) -> None:
    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True
    )
    created = await client.post(
        "/run-groups",
        json=request(
            "retry-frozen",
            run={"automatic_retry": {"max_retries": 1, "spend_ceiling_usd": "5.00"}},
        ),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    (source, *_) = await _children(session, created)
    session.add(
        HarnessReleaseRow(
            harness="codex",
            version="0.157.0",
            published_at=datetime.now(UTC),
            source="npm",
            first_seen_at=datetime.now(UTC),
            last_seen_at=datetime.now(UTC),
        )
    )
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()

    scheduled = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert scheduled.created >= 1
    replacements = list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.task_id == source.task_id,
                JobSubmission.job_id != source.job_id,
            )
        )
    )
    assert replacements
    assert all(
        job.harbor_job_config["agents"][0]["kwargs"] == {"version": "0.156.1"}
        for job in replacements
    )


async def test_a_gcpbatch_only_deployment_refuses_a_docker_group_before_it_exists(
    client, api_app, session, users, monkeypatch
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    allow_only_lanes(api_app, "gcpbatch")
    probed: list[str] = []

    async def daemon() -> None:
        probed.append("docker")

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", daemon)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="gcpbatch-only"),
        headers=as_user(USER),
    )
    groups = await client.get(
        "/run-groups", params={"dataset_id": str(dataset_id)}, headers=as_user(USER)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )
    assert probed == []
    assert groups.json()["items"] == []


async def test_lane_readiness_names_the_deployment_allowlist(
    client, api_app, monkeypatch
) -> None:
    allow_only_lanes(api_app, "gcpbatch")
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *_args, **_kwargs: [],
    )

    lanes = _lanes(await client.get("/run-groups/readiness", headers=as_user(USER)))

    assert lanes["docker"]["ready"] is False
    assert lanes["docker"]["reason"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )
    assert lanes["awsbatch"]["reason"] == (
        "this deployment launches trials only on gcpbatch, not awsbatch"
    )
    assert "this deployment" not in (lanes["gcpbatch"]["reason"] or "")


async def test_an_operator_retry_of_a_docker_group_is_refused_off_the_allowed_lanes(
    client, api_app, session, users
) -> None:
    """Review P2: the retry cloned the laptop-era docker lane past the allowlist."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-docker-lane"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None and source.environment == "docker"
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()
    allow_only_lanes(api_app, "gcpbatch")

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-docker-lane",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user("dev-admin"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "this deployment launches trials only on gcpbatch, not docker"
    )


async def test_a_dev_cannot_retry_a_group_another_user_launched_when_hosted(
    client, api_app, session, users
) -> None:
    """Review residual risk: replacements run on the submitter's credentials, so a
    dev retrying someone else's group would spend their keys."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-cross-user"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "bundle_unavailable"
    source.failure_retryable = True
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/retry",
        json={
            "idempotency_key": "operator-retry-cross-user-dev",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
            "spend_ceiling_usd": "1.00",
        },
        headers=as_user("dev-dev"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "only the owner retries a run group someone else launched"
    )
