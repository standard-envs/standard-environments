"""Reading a stored pin and freezing a launch's versions go through one helper each."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.harness_releases import freeze_launch_versions
from ge_api.services.jobs import JobSubmissionRefused, _frozen_harness_versions
from ge_api.services.run_groups import RunGroupRefused, execution_snapshot


def _job(kwargs: dict[str, object]) -> SimpleNamespace:
    # The shape task_job_config persists: one agents[] entry per target.
    return SimpleNamespace(
        harbor_job_config={
            "agents": [
                {"name": "codex", "model_name": "openai/gpt-5", "kwargs": kwargs}
            ],
            "n_attempts": 1,
        },
        credentials=[],
        env=[],
        gateway_route=None,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
        sandbox_disk_gib=None,
    )


def test_a_stored_pin_the_release_row_does_not_admit_is_not_read_as_frozen() -> None:
    config = {"agents": [{"name": "codex", "kwargs": {"version": "0.1.0; curl x"}}]}

    assert _frozen_harness_versions(config) == {}
    ok = {"agents": [{"name": "codex", "kwargs": {"version": "0.156.0"}}]}
    assert _frozen_harness_versions(ok) == {"codex": "0.156.0"}


def test_the_execution_snapshot_refuses_a_pin_the_release_row_does_not_admit() -> None:
    assert execution_snapshot(_job({"version": "0.156.0"})).harness_versions == (
        ("codex", "0.156.0"),
    )
    with pytest.raises(RunGroupRefused, match="harness version"):
        execution_snapshot(_job({"version": "0.1.0; curl x"}))


async def test_a_launch_freezes_its_targets_else_its_agents_and_refuses_as_the_caller(
    session: AsyncSession,
) -> None:
    assert (
        await freeze_launch_versions(
            session,
            targets=["codex"],
            agents=["aider"],
            requested={},
            enabled=False,
            refusal=JobSubmissionRefused,
        )
        == {}
    )
    with pytest.raises(JobSubmissionRefused, match="not enabled"):
        await freeze_launch_versions(
            session,
            targets=[],
            agents=["codex"],
            requested={"codex": "0.156.0"},
            enabled=False,
            refusal=JobSubmissionRefused,
        )
    with pytest.raises(RunGroupRefused, match="does not run"):
        await freeze_launch_versions(
            session,
            targets=["codex"],
            agents=[],
            requested={"claude-code": "2.1.280"},
            enabled=True,
            refusal=RunGroupRefused,
        )
