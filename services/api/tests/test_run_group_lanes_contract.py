"""233c: `runner_image_behind_contract` surfacing in `_gcpbatch_reasons` --
unit-tested against duck-typed `Services` stand-ins, no HTTP client or database.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ge_api.services.run_group_lanes import EXECUTION_LANES, _gcpbatch_reasons

_FAKE_SESSION = object()  # readiness never reads the database


def _gcp_services(runner: object | None) -> SimpleNamespace:
    settings = SimpleNamespace(
        storage=SimpleNamespace(backend=None, bucket=None, project=None),
        gcpbatch=SimpleNamespace(project="proj", region="us-east1"),
    )
    return SimpleNamespace(settings=settings, runner_for=lambda env: runner)


class _FakeGcpRunner:
    def __init__(self, reason: str | None) -> None:
        self.reason = reason
        self.calls = 0

    async def contract_reason(self) -> str | None:
        self.calls += 1
        return self.reason


@pytest.fixture(autouse=True)
def _fake_runner_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_gcpbatch_reasons` gates the live check on `isinstance(runner,
    GcpBatchRunner)`; point that name at the fake here."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.GcpBatchRunner", _FakeGcpRunner
    )


async def test_gcpbatch_reasons_surfaces_a_live_contract_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    runner = _FakeGcpRunner("runner_image_behind_contract: x")
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["runner_image_behind_contract: x"]
    assert runner.calls == 1


async def test_gcpbatch_reasons_is_unchanged_when_the_contract_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    runner = _FakeGcpRunner(None)
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == []
    assert runner.calls == 1


async def test_gcpbatch_reasons_skips_the_live_check_when_settings_already_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """233c adjustment 1: a readiness poll must not add a registry call to a
    lane that settings already refuse."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *a, **k: ["GE_GCPBATCH__PROJECT is unset"],
    )
    runner = _FakeGcpRunner("should never be read")
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["GE_GCPBATCH__PROJECT is unset"]
    assert runner.calls == 0


async def test_gcpbatch_reasons_tolerates_no_runner_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    services = _gcp_services(None)

    assert await _gcpbatch_reasons(services, _FAKE_SESSION) == []


def test_the_retired_aws_batch_lane_has_no_registry_row() -> None:
    """Retired 2026-10-02: the launcher, CLI and readiness derive no `awsbatch` lane."""
    assert "awsbatch" not in {lane.provider for lane in EXECUTION_LANES}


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


def test_host_vm_readiness_does_not_offer_runner_image_preparation():
    """Host-driven Harbor cannot repair readiness through a published runner image."""
    from dataclasses import replace

    from ge_api.services.run_group_lanes import LaneStatus, lane_for

    batch = lane_for("gcpbatch")
    ec2 = replace(batch, provider="ec2")
    refusal = ["runner_image_behind_contract: old"]
    assert LaneStatus(batch, refusal).can_prepare
    assert not LaneStatus(ec2, refusal).can_prepare


@pytest.mark.parametrize(
    "reasons,expected",
    [
        (["runner_image_behind_contract: old"], []),
        (["runner_image_missing: old"], []),
        (
            ["runner_image_behind_contract: old", "missing bucket"],
            ["runner_image_behind_contract: old", "missing bucket"],
        ),
        (["missing bucket"], ["missing bucket"]),
    ],
)
async def test_remote_gcp_preflight_allows_only_automatic_image_repairs(
    monkeypatch: pytest.MonkeyPatch, reasons: list[str], expected: list[str]
) -> None:
    """Submission queues repairable images while raw readiness retains refusals."""
    from ge_api.services import run_group_lanes as lanes

    runner = _FakeGcpRunner(reasons[0])
    services = _gcp_services(runner)
    configured = reasons if len(reasons) > 1 or reasons[0] == "missing bucket" else []
    monkeypatch.setattr(lanes, "preflight_reasons", lambda *a, **k: configured.copy())
    assert await lanes._gcpbatch_reasons(services, _FAKE_SESSION) == reasons
    assert (
        await lanes.remote_lane_reasons("gcpbatch", services, _FAKE_SESSION) == expected
    )
    assert await lanes._gcpbatch_reasons(services, _FAKE_SESSION) == reasons


async def test_remote_ec2_preflight_preserves_image_shaped_admission_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EC2 readiness keeps every refusal because host Harbor owns its VMs."""
    from unittest.mock import AsyncMock

    from ge_api.services import run_group_lanes as lanes

    reasons = ["runner_image_behind_contract: unavailable"]
    services = SimpleNamespace(
        settings=SimpleNamespace(ec2=SimpleNamespace(missing=lambda: [])),
        runner_for=lambda _: object(),
    )
    admission = AsyncMock(return_value=reasons)
    monkeypatch.setattr(lanes, "_ec2_probe", None)
    monkeypatch.setattr(lanes, "_ec2_admission", admission)
    assert await lanes.remote_lane_reasons("ec2", services, _FAKE_SESSION) == reasons
    admission.assert_awaited_once_with(services.settings.ec2)
    assert not lanes.LaneStatus(lanes.lane_for("ec2"), reasons).can_prepare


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
    assert await lanes.remote_lane_reasons("docker", object(), _FAKE_SESSION) == []
    readiness.assert_not_awaited()
