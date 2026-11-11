"""Reading a stored pin and freezing a launch's versions go through one helper each."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.harness_releases import (
    HarnessVersionRefused,
    freeze_launch_versions,
    release_digests,
)
from ge_api.services.jobs import (
    JobSubmissionRefused,
    _frozen_harness_versions,
    task_job_config,
)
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


async def test_completing_an_agy_round_replays_its_pin_without_the_digests(
    session: AsyncSession,
) -> None:
    """The 1.1.28 round from 2026-10-01: digests travel with the pin, never as an
    option, so the replayed launch asks only for `harness_versions`."""
    from ge_api.services.round_completion import _replayed_launch

    job = _job(
        {
            "version": "1.1.28",
            "version_digests": "linux_x64=sha256:" + "0" * 64,
            "max_turns": 12,
        }
    )
    job.harbor_job_config["agents"][0].update(
        name="antigravity-cli", model_name="antigravity/gemini-3.8-flash-high"
    )
    job.model_route = None
    progress = SimpleNamespace(
        configuration=SimpleNamespace(
            harness="antigravity-cli",
            harness_version="1.1.28",
            model_name="gemini-3.8-flash-high",
            reasoning_effort=PROVIDER_DEFAULT,
            agent_options={"max_turns": 12},
        )
    )

    request = await _replayed_launch(session, None, job, progress.configuration)  # type: ignore[arg-type]

    assert request.harness_versions == {"antigravity-cli": "1.1.28"}
    assert request.agent_options == {"max_turns": 12}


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


# agy 1.1.28's linux digests, recorded by adapters/github_releases._artifact.
_X64 = "sha256:074ff4f732a750ad727aeed5fc82ed34b1fb72fda2a6ceba6c8e652ffd0a94b0"
_ARM = "sha256:789420d2937393498eb158c4af8321d78c387e31c861db0c79627879509aa8a8"
_AGY_DIGESTS = f"linux_arm64={_ARM},linux_x64={_X64}"


async def _agy_release(session: AsyncSession, version: str, artifact) -> None:
    from datetime import UTC, datetime

    from ge_api.db.tables import HarnessReleaseRow

    now = datetime.now(UTC)
    session.add(
        HarnessReleaseRow(
            harness="antigravity-cli",
            version=version,
            published_at=now,
            source="github",
            first_seen_at=now,
            last_seen_at=now,
            artifact=artifact,
        )
    )
    await session.flush()


async def test_a_pinned_agy_launch_reads_the_digests_its_release_recorded(
    session: AsyncSession,
) -> None:
    await _agy_release(
        session,
        "1.1.28",
        {
            "url": "https://github.com/google-antigravity/antigravity-cli/releases/"
            "download/1.1.28/agy_cli_linux_x64.tar.gz",
            "digest": _X64,
            "member": "antigravity",
            "platform_digests": {"linux_x64": _X64, "linux_arm64": _ARM},
        },
    )

    digests = await release_digests(
        session, {"antigravity-cli": "1.1.28", "codex": "0.156.0"}
    )

    assert digests == {"antigravity-cli": _AGY_DIGESTS}


async def test_an_agy_release_recorded_without_digests_cannot_be_launched(
    session: AsyncSession,
) -> None:
    await _agy_release(session, "1.0.4", None)

    with pytest.raises(HarnessVersionRefused, match="no recorded release digests"):
        await release_digests(session, {"antigravity-cli": "1.0.4"})


def test_the_job_config_carries_the_digests_beside_the_version(tmp_path) -> None:
    """The job config carries the digests beside the version."""
    task = SimpleNamespace(archive_digest="sha256:" + "a" * 64)

    config = task_job_config(
        task,  # type: ignore[arg-type]
        agents=["antigravity-cli"],
        harness_versions={"antigravity-cli": "1.1.28"},
        release_digests={"antigravity-cli": _AGY_DIGESTS},
    )

    assert config["agents"][0]["kwargs"] == {
        "version": "1.1.28",
        "version_digests": _AGY_DIGESTS,
    }


def test_a_retry_snapshot_keeps_the_digests_out_of_the_replayed_options() -> None:
    job = _job({"version": "1.1.28", "version_digests": _AGY_DIGESTS})
    job.harbor_job_config["agents"][0]["name"] = "antigravity-cli"

    snapshot = execution_snapshot(job)

    assert snapshot.harness_versions == (("antigravity-cli", "1.1.28"),)
    assert snapshot.agent_kwargs == ()
