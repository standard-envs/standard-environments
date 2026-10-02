"""233c: `runner_image_behind_contract` surfacing in `_gcpbatch_reasons` and
`_awsbatch_reasons` -- unit-tested against duck-typed `Services` stand-ins,
no HTTP client or database needed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ge_api.services.run_group_lanes import _awsbatch_reasons, _gcpbatch_reasons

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


class _FakeAwsRunner:
    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        self.calls = 0

    async def contract_reasons(self) -> list[str]:
        self.calls += 1
        return self.reasons


@pytest.fixture(autouse=True)
def _fake_runner_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_gcpbatch_reasons`/`_awsbatch_reasons` gate the live check on
    `isinstance(runner, <RealRunner>)`; point that name at the fake here."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.GcpBatchRunner", _FakeGcpRunner
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.AwsBatchRunner", _FakeAwsRunner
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


async def test_awsbatch_reasons_surfaces_live_contract_mismatches() -> None:
    settings = SimpleNamespace(awsbatch=SimpleNamespace(missing=lambda: []))
    runner = _FakeAwsRunner(
        ["runner_image_behind_contract: a", "runner_image_behind_contract: b"]
    )
    services = SimpleNamespace(settings=settings, runner_for=lambda env: runner)

    reasons = await _awsbatch_reasons(services, _FAKE_SESSION)

    assert reasons == [
        "runner_image_behind_contract: a",
        "runner_image_behind_contract: b",
    ]
    assert runner.calls == 1


async def test_awsbatch_reasons_skips_the_live_check_when_settings_already_refuse() -> (
    None
):
    settings = SimpleNamespace(
        awsbatch=SimpleNamespace(missing=lambda: ["GE_AWSBATCH__ENABLED is false"])
    )
    runner = _FakeAwsRunner(["should never be read"])
    services = SimpleNamespace(settings=settings, runner_for=lambda env: runner)

    reasons = await _awsbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["GE_AWSBATCH__ENABLED is false"]
    assert runner.calls == 0


async def test_awsbatch_reasons_tolerates_no_runner_registered() -> None:
    settings = SimpleNamespace(awsbatch=SimpleNamespace(missing=lambda: []))
    services = SimpleNamespace(settings=settings, runner_for=lambda env: None)

    assert await _awsbatch_reasons(services, _FAKE_SESSION) == []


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
