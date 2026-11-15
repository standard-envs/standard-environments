"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    _REAL_REQUIRE_LOCAL_DOCKER,
    USER,
    _bare_sandboxes,
    _benchmark,
    _digest,
    _finish_with_receipt_evidence,
    _ingest_failed_source,
    _lanes,
    _request,
    _request_with_retry,
    _retry_policy,
    _retry_state,
    _stub_lane_reasons,
    create_run_group_attempt_replacement,
    schedule_automatic_run_group_retries,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    EnvironmentImage,
    Job,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupOperatorRetryReason,
    RunGroupOperatorRetryRequest,
    RunGroupTarget,
    RunGroupTask,
    TaskEnvironmentImage,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import RunGroupSubmitRequest
from ge_api.services import run_groups as run_groups_service
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_retries import (
    AutomaticRetryBatchResult,
)
from ge_api.services.run_groups import (
    RunGroupRefused,
    canonical_run_group_digest,
)
from ge_api.testing import as_user, drain_score_queue
from ge_core.config import Settings
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    RetryClassification,
    RetryDisposition,
    RetryScheduleReason,
    SystemErrorKind,
    decide_retry_schedule,
)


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
    assert [
        (child["task_name"], child["task_version"]) for child in group["children"]
    ] == [(f"{task.org}/{task.name}", task.version) for task in tasks[:3]]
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
    """248: the launcher renders the registry, one row per lane in order."""
    from ge_api.services.run_group_lanes import EXECUTION_LANES

    response = await client.get("/run-groups/readiness", headers=as_user(USER))

    assert response.status_code == 200
    lanes = response.json()["lanes"]
    assert [lane["provider"] for lane in lanes] == [
        lane.provider for lane in EXECUTION_LANES
    ]
    # 415: only the VM-booting lane offers a boot disk size.
    assert _lanes(response)["gcpbatch"]["sizes_boot_disk"] is True
    assert _lanes(response)["docker"]["sizes_boot_disk"] is False
    assert all("supports_parallelism" not in lane for lane in lanes)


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


class _HangingProbe:
    """`docker info` that answers only once it has been killed."""

    returncode = None
    killed = False
    reaped = False

    async def communicate(self) -> tuple[bytes, bytes]:
        """Block until killed, as a probe waiting on an unresponsive daemon does."""
        while not self.killed:
            await asyncio.sleep(0.001)
        return b"", b""

    def kill(self) -> None:
        """Record the kill and let communicate and wait return."""
        self.killed = True

    async def wait(self) -> int:
        """Return once killed, and record that the caller waited for the exit."""
        while not self.killed:
            await asyncio.sleep(0.001)
        self.reaped = True
        return -9


def _hang_the_docker_probe(monkeypatch) -> _HangingProbe:
    """Make the Docker CLI resolve and start a probe that never answers."""
    probe = _HangingProbe()

    async def hanging_cli(*_args, **_kwargs) -> _HangingProbe:
        """Stand in for create_subprocess_exec and hand back the hanging probe."""
        return probe

    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.shutil.which",
        lambda *_args, **_kwargs: "docker",
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.asyncio.create_subprocess_exec", hanging_cli
    )
    return probe


async def test_slow_docker_daemon_refuses_as_not_responding_and_kills_the_probe(
    client, monkeypatch
) -> None:
    """A probe that outlives its deadline is a slow daemon, not a broken CLI."""
    probe = _hang_the_docker_probe(monkeypatch)
    monkeypatch.setattr("ge_api.services.run_group_lanes._DOCKER_TIMEOUT_SECONDS", 0.01)
    # The autouse fixture stubbed the probe; put the real one back for this test.
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.require_local_docker",
        _REAL_REQUIRE_LOCAL_DOCKER,
    )
    readiness = await client.get("/run-groups/readiness", headers=as_user(USER))

    assert readiness.status_code == 200
    assert _lanes(readiness)["docker"]["ready"] is False
    assert "Docker daemon did not respond" in _lanes(readiness)["docker"]["reason"]
    assert probe.killed
    assert probe.reaped


@pytest.mark.parametrize("kill_is_ignored", [False, True])
async def test_timeout_refusal_is_bounded_after_the_kill(
    monkeypatch, kill_is_ignored: bool
) -> None:
    """Neither held-open pipes nor a probe that will not die can stall the refusal."""
    probe = _hang_the_docker_probe(monkeypatch)

    async def never() -> tuple[bytes, bytes]:
        """Never reach end of file, as pipes held by another process do."""
        await asyncio.sleep(3600)
        return b"", b""

    monkeypatch.setattr(probe, "communicate", never)
    if kill_is_ignored:
        monkeypatch.setattr(probe, "wait", never)
    monkeypatch.setattr("ge_api.services.run_group_lanes._DOCKER_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes._DOCKER_REAP_SECONDS", 0.01, raising=False
    )

    with pytest.raises(JobSubmissionRefused, match="Docker daemon did not respond"):
        await asyncio.wait_for(_REAL_REQUIRE_LOCAL_DOCKER(), timeout=2)
    assert probe.killed


