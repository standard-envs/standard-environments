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


#: What Harbor's OpenHands `--version` printed into `agent_info.version` in production
#: (489 characters): two Python warnings, then the CLI's own line.
OPENHANDS_OUTPUT = (
    "/opt/openhands-venv/lib/python3.13/site-packages/fastmcp/server/auth/providers/"
    "jwt.py:10: AuthlibDeprecationWarning: authlib.jose module is deprecated, please "
    "use joserfc instead.\nIt will be compatible before version 2.0.0.\n  from "
    "authlib.jose import JsonWebKey, JsonWebToken\n/opt/openhands-venv/lib/python3.13/"
    "site-packages/litellm/llms/custom_httpx/async_client_cleanup.py:66: "
    "DeprecationWarning: There is no current event loop\n  loop = "
    "asyncio.get_event_loop()\nOpenHands version: 0.62.0"
)
#: The same shape from codex: a warning and no version at all.
CODEX_WARNING = (
    "WARNING: proceeding, even though we could not create PATH aliases: Refusing to "
    'create helper binaries under temporary dir "/tmp" '
    '(codex_home: AbsolutePathBuf("/tmp/.codex"))'
)


def _replayed_round(version: str, harness: str = "openhands") -> SimpleNamespace:
    """A round configuration naming *version* as its stored harness version."""
    return SimpleNamespace(
        harness=harness,
        harness_version=version,
        model_name="gpt-6-luna",
        reasoning_effort=PROVIDER_DEFAULT,
        agent_options={},
    )






def test_the_evaluation_config_keeps_only_the_version_the_cli_printed() -> None:
    """A trial recorded with captured output shares the round of one recorded bare."""
    from ge_api.services.evaluation_config import evaluation_config
    from ge_core.models.market import CredentialSource

    def projected(version: str):
        """A retained codex trial whose Harbor-recorded version is *version*."""
        return evaluation_config(
            {
                "agent_info": {
                    "name": "codex",
                    "version": version,
                    "model_info": {"provider": "openai", "name": "gpt-6-luna"},
                },
                "config": {"agent": {"model_name": "openai/gpt-6-luna", "kwargs": {}}},
            },
            credential_source=CredentialSource.BYO_OAUTH,
        )

    clean = projected("0.62.0")
    printed = projected(OPENHANDS_OUTPUT)

    assert clean is not None and printed is not None
    assert printed[0]["harness_version"] == "0.62.0"
    assert printed[1] == clean[1]
    assert projected(CODEX_WARNING) is None






