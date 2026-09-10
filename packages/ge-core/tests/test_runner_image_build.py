"""233c-2: the `beast_ssh`/`cloud_build` runner-image build executors."""

from __future__ import annotations

import pytest

from ge_core import runner_image_build
from ge_core.config import GcpBatchSettings, Settings
from ge_core.runner_image_build import (
    RUNNER_IMAGE_BUILD_EXECUTORS,
    RunnerImageBuildOutcome,
    _beast_ssh_build,
    _parse_pushed_digest,
    _registry_from_runner_image,
)

# The real script's own stdout shape (`scripts/build_batch_runner_image.py`
# `main()`): the docker command line, an optional `GE_GCPBATCH__RUNNER_IMAGE=`
# line, then `pushed <ref>` last.
_SCRIPT_STDOUT = (
    "docker buildx build --platform linux/amd64 -t us-east1-docker.pkg.dev/"
    "proj/ge/batch-runner:main -f images/batch-runner/Dockerfile --push .\n"
    "GE_GCPBATCH__RUNNER_IMAGE=us-east1-docker.pkg.dev/proj/ge/batch-runner:main\n"
    "pushed us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "b" * 64 + "\n"
)


def _settings(runner_image: str | None) -> Settings:
    return Settings(gcpbatch=GcpBatchSettings(runner_image=runner_image))


def test_registry_derivation_strips_the_tag_the_way_the_makefile_sed_does() -> None:
    assert (
        _registry_from_runner_image("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")
        == "us-east1-docker.pkg.dev/proj/ge"
    )


def test_registry_derivation_strips_a_digest_pinned_reference() -> None:
    assert (
        _registry_from_runner_image(
            "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "a" * 64
        )
        == "us-east1-docker.pkg.dev/proj/ge"
    )


def test_registry_derivation_is_none_when_unset() -> None:
    assert _registry_from_runner_image(None) is None


def test_parse_pushed_digest_reads_the_scripts_last_line() -> None:
    assert _parse_pushed_digest(_SCRIPT_STDOUT) == (
        "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "b" * 64
    )


def test_parse_pushed_digest_is_none_without_the_line() -> None:
    assert _parse_pushed_digest("some other output\n") is None


async def test_beast_ssh_build_refuses_with_no_runner_image_setting() -> None:
    outcome = await _beast_ssh_build("digest", _settings(None))

    assert outcome.error is not None
    assert "GE_GCPBATCH__RUNNER_IMAGE" in outcome.error
    assert outcome.argv == []


async def test_beast_ssh_build_invokes_the_exact_command_and_records_the_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Red before: without this the executor never actually runs a build."""
    seen: dict[str, object] = {}

    async def fake_run(
        argv: list[str], env: dict[str, str], cwd: str
    ) -> tuple[int, str, str]:
        seen["argv"] = argv
        seen["env"] = env
        seen["cwd"] = cwd
        return 0, _SCRIPT_STDOUT, ""

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build("deadbeef", settings)

    assert seen["argv"] == [
        "uv",
        "run",
        "python",
        "scripts/build_batch_runner_image.py",
        "--registry",
        "us-east1-docker.pkg.dev/proj/ge",
    ]
    assert seen["env"]["DOCKER_HOST"] == "ssh://beast"
    assert isinstance(outcome, RunnerImageBuildOutcome)
    assert outcome.error is None
    assert outcome.pushed_digest == (
        "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "b" * 64
    )
    assert outcome.env_keys == ["DOCKER_HOST"]


async def test_beast_ssh_build_records_a_nonzero_exit_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        return 1, "", "docker: buildx build failed\nssh: connection refused\n"

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build("deadbeef", settings)

    assert outcome.pushed_digest is None
    assert outcome.error is not None
    assert "exit 1" in outcome.error
    assert "connection refused" in outcome.error


async def test_beast_ssh_build_records_a_missing_pushed_line_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        return 0, "docker buildx build ...\n", ""

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build("deadbeef", settings)

    assert outcome.pushed_digest is None
    assert outcome.error is not None
    assert "pushed" in outcome.error


async def test_beast_ssh_build_records_a_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        raise TimeoutError("build did not finish in time")

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build("deadbeef", settings)

    assert outcome.pushed_digest is None
    assert "TimeoutError" in outcome.error


async def test_cloud_build_executor_is_not_implemented() -> None:
    executor = RUNNER_IMAGE_BUILD_EXECUTORS["cloud_build"]

    with pytest.raises(NotImplementedError, match="233c-2"):
        await executor.build("deadbeef", _settings(None))


def test_registry_has_both_environment_rows() -> None:
    assert set(RUNNER_IMAGE_BUILD_EXECUTORS) == {"beast_ssh", "cloud_build"}
