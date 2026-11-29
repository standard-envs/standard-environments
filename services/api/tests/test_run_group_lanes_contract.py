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


async def test_gcpbatch_reasons_uses_a_persisted_mismatch_after_services_restart(
    api_app, session: AsyncSession
) -> None:
    """Read the stored mismatch after rebuilding the services container."""
    deployment = api_app.state.services.settings.deployment
    reason = "runner_image_behind_contract: stored result"
    await _store_policy_and_check(session, deployment, digest=None, reason=reason)
    runner = _FakeGcpRunner(_RUNNER_IMAGE_REFERENCE)
    services = _gcp_services(api_app.state.services, runner)

    assert services.settings.deployment == deployment
    assert services.settings.gcpbatch.runner_image == runner.runner_image_reference
    assert await _gcpbatch_reasons(services, session) == [reason]


async def test_gcpbatch_reasons_uses_a_persisted_ready_check_after_services_restart(
    api_app, session: AsyncSession
) -> None:
    """Read a completed ready check from a fresh services container."""
    deployment = api_app.state.services.settings.deployment
    await _store_policy_and_check(session, deployment)
    runner = _FakeGcpRunner(_RUNNER_IMAGE_REFERENCE)
    services = _gcp_services(api_app.state.services, runner)

    assert services.settings.deployment == deployment
    assert services.settings.gcpbatch.runner_image == runner.runner_image_reference
    assert await _gcpbatch_reasons(services, session) == []


@pytest.mark.parametrize(
    "evidence",
    [
        "no-policy",
        "no-check",
        "wrong-identity",
        "stale-generation",
        "pending",
        "wrong-reference",
    ],
)
async def test_gcpbatch_reasons_refuses_missing_stale_or_pending_evidence(
    api_app, session: AsyncSession, evidence: str
) -> None:
    """Require a completed check for the current policy and image reference."""
    deployment = api_app.state.services.settings.deployment
    runner_reference = _RUNNER_IMAGE_REFERENCE
    if evidence != "no-policy":
        kwargs: dict[str, Any] = {}
        if evidence == "no-check":
            kwargs["include_check"] = False
        elif evidence == "wrong-identity":
            kwargs["check_identity"] = "previous-runner-policy"
        elif evidence == "stale-generation":
            kwargs["check_policy_updated_at"] = _POLICY_UPDATED_AT - timedelta(
                seconds=1
            )
        elif evidence == "pending":
            kwargs.update(checked_at=None, digest=None, reason=None)
        elif evidence == "wrong-reference":
            kwargs["configured_reference"] = (
                "us-east1-docker.pkg.dev/proj/runners/harbor:old"
            )
        await _store_policy_and_check(session, deployment, **kwargs)
    if evidence == "wrong-reference":
        runner_reference = "us-east1-docker.pkg.dev/proj/runners/harbor:ticket44-other"
    runner = _FakeGcpRunner(runner_reference)
    services = _gcp_services(api_app.state.services, runner)

    assert services.settings.deployment == deployment
    assert await _gcpbatch_reasons(services, session) == [_NO_CHECK]