async def test_probe_that_exits_at_the_deadline_is_still_a_refusal(monkeypatch) -> None:
    """A probe that has already exited when the deadline fires is not killed again."""
    probe = _hang_the_docker_probe(monkeypatch)

    async def exit_then_hang() -> tuple[bytes, bytes]:
        """Record an exit, then outlive the deadline."""
        probe.returncode = 0
        await asyncio.sleep(3600)
        return b"", b""

    def already_gone() -> None:
        """Fail the way asyncio does when asked to kill an exited process."""
        raise ProcessLookupError

    monkeypatch.setattr(probe, "communicate", exit_then_hang)
    monkeypatch.setattr(probe, "kill", already_gone)
    monkeypatch.setattr("ge_api.services.run_group_lanes._DOCKER_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(JobSubmissionRefused, match="Docker daemon did not respond"):
        await asyncio.wait_for(_REAL_REQUIRE_LOCAL_DOCKER(), timeout=2)


async def test_docker_cli_lost_mid_probe_is_not_reported_as_unstartable(
    monkeypatch,
) -> None:
    """An I/O error after the CLI started is not a CLI that cannot be started."""
    probe = _hang_the_docker_probe(monkeypatch)

    async def broken_pipe() -> tuple[bytes, bytes]:
        """Fail the way a pipe read error from a started CLI does."""
        raise OSError("pipe read failed")

    monkeypatch.setattr(probe, "communicate", broken_pipe)

    with pytest.raises(JobSubmissionRefused) as refusal:
        await _REAL_REQUIRE_LOCAL_DOCKER()
    assert "cannot start Docker CLI" not in str(refusal.value)
    assert "lost the Docker CLI" in str(refusal.value)
    assert probe.killed
    assert probe.reaped


async def test_cancelled_docker_probe_is_killed(monkeypatch) -> None:
    """A readiness check cancelled mid-probe does not leave `docker info` running."""
    probe = _hang_the_docker_probe(monkeypatch)
    check = asyncio.create_task(_REAL_REQUIRE_LOCAL_DOCKER())
    await asyncio.sleep(0.01)
    check.cancel()

    with pytest.raises(asyncio.CancelledError):
        await check
    assert probe.killed
    assert probe.reaped


async def test_receipt_eligible_groups_pool_across_attributed_users(
    client, session, users
) -> None:
    """Pool compatible attributed runs while excluding another owner’s private group."""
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
    private = await session.get(RunGroup, UUID(second.json()["group_id"]))
    private.owner_only = True
    await session.commit()
    for reader in (USER, "dev-admin"):
        restricted = await client.get(
            f"/run-groups/{first.json()['group_id']}/cohort", headers=as_user(reader)
        )
        assert restricted.status_code == 200, restricted.text
        assert restricted.json()["run_count"] == 1
        assert [member["group_id"] for member in restricted.json()["members"]] == [
            first.json()["group_id"]
        ]


@pytest.mark.parametrize("closing", ["unpublish", "revoke"])
async def test_a_closed_benchmarks_cohort_keeps_only_groups_the_viewer_reads(
    client, session, users, closing
) -> None:
    """Issue 1830: a cohort opened from either account's group holds the viewer's
    own groups; a closed benchmark drops the other account's from it and the list."""
    _, tasks = await _benchmark(session, count=1)
    benchmark = CustomBenchmark(
        owner_id="dev-admin",
        name="Community cohort",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        task.visibility = TaskVisibility.PRIVATE
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    if closing == "revoke":
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=USER,
                granted_by="dev-admin",
                can_edit=True,
            )
        )
    await session.commit()
    benchmark_id = str(benchmark.benchmark_id)
    if closing == "unpublish":
        published = await client.post(
            f"/custom-benchmarks/{benchmark_id}/publish", headers=as_user("dev-admin")
        )
        assert published.status_code == 200, published.text
    groups = {}
    for submitter in (USER, "dev-admin"):
        body = _request(benchmark.benchmark_id, tasks, key=f"cohort-{submitter}")
        body["custom_benchmark_id"] = body.pop("dataset_id")
        launched = await client.post(
            "/run-groups", json=body, headers=as_user(submitter)
        )
        assert launched.status_code == 202, launched.text
        await _finish_with_receipt_evidence(session, launched.json(), tasks)
        groups[submitter] = launched.json()
    mine, theirs = groups[USER]["group_id"], groups["dev-admin"]["group_id"]
    cohort = f"/run-groups/{mine}/cohort"

    shared = await client.get(cohort, headers=as_user(USER))
    assert shared.status_code == 200, shared.text
    assert {member["group_id"] for member in shared.json()["members"]} == {
        mine,
        theirs,
    }
    through_theirs = f"/run-groups/{theirs}/cohort"
    private = await session.get(RunGroup, UUID(mine))
    private.owner_only = True
    await session.commit()
    for opened in (cohort, through_theirs):
        both = await client.get(opened, headers=as_user(USER))
        assert both.status_code == 200, both.text
        assert {member["group_id"] for member in both.json()["members"]} == {
            mine,
            theirs,
        }
    if closing == "unpublish":
        ended = await client.post(
            f"/custom-benchmarks/{benchmark_id}/unpublish", headers=as_user("dev-admin")
        )
    else:
        ended = await client.delete(
            f"/custom-benchmarks/{benchmark_id}/shares/{USER}",
            headers=as_user("dev-admin"),
        )
    assert ended.status_code == (200 if closing == "unpublish" else 204), ended.text
    listed = await client.get(
        "/run-groups",
        params={"custom_benchmark_id": benchmark_id},
        headers=as_user(USER),
    )
    assert listed.status_code == 200, listed.text
    assert [group["group_id"] for group in listed.json()["items"]] == [mine]

    closed = await client.get(cohort, headers=as_user(USER))
    assert closed.status_code == 200, closed.text
    assert [member["group_id"] for member in closed.json()["members"]] == [mine]
    assert closed.json()["run_count"] == 1
    assert closed.json()["contributor_count"] == 1
    gone = await client.get(through_theirs, headers=as_user(USER))
    assert gone.status_code == 404, gone.text


