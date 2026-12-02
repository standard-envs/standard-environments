"""Persisted GCP Batch readiness shared across API service instances."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

import pytest
from run_groups_api_support import _REAL_REQUIRE_LOCAL_DOCKER, USER
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunnerContractCheck, RunnerPreparationPolicy
from ge_api.services.run_group_lanes import EXECUTION_LANES, _gcpbatch_reasons
from ge_api.testing import allow_only_lanes, as_user
from ge_core.adapters.factory import Services
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.config import RunnerEnvironment

_RUNNER_IMAGE_REFERENCE = "us-east1-docker.pkg.dev/proj/runners/harbor:ticket44"
_POLICY_IDENTITY = "gcpbatch-runner-policy-v1"
_POLICY_UPDATED_AT = datetime(2026, 11, 23, tzinfo=UTC)
_CHECKED_AT = datetime(2026, 11, 23, 0, 1, tzinfo=UTC)
_READY_DIGEST = _RUNNER_IMAGE_REFERENCE.rsplit(":", 1)[0] + "@sha256:" + "a" * 64
_NO_CHECK = "not ready: no check recorded"


class _FakeGcpRunner(GcpBatchRunner):
    """Expose the configured reference and fail if readiness probes a registry."""

    def __init__(self, runner_image_reference: str) -> None:
        """Set the image reference the lane uses to find its selected policy."""
        self._test_runner_image_reference = runner_image_reference

    @property
    def runner_image_reference(self) -> str:
        """Return the reference shared with the stored preparation policy."""
        return self._test_runner_image_reference

    async def inspect_runner_image(
        self, reference: str | None = None
    ) -> tuple[list[str], str | None]:
        """Fail the test if readiness bypasses the persisted verdict."""
        raise AssertionError("readiness must not probe the runner registry")


def _gcp_services(base: Services, runner: _FakeGcpRunner | None) -> Services:
    """Create a fresh Services container with the same deployment and runner ref."""
    reference = (
        runner.runner_image_reference if runner is not None else _RUNNER_IMAGE_REFERENCE
    )
    runner_settings = base.settings.runner
    if runner is None:
        runner_settings = runner_settings.model_copy(
            update={"environment": RunnerEnvironment.DOCKER}
        )
    gcpbatch_settings = base.settings.gcpbatch.model_copy(
        update={"runner_image": reference}
    )
    settings = base.settings.model_copy(
        update={"runner": runner_settings, "gcpbatch": gcpbatch_settings}
    )
    runners: dict[str, Any] = (
        {RunnerEnvironment.GCPBATCH.value: runner} if runner is not None else {}
    )
    return replace(base, settings=settings, runners=runners)


async def _store_policy_and_check(
    session: AsyncSession,
    deployment: str,
    *,
    policy_identity: str = _POLICY_IDENTITY,
    policy_updated_at: datetime = _POLICY_UPDATED_AT,
    configured_reference: str = _RUNNER_IMAGE_REFERENCE,
    include_check: bool = True,
    check_identity: str | None = None,
    check_policy_updated_at: datetime | None = None,
    checked_at: datetime | None = _CHECKED_AT,
    digest: str | None = _READY_DIGEST,
    reason: str | None = None,
) -> None:
    """Write the policy and optional check through the real PostgreSQL session."""
    session.add(
        RunnerPreparationPolicy(
            deployment=deployment,
            environment=RunnerEnvironment.GCPBATCH.value,
            preparation_identity=policy_identity,
            request_workflow_id="ticket44-workflow",
            configured_reference=configured_reference,
            updated_at=policy_updated_at,
        )
    )
    await session.flush()
    if include_check:
        session.add(
            RunnerContractCheck(
                deployment=deployment,
                environment=RunnerEnvironment.GCPBATCH.value,
                preparation_identity=check_identity or policy_identity,
                policy_updated_at=check_policy_updated_at or policy_updated_at,
                probe_id=uuid4(),
                checked_at=checked_at,
                digest=digest,
                reason=reason,
            )
        )
    await session.commit()


@pytest.fixture(autouse=True)
def _no_live_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep readiness policy tests independent of Batch account settings."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )














def test_the_retired_aws_batch_lane_has_no_registry_row() -> None:
    """Retired 2026-10-02: the launcher, CLI and readiness derive no `awsbatch` lane."""
    assert "awsbatch" not in {lane.provider for lane in EXECUTION_LANES}


def test_the_retired_ec2_lane_has_no_registry_row() -> None:
    """Retired 2026-10-05: the launcher, CLI and readiness derive no `ec2` lane."""
    assert "ec2" not in {lane.provider for lane in EXECUTION_LANES}


def test_per_task_sandbox_kwargs_stay_a_lane_row_fact() -> None:
    """Review finding: which kwargs a group's children may differ on is read from
    the lane row, so the next lane that sizes per task adds a row value."""
    assert {lane.provider: lane.per_task_kwargs for lane in EXECUTION_LANES} == {
        "docker": frozenset({"images", "resources", "source_build_images"}),
        "gcpbatch": frozenset(
            {"images", "resources", "gpus", "graded_in_place", "host_kernel_min"}
        ),
    }


def test_readiness_is_prepareable_only_for_runner_image_refusals() -> None:
    """Readiness stays false but offers preparation without dispatching a build."""
    from ge_api.services.run_group_lanes import LaneStatus, lane_for

    lane = lane_for("gcpbatch")
    status = LaneStatus(lane, ["runner_image_behind_contract: old"])
    assert not status.ready
    assert status.can_prepare
    assert not LaneStatus(
        lane, ["runner_image_behind_contract: old", "missing bucket"]
    ).can_prepare
    assert not LaneStatus(lane, []).can_prepare


def test_host_lane_readiness_does_not_offer_runner_image_preparation():
    """Host-driven Harbor cannot repair readiness through a published runner image."""
    from dataclasses import replace

    from ge_api.services.run_group_lanes import LaneStatus, lane_for

    batch = lane_for("gcpbatch")
    host = replace(batch, provider="docker")
    refusal = ["runner_image_behind_contract: old"]
    assert LaneStatus(batch, refusal).can_prepare
    assert not LaneStatus(host, refusal).can_prepare




async def test_remote_preflight_never_probes_docker_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker remains owned by the caller's host readiness boundary."""
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from ge_api.services import run_group_lanes as lanes

    readiness = AsyncMock(side_effect=AssertionError("unexpected Docker probe"))
    docker = replace(lanes.lane_for("docker"), readiness=readiness)
    monkeypatch.setattr(
        lanes,
        "EXECUTION_LANES",
        tuple(
            docker if lane.provider == "docker" else lane
            for lane in lanes.EXECUTION_LANES
        ),
    )
    assert await lanes.remote_lane_reasons("docker", object(), object()) == []
    readiness.assert_not_awaited()