async def test_gcpbatch_reasons_skips_stored_read_when_settings_already_refuse(
    api_app, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Return a configuration refusal before reading the stored check."""
    deployment = api_app.state.services.settings.deployment
    await _store_policy_and_check(session, deployment)
    runner = _FakeGcpRunner(_RUNNER_IMAGE_REFERENCE)
    services = _gcp_services(api_app.state.services, runner)
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *a, **k: ["GE_GCPBATCH__PROJECT is unset"],
    )
    connection = await session.connection()
    statements: list[str] = []

    def record_read(connection, cursor, statement, parameters, context, executemany):
        """Collect SQL touching the runner policy or stored readiness check."""
        del connection, cursor, parameters, context, executemany
        normalized = statement.lower()
        if (
            "runner_preparation_policies" in normalized
            or "runner_contract_checks" in normalized
        ):
            statements.append(statement)

    event.listen(connection.sync_connection, "before_cursor_execute", record_read)
    try:
        reasons = await _gcpbatch_reasons(services, session)
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record_read)

    assert reasons == ["GE_GCPBATCH__PROJECT is unset"]
    assert statements == []


@pytest.mark.parametrize("docker_allowed", [True, False], ids=["mixed", "batch-only"])
async def test_lane_readiness_work_per_authenticated_read(
    api_app,
    client,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    docker_allowed: bool,
) -> None:
    """Count Docker CLI processes and stored Batch reads on the real route."""
    base = api_app.state.services
    services = _gcp_services(base, _FakeGcpRunner(_RUNNER_IMAGE_REFERENCE))
    docker_runner = base.runner_for("docker")
    assert docker_runner is not None
    api_app.state.services = replace(
        services, runners={**services.runners, "docker": docker_runner}
    )
    lanes = ("docker", "gcpbatch") if docker_allowed else ("gcpbatch",)
    allow_only_lanes(api_app, *lanes)
    await _store_policy_and_check(session, services.settings.deployment)
    probe_log = tmp_path / "docker-invocations"
    probe_log.touch()
    command = tmp_path / "docker"
    command.write_text(
        '#!/bin/sh\n[ "$1" = info ] || exit 1\n'
        'printf "%s\\n" "$1" >> "$GE_TEST_DOCKER_LOG"\nprintf \'"test-version"\\n\'\n'
    )
    command.chmod(0o700)
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.require_local_docker",
        _REAL_REQUIRE_LOCAL_DOCKER,
    )

    def probe_environment() -> dict[str, str]:
        """Point the Docker CLI probe at the stub and its invocation log."""
        return {"PATH": str(tmp_path), "GE_TEST_DOCKER_LOG": str(probe_log)}

    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.docker_client_environment",
        probe_environment,
    )
    connection = (await session.connection()).sync_connection
    reads: list[str] = []

    def record_read(_connection, _cursor, statement, _parameters, _context, _many):
        """Count actual SELECT statements touching the stored Batch verdict."""
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "runner_contract_checks" in statement
        ):
            reads.append(statement)

    durations_ms: list[float] = []
    event.listen(connection, "before_cursor_execute", record_read)
    try:
        for _ in range(6):
            started = perf_counter()
            response = await client.get("/run-groups/readiness", headers=as_user(USER))
            durations_ms.append(round((perf_counter() - started) * 1000, 2))
            assert response.status_code == 200, response.text
            by_provider = {lane["provider"]: lane for lane in response.json()["lanes"]}
            assert by_provider["gcpbatch"]["ready"] is True
            assert by_provider["docker"]["ready"] is docker_allowed
    finally:
        event.remove(connection, "before_cursor_execute", record_read)
    probes = probe_log.read_text().splitlines()
    print(
        f"lane readiness route counts: lanes={lanes}, requests={len(durations_ms)}, "
        f"docker_processes={len(probes)}, contract_selects={len(reads)}, "
        f"first_request_ms={durations_ms[0]}, warm_request_ms={durations_ms[1:]}"
    )
    assert len(reads) == 6
    assert probes == ["info"] * (6 if docker_allowed else 0)


async def test_gcpbatch_reasons_tolerates_no_runner_registered(
    api_app, session: AsyncSession
) -> None:
    """Return configuration reasons when the runner has no registered adapter."""
    services = _gcp_services(api_app.state.services, None)

    assert await _gcpbatch_reasons(services, session) == []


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
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    reasons: list[str],
    expected: list[str],
) -> None:
    """Submission queues repairable images while raw readiness retains refusals."""
    from ge_api.services import run_group_lanes as lanes

    deployment = api_app.state.services.settings.deployment
    configured = reasons if len(reasons) > 1 or reasons[0] == "missing bucket" else []
    if not configured:
        await _store_policy_and_check(
            session, deployment, digest=None, reason=reasons[0]
        )
    runner = _FakeGcpRunner(_RUNNER_IMAGE_REFERENCE)
    services = _gcp_services(api_app.state.services, runner)
    monkeypatch.setattr(lanes, "preflight_reasons", lambda *a, **k: configured.copy())
    assert await lanes._gcpbatch_reasons(services, session) == reasons
    assert await lanes.remote_lane_reasons("gcpbatch", services, session) == expected
    assert await lanes._gcpbatch_reasons(services, session) == reasons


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