@pytest.mark.parametrize(
    "provider,image_key", [("gcpbatch", "images"), ("docker", "source_build_images")]
)
async def test_task_scoped_batch_images_are_frozen_without_blocking_multi_task_groups(
    client, session, users, monkeypatch, provider, image_key
) -> None:
    """Each child keeps its own admitted images on either execution path."""
    dataset_id, tasks = await _benchmark(session, count=2)

    async def task_scoped_sandboxes(_selection, *, tasks, **_kwargs):
        """Return distinct pinned dependencies for each selected task."""
        return [
            (
                provider,
                {
                    **(
                        {"project_id": "p", "region": "r"}
                        if provider == "gcpbatch"
                        else {}
                    ),
                    image_key: {
                        f"task-{task.name[-1]}:latest": (
                            "registry.example/"
                            f"task-{task.name[-1]}@sha256:{task.name[-1] * 64}"
                        )
                    },
                },
            )
            for task in tasks
        ]

    _stub_lane_reasons(monkeypatch, provider, [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes",
        task_scoped_sandboxes,
    )
    request = _request(dataset_id, tasks, key="task-scoped-images")
    request["run"]["sandbox"] = {"provider": provider}

    response = await client.post(
        "/run-groups",
        json=request,
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["environment"] == provider
    for child in response.json()["children"]:
        retained = await client.get(f"/jobs/{child['job_id']}", headers=as_user(USER))
        assert retained.status_code == 200, retained.text
        assert retained.json()["environment"] == provider
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert image_key in job.environment_kwargs
    assert response.json()["comparison_fingerprint"]["digest"].startswith("sha256:")


async def test_a_gcpbatch_launch_behind_its_toolchain_queues_preparation(
    client, session, users, monkeypatch
) -> None:
    """A toolchain-only refusal admits a job that prepares before capacity."""
    dataset_id, tasks = await _benchmark(session, count=1)
    reason = (
        "runner_image_behind_contract: ge/batch-runner@sha256:aa has contract old, "
        "worker wants new; launch prepares automatically"
    )
    _stub_lane_reasons(monkeypatch, "gcpbatch", [reason])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", _bare_sandboxes
    )
    request = _request(dataset_id, tasks, key="gcpbatch-behind-contract")
    request["run"]["sandbox"] = {"provider": "gcpbatch"}

    response = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert response.status_code == 202, response.text
    job = await session.scalar(sa.select(JobSubmission))
    assert job is not None
    assert job.wait_reason == "runner_image"
    assert job.attempts == 0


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


async def test_a_group_with_any_attestation_refusal_enters_the_cohort(
    client, session, users
) -> None:
    """An attestation stamp no longer keeps a finished group out of comparisons."""
    dataset_id, tasks = await _benchmark(session, count=1)
    groups = {}
    for key, owner in (
        ("attested", USER),
        ("unproven", "dev-reviewer"),
        ("refused", USER),
    ):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=f"evidence-{key}"),
            headers=as_user(owner),
        )
        assert created.status_code == 202, created.text
        groups[key] = created.json()
    await _finish_with_receipt_evidence(session, groups["attested"], tasks)
    for key, reason in (
        ("unproven", "verifier_isolation_unproven"),
        ("refused", "artifact_hmac_mismatch"),
    ):
        await _finish_with_receipt_evidence(
            session,
            groups[key],
            tasks,
            evidence={
                "_ge_evidence_authority": "invalid",
                "_ge_evidence_reason": reason,
            },
        )

    response = await client.get(
        f"/run-groups/{groups['attested']['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert {member["group_id"] for member in response.json()["members"]} == {
        groups["attested"]["group_id"],
        groups["unproven"]["group_id"],
        groups["refused"]["group_id"],
    }


async def test_a_group_whose_grade_did_not_complete_stays_out_of_the_cohort(
    client, session, users
) -> None:
    """With the stamp no longer a gate, an errored grade (a Batch grader that did
    not finish) must still keep its group out of comparisons."""
    dataset_id, tasks = await _benchmark(session, count=1)
    groups = {}
    for key in ("graded", "ungraded"):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=f"grade-{key}"),
            headers=as_user(USER),
        )
        assert created.status_code == 202, created.text
        groups[key] = created.json()
    await _finish_with_receipt_evidence(session, groups["graded"], tasks)
    await _finish_with_receipt_evidence(
        session,
        groups["ungraded"],
        tasks,
        evidence={
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "batch_grader_incomplete",
        },
        reward_status=RewardStatus.ERRORED,
    )

    response = await client.get(
        f"/run-groups/{groups['graded']['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert {member["group_id"] for member in response.json()["members"]} == {
        groups["graded"]["group_id"]
    }


