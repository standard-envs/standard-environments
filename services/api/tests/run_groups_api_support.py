"""Shared helpers for the test_run_groups_api_* suites (Ticket 154)."""

from __future__ import annotations

import copy
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Job,
    JobModelRoute,
    JobModelTarget,
    JobSubmission,
    RunGroup,
    Task,
    Trial,
    TrialReward,
    UserCredential,
)
from ge_api.services import run_group_lanes as _run_group_lanes
from ge_api.services import run_group_retries as _run_group_retries
from ge_api.services.run_group_retries import (
    AttemptRetryPolicy,
)
from ge_api.testing import as_user
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.model_gateway import GatewayKind
from ge_core.ports.runner import RunStatus

USER = "dev-contributor"


#: The real probe, captured before conftest's autouse fixture stubs it.
_REAL_REQUIRE_LOCAL_DOCKER = _run_group_lanes.require_local_docker


class _RetryGatewayLifecycle:
    gateway_id = "https://gateway.example"

    def secret_ref(self, job_id: UUID) -> str:
        return f"secret://gateway/{job_id}"


def _retry_policy(max_retries: int, spend_ceiling: str) -> AttemptRetryPolicy:
    return AttemptRetryPolicy(max_retries, Decimal(spend_ceiling))


async def create_run_group_attempt_replacement(session: AsyncSession, *args, **kwargs):
    """The service on what the test has written so far: production calls it on a
    fresh session, after the source's failure was committed by another one."""
    await session.flush()
    return await _run_group_retries.create_run_group_attempt_replacement(
        session, *args, **kwargs
    )


async def schedule_automatic_run_group_retries(session: AsyncSession, *args, **kwargs):
    """The scheduler on what the test has written so far: the worker commits a
    job's failure before it schedules, and sweeps on a fresh session."""
    await session.flush()
    return await _run_group_retries.schedule_automatic_run_group_retries(
        session, *args, **kwargs
    )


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
    evidence: dict[str, str] | None = None,
    reward_status: RewardStatus = RewardStatus.SCORED,
) -> None:
    """Finish every child with one trial per slot, each with its primary `reward`
    row as ingest writes it (scored unless *reward_status* says otherwise)."""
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
            trial_id = uuid4()
            session.add(
                Trial(
                    trial_id=trial_id,
                    job_id=job_id,
                    trial_name=f"receipt-{job_id}-{ordinal}",
                    task_id=task.task_id,
                    task_name=task.name,
                    task_digest=task.digest,
                    agent_name="nop",
                    submitted_by=group["submitted_by"],
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload=evidence
                    or {"_ge_evidence_authority": "host_attested"},
                    finished_at=datetime.now(UTC),
                )
            )
            scored = reward_status is RewardStatus.SCORED
            session.add(
                TrialReward(
                    trial_id=trial_id,
                    dimension="reward",
                    value=1.0 if scored else None,
                    status=reward_status,
                    error=None if scored else "verifier failed",
                    kind=None if scored else "verifier_error",
                )
            )
    await session.commit()


def _lanes(response) -> dict[str, dict]:
    return {lane["provider"]: lane for lane in response.json()["lanes"]}


def _stub_lane_reasons(monkeypatch, provider: str, reasons: list[str]) -> None:
    """233c-2b: swap one lane's readiness for a fixed answer, everything
    else (slot_ceiling, images, ...) untouched."""

    async def readiness(_services, _session) -> list[str]:
        return reasons

    original = _run_group_lanes.lane_for
    stub = replace(original(provider), readiness=readiness)

    def fake_lane_for(candidate: str):
        """The stubbed lane for *provider*, every other lane unchanged."""
        return stub if candidate == provider else original(candidate)

    # `remote_lane_reasons` resolves lanes in its own module, for jobs and groups.
    monkeypatch.setattr("ge_api.services.run_group_lanes.lane_for", fake_lane_for)


async def _bare_sandboxes(_selection, *, tasks, **_kwargs):
    return [("gcpbatch", {}) for _task in tasks]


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


async def _listed_codex(
    session, credential_id: str, *, version: str = "0.156.1", slugs: list
) -> None:
    """The codex models the main VM listed for this sign-in at `version`."""
    from ge_api.db.tables import UserCredential
    from ge_api.testing import seed_cli_listing

    credential = await session.get(UserCredential, UUID(credential_id))
    await seed_cli_listing(
        session, credential, harness="codex", version=version, slugs=slugs
    )


async def _versioned_codex_launch(
    client, session, fake_catalogs, *, enabled: bool, count: int = 2
):
    """A codex API-key launch over `count` tasks, releases cataloged, switch set."""
    from ge_api.db.tables.harness_releases import HarnessReleaseRow

    del fake_catalogs  # codex lists are the sign-in's stored rows, seeded below
    dataset_id, tasks = await _benchmark(session, count=count)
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
    for version in ("0.156.1", "0.155.0", "0.154.0"):
        await _listed_codex(
            session,
            credential.json()["credential_id"],
            version=version,
            slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
        )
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
                "agent_options": {"reasoning_effort": "high"},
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
