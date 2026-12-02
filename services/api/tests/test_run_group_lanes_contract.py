"""Persisted GCP Batch readiness shared across API service instances."""

from __future__ import annotations

from dataclasses import replace

import pytest

from ge_api.services.run_group_lanes import EXECUTION_LANES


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