async def test_an_unstamped_job_beside_an_attested_one_keeps_its_group_in_the_cohort(
    client, session, users
) -> None:
    """Pins the comparison's handling of a trial with no stamp: it is not a refusal."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="evidence-unstamped"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group = created.json()
    await _finish_with_receipt_evidence(session, group, tasks)
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id == UUID(group["children"][0]["job_id"]))
        .values(harbor_payload={})
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{group['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert [member["group_id"] for member in response.json()["members"]] == [
        group["group_id"]
    ]


async def test_partial_retry_keeps_complete_current_slot_receipts_eligible(
    client, session, users
) -> None:
    """A failed slot retried to a graded replacement keeps its group in the cohort."""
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
    replacement_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=replacement_trial_id,
            job_id=replacement.job_id,
            trial_name=f"receipt-{replacement.job_id}-0",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_evidence_authority": "host_attested"},
            finished_at=datetime.now(UTC),
        )
    )
    # As ingest writes a graded trial: its primary reward, scored.
    session.add(
        TrialReward(
            trial_id=replacement_trial_id,
            dimension="reward",
            value=1.0,
            status=RewardStatus.SCORED,
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{group['group_id']}/cohort", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["run_count"] == 1


async def test_a_retried_slots_ungraded_predecessor_does_not_bar_the_cohort(
    client, session, users
) -> None:
    """The source job stays current for its other slots, so the replaced slot's
    errored trial must not keep a fully regraded group out."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="retried-ungraded-cohort",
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
    # The helper names each trial by its sample ordinal: error the replaced slot's.
    replaced = await session.scalar(
        sa.select(TrialReward)
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .where(Trial.trial_name == f"receipt-{source.job_id}-{slot.sample_ordinal}")
    )
    assert replaced is not None
    replaced.status, replaced.value = RewardStatus.ERRORED, None
    replaced.error, replaced.kind = "verifier failed", "verifier_error"
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retried-ungraded-cohort-slot",
        policy=_retry_policy(1, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, replacement_result.execution.job_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(Job(job_id=replacement.job_id, harbor_payload={}))
    replacement_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=replacement_trial_id,
            job_id=replacement.job_id,
            trial_name=f"receipt-{replacement.job_id}-0",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="nop",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_evidence_authority": "host_attested"},
            finished_at=datetime.now(UTC),
        )
    )
    # As ingest writes a graded trial: its primary reward, scored.
    session.add(
        TrialReward(
            trial_id=replacement_trial_id,
            dimension="reward",
            value=1.0,
            status=RewardStatus.SCORED,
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
    pre_pr_intent.pop("custom_benchmark_id")  # absent before custom benchmarks
    pre_pr_intent["run"]["sandbox"].pop("disk_gb")  # 415: absent pre-415
    del pre_pr_intent["run"]["model_effort"]
    # Layer 2 of the launch-options stack added `agent_options`; same rule.
    del pre_pr_intent["run"]["agent_options"]
    # Harness versions added `harness_versions`; same rule.
    del pre_pr_intent["run"]["harness_versions"]
    pre_pr_intent["run"].pop("max_concurrency")  # 429: absent pre-429
    pre_pr_intent["run"].pop("compaction")  # absent before the compaction switch
    pre_pr_intent["run"].pop("skill_overlay_id")  # absent before skill overlays
    pre_pr_intent["run"].pop("use_active_skill")  # absent before refinement
    pre_pr_intent["run"].pop("task_drafts")  # absent before draft slots
    pre_pr_intent["run"].pop("keeps_default_effort")  # absent before kept defaults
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
    """A group stored under the pre-change request digest still replays its retry
    authority."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="legacy-default-retry-digest")
    body = RunGroupSubmitRequest.model_validate(request)
    legacy_intent = body.model_dump(mode="json")
    legacy_intent.pop("custom_benchmark_id")  # absent before custom benchmarks
    legacy_intent["run"].pop("automatic_retry")
    legacy_intent["run"].pop("max_concurrency")  # 429: absent pre-429
    legacy_intent["run"].pop("compaction")  # absent before the compaction switch
    legacy_intent["run"].pop("skill_overlay_id")  # absent before skill overlays
    legacy_intent["run"].pop("use_active_skill")  # absent before refinement
    legacy_intent["run"].pop("task_drafts")  # absent before draft slots
    legacy_intent["run"].pop("keeps_default_effort")  # absent before kept defaults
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


async def test_automatic_retry_leaves_a_copied_image_to_the_workers_probe(
    client, session, users
) -> None:
    """An unattended retry holds its copied images for the worker's one probe at
    claim, so a GC'd digest fails before launch and the sweep never waits on it."""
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

    result = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert (result.evaluated, result.created, result.refused) == (1, 1, 0)
    replacement = await session.scalar(
        sa.select(JobSubmission).where(
            JobSubmission.task_id == source.task_id, JobSubmission.job_id != source_id
        )
    )
    assert replacement is not None
    assert replacement.wait_reason == "sandbox_preflight"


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
    # The next request first rebuilds the boards these runs marked; count the route.
    await drain_score_queue(session)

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
        },
        headers=as_user(USER),
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"][-2:] == ["reason_codes", 0]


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
        "regradable_count": 0,
        "void_rerun_count": 0,
        "newer_version_task_ids": [],
        "can_run_again": True,
    }

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-unclassified-1",
            "max_replacements": 4,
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


async def test_the_state_prices_a_retry_and_one_press_replaces_every_slot(
    client, session, users
) -> None:
    """458: run group 8f46380b. `fail_unstarted_launch` wrote `image_publish_failed`,
    not retryable, $1.50 a slot; a retry has no ceiling, so one press replaces all."""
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

    priced = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-zero-ceiling-2",
            "max_replacements": 256,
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


def _void_grading_trial(job_id: UUID, task) -> Trial:
    """The trial row a run keeps when its agent finished and its grader failed."""
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=f"retained-void-{job_id}",
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        exception_type="GraderTransportError",
        harbor_payload={},
    )


async def test_an_operator_retry_reruns_a_source_that_already_holds_a_trial(
    client, session, users
) -> None:
    """A grading failure keeps its void `Trial`; the operator's retry still reruns
    the agent, and retry-state counts and prices exactly what that retry replaces."""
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
    # The worker's terminal failure writer stores a grading failure this way.
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "grader"
    source.failure_reason = "grader_transport"
    source.failure_retryable = False
    source.estimated_usd = 6.0
    session.add(Job(job_id=source_id, harbor_payload={}))
    retained = _void_grading_trial(source_id, tasks[0])
    session.add(retained)
    await session.flush()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.json()["retryable_count"] == 4
    assert Decimal(state.json()["retryable_estimated_usd"]) == 6

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-retained-trial-1",
            "max_replacements": 256,
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 4
    assert response.json()["created_count"] == 4
    assert response.json()["skipped_reasons"] == {}
    replacements = list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.job_id.in_(
                    [UUID(job_id) for job_id in response.json()["replacement_job_ids"]]
                )
            )
        )
    )
    assert len(replacements) == 4
    assert all(len(job.harbor_job_config["agents"]) == 1 for job in replacements)
    kept = await session.get(Trial, retained.trial_id)
    assert kept is not None and kept.job_id == source_id


async def test_an_operator_retry_reruns_grading_and_launch_failures_alike(
    client, session, users
) -> None:
    """Seven runs failed at grading and hold a trial, two never launched: retry-state
    offers all nine at nine estimates, and one retry replaces all nine."""
    dataset_id, tasks = await _benchmark(session, count=9)
    request = _request(dataset_id, tasks, key="operator-retry-seven-and-two")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    children = created.json()["children"]
    assert len(children) == 9
    for index, child in enumerate(children):
        source_id = UUID(child["job_id"])
        source = await session.get(JobSubmission, source_id)
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_retryable = False
        source.estimated_usd = 0.5
        if index < 7:
            # `_record_terminal_failure`: the agent's trial exists, its grade does not.
            source.failure_stage = "grader"
            source.failure_reason = "grader_transport"
            session.add(Job(job_id=source_id, harbor_payload={}))
            session.add(_void_grading_trial(source_id, tasks[index]))
        else:
            # `fail_unstarted_launch` on a missing local image.
            source.failure_stage = "agent"
            source.failure_reason = "environment_image_unavailable"
    await session.flush()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    assert state.json()["retryable_count"] == 9
    assert Decimal(state.json()["retryable_estimated_usd"]) == Decimal("4.5")

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-seven-and-two-1",
            "max_replacements": 256,
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 9
    assert response.json()["created_count"] == 9
    assert response.json()["skipped_reasons"] == {}
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 7


@pytest.mark.parametrize("agent_run_purged", [False, True])
async def test_an_operator_retry_of_a_grading_only_job_reruns_the_agent(
    client, session, users, agent_run_purged
) -> None:
    """A grading-only job has no agent to clone, so its rerun takes the config of the
    run whose output it graded; without that run the retry creates nothing."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="operator-rerun-of-a-regrade")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {"max_retries": 1, "spend_ceiling_usd": "0"}
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    agent_run_id = UUID(created.json()["children"][0]["job_id"])
    agent_run = await session.get(JobSubmission, agent_run_id)
    assert agent_run is not None
    agents = agent_run.harbor_job_config["agents"]
    agent_run.status = RunStatus.FAILED
    agent_run.failure_stage = "grader"
    agent_run.failure_reason = "capacity_unavailable"
    agent_run.failure_retryable = True
    agent_run.retained_output_ref = "cas:" + "a" * 64
    scheduled = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )
    assert scheduled.created == 1
    current = await session.scalar(sa.select(RunGroupAttemptCurrentExecution))
    assert current is not None
    grading = await session.get(JobSubmission, current.job_id)
    assert grading is not None and "agents" not in grading.harbor_job_config
    grading.status = RunStatus.FAILED
    grading.terminal_status = RunStatus.FAILED
    grading.failure_stage = "grader"
    grading.failure_reason = "grader_transport"
    grading.failure_retryable = False
    await session.flush()
    if agent_run_purged:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == agent_run_id)
            .values(purged_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-rerun-of-a-regrade-1",
            "max_replacements": 256,
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 1
    if agent_run_purged:
        assert response.json()["created_count"] == 0
        assert response.json()["skipped_reasons"] == {"refused": 1}
        return
    assert response.json()["created_count"] == 1
    rerun = await session.get(
        JobSubmission, UUID(response.json()["replacement_job_ids"][0])
    )
    assert rerun is not None
    assert rerun.harbor_job_config["agents"] == agents
    assert "source_jobs" not in rerun.harbor_job_config
    assert rerun.source_agent_job_id is None
    assert rerun.retained_output_ref is None


def test_a_refusal_outside_the_registry_is_one_fixed_code() -> None:
    """Review 6: a dead-image refusal's text names image references, and a map keyed
    by free text grows with every distinct failure."""
    from ge_api.services.run_group_retries import _refusal_code

    refused = RunGroupRefused("sandbox image us-east1-docker.pkg.dev/p/ge/x@sha256:ab")
    assert _refusal_code(refused) == "refused"


def test_a_long_refusal_text_is_cut_to_the_bound_and_kept() -> None:
    """A refusal longer than the bound is cut to it and ends in an ellipsis."""
    from ge_api.services.run_group_retries import _refusal_text

    assert _refusal_text(RunGroupRefused("short")) == "short"
    cut = _refusal_text(RunGroupRefused("image " + "x" * 400))
    assert len(cut) == 300
    assert cut.startswith("image xxx") and cut.endswith("…")


async def test_an_operator_retry_returns_each_refusal_in_its_own_words(
    client, session, users, monkeypatch
) -> None:
    """Two runs refused for one reason come back as that sentence once with a count
    of two; a replay returns counts and no text."""
    dataset_id, tasks = await _benchmark(session, count=2)
    request = _request(dataset_id, tasks, key="operator-retry-refusal-text")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    for child in created.json()["children"]:
        source = await session.get(JobSubmission, UUID(child["job_id"]))
        assert source is not None
        source.status = RunStatus.FAILED
        source.terminal_status = RunStatus.FAILED
        source.failure_stage = "agent"
        source.failure_reason = "agent_execution"
        source.failure_retryable = False
    await session.flush()

    async def refuse(_session, _source):
        """Refuses every slot in one sentence."""
        raise RunGroupRefused("this run's images cannot be replaced")

    monkeypatch.setattr("ge_api.services.run_group_retries.replacement_images", refuse)
    body = {"idempotency_key": "operator-retry-refusal-text-1", "max_replacements": 256}
    retried = await client.post(
        f"/run-groups/{group_id}/retry", json=body, headers=as_user(USER)
    )
    replayed = await client.post(
        f"/run-groups/{group_id}/retry", json=body, headers=as_user(USER)
    )

    assert retried.status_code == 202, retried.text
    assert retried.json()["created_count"] == 0
    assert retried.json()["skipped_reasons"] == {"refused": 2}
    assert retried.json()["skipped_details"] == {
        "this run's images cannot be replaced": 2
    }
    assert replayed.json()["replayed"] is True
    assert replayed.json()["skipped_count"] == 2
    assert replayed.json()["skipped_details"] == {}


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
        "void_trial",
        "cancelled_trial",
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

    assert automatic.status_code == 422, automatic.text
    assert automatic.json()["detail"][0]["loc"][-1] == "spend_ceiling_usd"


async def test_an_operator_retry_that_names_a_spend_ceiling_is_rejected(
    client, users
) -> None:
    """The operator retry has no spend limit, so a body that still sends one is
    refused by validation instead of being read as a limit nobody enforces."""
    response = await client.post(
        f"/run-groups/{uuid4()}/retry",
        json={
            "idempotency_key": "operator-retry-stale-ceiling",
            "max_replacements": 1,
            "spend_ceiling_usd": "3.00",
        },
        headers=as_user(USER),
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["type"] == "extra_forbidden"
    assert response.json()["detail"][0]["loc"][-1] == "spend_ceiling_usd"


async def test_operator_retry_skips_a_source_larger_than_its_replacement_limit(
    client, session, users
) -> None:
    """A four-slot source is skipped whole when the limit is three, and replaced
    whole when the limit is four."""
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
        },
        headers=as_user(USER),
    )
    assert bounded.status_code == 202, bounded.text
    assert bounded.json()["affected_count"] == 4
    assert bounded.json()["created_count"] == 0
    assert bounded.json()["skipped_count"] == 4
    assert bounded.json()["skipped_reasons"] == {"replacement_limit": 4}

    accepted = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-affordable",
            "reason_codes": ["sandbox_startup_loss"],
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["created_count"] == 4


async def test_operator_retry_rolls_back_a_source_one_slot_of_which_is_refused(
    client, session, users
) -> None:
    """A source is replaced whole or not at all: when its last slot is refused, the
    three replacements already made for it are rolled back and all four are skipped."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-retry-atomic-source"),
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
    source.failure_reason = "agent_execution"
    source.failure_retryable = False
    # Stage a refusal on the last slot only: it names a target the source never ran.
    session.add(RunGroupTarget(group_id=group_id, ordinal=1, harness="nop"))
    await session.flush()
    last_slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.sample_ordinal.desc())
        .limit(1)
    )
    assert last_slot is not None
    last_slot.target_ordinal = 1
    await session.flush()

    response = await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": "operator-retry-atomic-source-1",
            "max_replacements": 4,
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["affected_count"] == 4
    assert response.json()["created_count"] == 0
    assert response.json()["skipped_reasons"] == {"refused": 4}
    assert response.json()["skipped_details"] == {
        "retry source has no frozen agent target": 4
    }
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )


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


def test_lane_registry_owns_docker_source_image_scope():
    """Only Docker declares its new source pins as task-scoped configuration."""
    from ge_api.services.run_group_lanes import lane_for

    assert "source_build_images" in lane_for("docker").per_task_kwargs
    assert "source_build_images" not in lane_for("gcpbatch").per_task_kwargs


@pytest.mark.parametrize(
    ("source", "cost", "expected_count", "job_cost", "expected"),
    [
        ("atif_final_metrics", 0.7, 1, None, 0.7),
        ("atif_final_metrics", 0.0, 1, None, 0.0),
        ("harbor_context", 0.0, 1, None, None),
        ("atif_final_metrics", 0.7, 2, None, None),
        ("atif_final_metrics", 0.7, 1, 0.9, 0.9),
    ],
)
async def test_run_group_uses_complete_retained_trial_cost(
    client, session, users, source, cost, expected_count, job_cost, expected
):
    """Run-group costs share the run table's provenance and completeness rules."""
    dataset_id, tasks = await _benchmark(session, count=1)
    body = _request(dataset_id, tasks, key="retained-cost-parity")
    body["run"]["n_attempts"] = 1
    created = await client.post("/run-groups", json=body, headers=as_user(USER))
    assert created.status_code == 202, created.text
    job_id = UUID(created.json()["children"][0]["job_id"])
    session.add(
        Job(
            job_id=job_id,
            n_total_trials=expected_count,
            cost_usd=job_cost,
            harbor_payload={},
        )
    )
    trial = _void_grading_trial(job_id, tasks[0])
    trial.cost_usd = cost
    trial.cost_measurement_source = source
    if source == "atif_final_metrics":
        # results.py writes this coverage beside a measured cost, zero included.
        trial.harbor_payload = {
            RETAINED_METRICS_KEY: {
                "total_trajectories": 1,
                "known_cost_usd": cost,
                "cost_usd_covered_trajectories": 1,
            }
        }
    session.add(trial)
    await session.flush()
    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )
    assert response.status_code == 200, response.text
    assert response.json()["cost_usd"] == expected


async def test_operator_can_stop_private_group_without_reading_child_ids(
    client, session, users
):
    """Operators stop running group children without a private read."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="operator-stop"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    group = await session.get(RunGroup, group_id)
    group.owner_only = True
    jobs = list((await session.scalars(sa.select(JobSubmission))).all())
    assert jobs
    for job in jobs:
        job.harbor_job_config = {**job.harbor_job_config, "owner_only": True}
        job.status = RunStatus.RUNNING
    await session.flush()
    path = f"/run-groups/{group_id}"
    assert (await client.get(path, headers=as_user("dev-admin"))).status_code == 404
    denied = await client.post(path + "/operator-cancel", headers=as_user(USER))
    assert denied.status_code == 403
    response = await client.post(
        path + "/operator-cancel", headers=as_user("dev-admin")
    )
    assert response.status_code == 202, response.text
    assert response.json() == {"accepted": True}
    for job in jobs:
        await session.refresh(job)
        assert job.cancel_requested_at is not None
    assert (await client.get(path, headers=as_user("dev-admin"))).status_code == 404


async def test_pause_holds_a_group_until_its_owner_resumes_it(
    client, session, users, monkeypatch
) -> None:
    """Pause stamps the group, a stranger can neither pause nor resume it, and the
    resume commit asks the dispatcher for an admission pass."""
    from ge_api.db import session as db_session

    wakes: list[bool] = []

    async def wake() -> None:
        """Record the dispatcher pass the resume commit asks for."""
        wakes.append(True)

    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="pause-resume"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    assert created.json()["paused_at"] is None

    stranger = await client.post(
        f"/run-groups/{group_id}/pause", headers=as_user("dev-reviewer")
    )
    paused = await client.post(f"/run-groups/{group_id}/pause", headers=as_user(USER))

    assert stranger.status_code == 404, stranger.text
    assert paused.status_code == 200, paused.text
    assert paused.json()["paused_at"] is not None
    stored = await session.get(RunGroup, UUID(group_id))
    assert stored is not None and stored.paused_at is not None

    monkeypatch.setattr(db_session, "_waker", wake)
    refused = await client.post(
        f"/run-groups/{group_id}/resume", headers=as_user("dev-reviewer")
    )
    resumed = await client.post(f"/run-groups/{group_id}/resume", headers=as_user(USER))
    await asyncio.sleep(0)

    assert refused.status_code == 404, refused.text
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["paused_at"] is None
    assert wakes == [True]


async def test_a_cancelled_group_cannot_be_paused(client, session, users) -> None:
    """Cancel wins: once a group is cancelled, pause is refused and nothing changes."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="pause-after-cancel"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text

    refused = await client.post(f"/run-groups/{group_id}/pause", headers=as_user(USER))

    assert refused.status_code == 409, refused.text
    stored = await session.get(RunGroup, UUID(group_id))
    assert stored is not None and stored.paused_at is None


async def test_a_partly_retried_cancelled_group_still_offers_what_it_stopped(
    client, session, users
) -> None:
    """A reopening retry capped short of every stopped slot leaves the rest
    retryable on the reopened group, so a second retry reruns them."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-cancelled-partly"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    failed, queued = [
        await session.get(JobSubmission, UUID(child["job_id"]))
        for child in created.json()["children"]
    ]
    assert failed is not None and queued is not None
    failed.status = failed.terminal_status = RunStatus.FAILED
    failed.finished_at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    await session.commit()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(queued)
    queued.status = queued.terminal_status = RunStatus.CANCELLED
    queued.finished_at = datetime(2026, 11, 3, 12, 5, tzinfo=UTC)
    await session.commit()

    # Each job holds four slots, so a cap of four reruns one job and skips the other.
    first = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "retry-cancelled-partly-1", "max_replacements": 4},
        headers=as_user(USER),
    )
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    second = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "retry-cancelled-partly-2", "max_replacements": 4},
        headers=as_user(USER),
    )

    assert first.status_code == 202, first.text
    assert (first.json()["affected_count"], first.json()["created_count"]) == (8, 4)
    assert state.status_code == 200, state.text
    assert state.json()["retryable_count"] == 4
    assert second.status_code == 202, second.text
    assert second.json()["created_count"] == 4


async def test_a_partly_retried_cancelled_group_keeps_its_fail_fast_slots(
    client, session, users
) -> None:
    """Fail-fast siblings are cancelled with no cancel stamp, so a capped reopening
    retry must still leave the ones it skipped retryable."""
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-cancelled-fail-fast"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source, *siblings = [
        await session.get(JobSubmission, UUID(child["job_id"]))
        for child in created.json()["children"]
    ]
    assert source is not None
    source.status = source.terminal_status = RunStatus.FAILED
    source.finished_at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    # As `fail_fast_queued_run_group_siblings` writes them: no cancel stamp.
    for sibling in siblings:
        assert sibling is not None
        sibling.status = RunStatus.CANCELLED
        sibling.last_error = "environment_image_unavailable"
        sibling.finished_at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    await session.commit()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text

    first = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "retry-cancelled-fail-fast-1", "max_replacements": 4},
        headers=as_user(USER),
    )
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )

    assert first.status_code == 202, first.text
    assert (first.json()["affected_count"], first.json()["created_count"]) == (12, 4)
    assert state.status_code == 200, state.text
    assert state.json()["retryable_count"] == 8


async def test_a_cancel_that_finishes_after_the_reopen_stays_retryable(
    client, session, users
) -> None:
    """A run the cancel stamped but the worker had not yet sealed when the retry
    reopened the group stays retryable once it ends cancelled."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-cancelled-late"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    failed, queued = [
        await session.get(JobSubmission, UUID(child["job_id"]))
        for child in created.json()["children"]
    ]
    assert failed is not None and queued is not None
    failed.status = failed.terminal_status = RunStatus.FAILED
    failed.finished_at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    await session.commit()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text

    # The queued job is stamped but still pending: the worker has not sealed it yet.
    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "retry-cancelled-late-1", "max_replacements": 16},
        headers=as_user(USER),
    )
    await session.refresh(queued)
    queued.status = queued.terminal_status = RunStatus.CANCELLED
    queued.finished_at = datetime.now(UTC)
    await session.commit()
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )

    assert retried.status_code == 202, retried.text
    assert retried.json()["created_count"] == 4
    assert queued.cancel_requested_at is not None
    assert state.status_code == 200, state.text
    assert state.json()["retryable_count"] == 4


async def test_a_reopen_after_waiting_on_the_cancel_lock_strands_nothing(
    client, session, users, monkeypatch
) -> None:
    """A retry whose clock was read before it waited on the cancel's row lock still
    reopens after the cancel's stamps, so a capped reopen leaves the rest."""
    from ge_api.routers import run_groups as run_groups_router

    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-cancelled-lock"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    jobs = [
        await session.get(JobSubmission, UUID(child["job_id"]))
        for child in created.json()["children"]
    ]
    for job in jobs:
        assert job is not None
        job.status = job.terminal_status = RunStatus.FAILED
        job.finished_at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    await session.commit()
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    for job in jobs:
        await session.refresh(job)
    stamped = min(job.cancel_requested_at for job in jobs if job is not None)

    class _BeforeTheLock(datetime):
        """A clock read before the retry waited on the cancel's row lock."""

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            """The moment just before the cancel stamped the group."""
            return stamped - timedelta(minutes=1)

    monkeypatch.setattr(run_groups_router, "datetime", _BeforeTheLock)
    first = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "retry-cancelled-lock-1", "max_replacements": 4},
        headers=as_user(USER),
    )
    monkeypatch.undo()
    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )

    assert first.status_code == 202, first.text
    assert first.json()["created_count"] == 4
    assert state.json()["retryable_count"] == 4


async def test_a_cancelled_slot_its_owner_can_no_longer_run_counts_unavailable(
    client, session, users
) -> None:
    """Retry-state explains a cancel-stopped slot it cannot offer, as it does a
    failed one, instead of reporting no work at all."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-cancelled-unrunnable"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    job = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert job is not None
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(job)
    job.status = job.terminal_status = RunStatus.CANCELLED
    job.finished_at = datetime(2026, 11, 3, 12, 5, tzinfo=UTC)
    # The task's author takes it private, so its owner may no longer run it.
    tasks[0].visibility = TaskVisibility.PRIVATE
    await session.commit()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )

    assert state.status_code == 200, state.text
    assert (state.json()["retryable_count"], state.json()["unavailable_count"]) == (
        0,
        4,
    )


async def test_retrying_a_cancelled_group_reruns_what_it_stopped_and_reopens_it(
    client, session, users
) -> None:
    """A cancelled group's failed and cancelled slots (four per job) are priced and
    rerun on retry, which clears the cancel and any pause; a stranger cannot retry."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retry-cancelled"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    failed, queued = [
        await session.get(JobSubmission, UUID(child["job_id"]))
        for child in created.json()["children"]
    ]
    assert failed is not None and queued is not None
    failed.status = failed.terminal_status = RunStatus.FAILED
    failed.finished_at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    await session.commit()
    # Paused first: the retry reopens the group running, not still held.
    paused = await client.post(f"/run-groups/{group_id}/pause", headers=as_user(USER))
    assert paused.status_code == 200, paused.text
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(queued)
    assert queued.cancel_requested_at is not None
    # The worker seals a cancelled claim that never started as CANCELLED.
    queued.status = queued.terminal_status = RunStatus.CANCELLED
    queued.finished_at = datetime(2026, 11, 3, 12, 5, tzinfo=UTC)
    await session.commit()

    state = await client.get(
        f"/run-groups/{group_id}/retry-state", headers=as_user(USER)
    )
    lineage = await client.get(f"/run-groups/{group_id}/lineage", headers=as_user(USER))
    body = {"idempotency_key": "retry-cancelled-1", "max_replacements": 16}
    stranger = await client.post(
        f"/run-groups/{group_id}/retry", json=body, headers=as_user("dev-reviewer")
    )
    retried = await client.post(
        f"/run-groups/{group_id}/retry", json=body, headers=as_user(USER)
    )

    assert state.status_code == 200, state.text
    assert (state.json()["retryable_count"], state.json()["unavailable_count"]) == (
        8,
        0,
    )
    assert lineage.status_code == 200, lineage.text
    # Lineage reads the retry's own rule: the cancelled job's slots name their reason.
    assert "cancelled_trial" in {
        item["operator_retry_reason"] for item in lineage.json()["items"]
    }
    assert stranger.status_code == 404, stranger.text
    assert retried.status_code == 202, retried.text
    assert (retried.json()["affected_count"], retried.json()["created_count"]) == (8, 8)
    stored = await session.get(RunGroup, group_id)
    assert stored is not None
    await session.refresh(stored)
    assert (stored.cancel_requested_at, stored.paused_at) == (None, None)
