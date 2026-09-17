"""233c-2: the `beast_ssh`/`cloud_build` runner-image build executors."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from ge_core import runner_image_build
from ge_core.config import GcpBatchSettings, Settings
from ge_core.runner_image_build import (
    RUNNER_IMAGE_BUILD_EXECUTORS,
    RunnerImageBuildOutcome,
    _beast_ssh_build,
    _parse_pushed_digest,
    _parse_registry_and_repository,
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
_MATCHING_DIGEST = "deadbeefdeadbeef"


def _settings(runner_image: str | None) -> Settings:
    return Settings(gcpbatch=GcpBatchSettings(runner_image=runner_image))


@pytest.fixture(autouse=True)
def _matching_checkout_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pushed-image label check is exercised in its own tests; here the
    published image always verifies."""

    async def verified(*args):
        return None

    monkeypatch.setattr(runner_image_build, "_verify_pushed_image", verified)

    @asynccontextmanager
    async def snapshot(root):
        yield root

    monkeypatch.setattr(runner_image_build, "_build_checkout", snapshot)


def test_registry_and_repository_split_on_the_last_slash() -> None:
    assert _parse_registry_and_repository(
        "us-east1-docker.pkg.dev/proj/ge/batch-runner:main"
    ) == ("us-east1-docker.pkg.dev/proj/ge", "batch-runner")


def test_registry_and_repository_strips_a_digest_pinned_reference() -> None:
    assert _parse_registry_and_repository(
        "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "a" * 64
    ) == ("us-east1-docker.pkg.dev/proj/ge", "batch-runner")


def test_registry_and_repository_never_nests_a_custom_repository_name() -> None:
    """233c-2 review finding 9: a custom repository name is not folded under
    `batch-runner` -- it replaces it, one flat segment."""
    assert _parse_registry_and_repository("registry/project/custom-runner:main") == (
        "registry/project",
        "custom-runner",
    )


def test_registry_and_repository_is_none_when_unset() -> None:
    assert _parse_registry_and_repository(None) is None


def test_registry_and_repository_is_none_with_no_slash() -> None:
    """A bare repository name (no registry) is not a valid reference."""
    assert _parse_registry_and_repository("batch-runner:main") is None


def test_parse_pushed_digest_reads_the_scripts_last_line() -> None:
    assert _parse_pushed_digest(_SCRIPT_STDOUT) == (
        "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "b" * 64
    )


def test_parse_pushed_digest_is_none_without_the_line() -> None:
    assert _parse_pushed_digest("some other output\n") is None


async def test_beast_ssh_build_refuses_with_no_runner_image_setting() -> None:
    outcome = await _beast_ssh_build(_MATCHING_DIGEST, _settings(None))

    assert outcome.error is not None
    assert "GE_GCPBATCH__RUNNER_IMAGE" in outcome.error
    assert outcome.argv == []


#: What the snapshot answers the contract probe with (its own process).
_PROBE_STDOUT = _MATCHING_DIGEST + "\n"


def _snapshot_run(*, probe_digest: str = _MATCHING_DIGEST):
    """A `_run_subprocess` double: the probe reports `probe_digest`, the build
    prints the script's stdout; every argv is recorded."""
    seen: list[list[str]] = []

    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        seen.append(argv)
        if argv[:4] == ["uv", "run", "python", "-c"]:
            return 0, probe_digest + "\n", ""
        return 0, _SCRIPT_STDOUT, ""

    return seen, fake_run


async def test_beast_ssh_build_does_not_gate_on_the_checkout_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """426: the contract is the schema plus the Harbor pin; source bytes never
    refuse a build. Red before: the old in-process guard refused."""
    seen, fake_run = _snapshot_run()
    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert outcome.error is None
    assert [argv[:4] for argv in seen] == [
        ["uv", "run", "python", "-c"],
        ["uv", "run", "python", runner_image_build._BUILD_SCRIPT],
    ]


async def test_beast_ssh_build_refuses_a_snapshot_whose_own_contract_differs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r1 on PR 424: a checkout whose schema or Harbor pin moved past the
    requesting worker must not overwrite the mutable tag; the probe runs in the
    snapshot's own process, never this one. Red before: the build pushed."""
    seen, fake_run = _snapshot_run(probe_digest="feedfacefeedface")
    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert outcome.error == (
        f"checkout contract feedfacefeedface != requested {_MATCHING_DIGEST}"
    )
    assert outcome.argv == []
    assert [argv[:4] for argv in seen] == [["uv", "run", "python", "-c"]]


async def test_beast_ssh_build_refuses_an_unreadable_snapshot_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        seen.append(argv)
        return 1, "", "ModuleNotFoundError: ge_core"

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert outcome.error is not None
    assert outcome.error.startswith("cannot read the snapshot's contract")
    assert len(seen) == 1


async def test_beast_ssh_build_invokes_the_exact_command_and_records_the_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Red before: without this the executor never actually runs a build."""
    seen: dict[str, object] = {}

    async def fake_run(
        argv: list[str], env: dict[str, str], cwd: str
    ) -> tuple[int, str, str]:
        if argv[:4] == ["uv", "run", "python", "-c"]:
            return 0, _PROBE_STDOUT, ""
        seen["argv"] = argv
        seen["env"] = env
        seen["cwd"] = cwd
        return 0, _SCRIPT_STDOUT, ""

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert seen["argv"] == [
        "uv",
        "run",
        "python",
        "scripts/build_batch_runner_image.py",
        "--registry",
        "us-east1-docker.pkg.dev/proj/ge",
        "--repository",
        "batch-runner",
        "--provider",
        "gcpbatch",
        "--image-version",
        "main",  # round 4: the configured tag is published, not the script default
    ]
    assert seen["env"]["DOCKER_HOST"] == "ssh://beast"
    assert isinstance(outcome, RunnerImageBuildOutcome)
    assert outcome.error is None
    assert outcome.pushed_digest == (
        "us-east1-docker.pkg.dev/proj/ge/batch-runner@sha256:" + "b" * 64
    )
    assert outcome.env_keys == ["DOCKER_HOST"]


async def test_beast_ssh_build_invokes_a_custom_repository_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """233c-2 review finding 9: `custom-runner`, not a nested `.../batch-runner/
    custom-runner` path."""
    seen: dict[str, object] = {}

    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        if argv[:4] == ["uv", "run", "python", "-c"]:
            return 0, _PROBE_STDOUT, ""
        seen["argv"] = argv
        return 0, "pushed registry/project/custom-runner@sha256:" + "c" * 64 + "\n", ""

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("registry/project/custom-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert seen["argv"] == [
        "uv",
        "run",
        "python",
        "scripts/build_batch_runner_image.py",
        "--registry",
        "registry/project",
        "--repository",
        "custom-runner",
        "--provider",
        "gcpbatch",
        "--image-version",
        "main",
    ]
    assert outcome.pushed_digest == "registry/project/custom-runner@sha256:" + "c" * 64


async def test_beast_ssh_build_records_a_nonzero_exit_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        if argv[:4] == ["uv", "run", "python", "-c"]:
            return 0, _PROBE_STDOUT, ""
        return 1, "", "docker: buildx build failed\nssh: connection refused\n"

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert outcome.pushed_digest is None
    assert outcome.error is not None
    assert "exit 1" in outcome.error
    assert "connection refused" in outcome.error


async def test_beast_ssh_build_records_a_missing_pushed_line_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(argv, env, cwd):  # noqa: ANN001 -- test double
        if argv[:4] == ["uv", "run", "python", "-c"]:
            return 0, _PROBE_STDOUT, ""
        return 0, "docker buildx build ...\n", ""

    monkeypatch.setattr(runner_image_build, "_run_subprocess", fake_run)
    settings = _settings("us-east1-docker.pkg.dev/proj/ge/batch-runner:main")

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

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

    outcome = await _beast_ssh_build(_MATCHING_DIGEST, settings)

    assert outcome.pushed_digest is None
    assert "TimeoutError" in outcome.error


async def test_run_subprocess_kills_and_awaits_the_child_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """233c-2 review finding 5: red before -- `wait_for` cancelling
    `communicate()` never touched the child, leaking it forever."""
    import asyncio

    calls: list[str] = []
    exec_kwargs: dict = {}

    class _FakeProcess:
        returncode = None
        pid = 4242

        async def communicate(self) -> tuple[bytes, bytes]:
            calls.append("communicate")
            await asyncio.sleep(10)
            raise AssertionError("unreachable")

        def kill(self) -> None:
            calls.append("kill")

        async def wait(self) -> int:
            calls.append("wait")
            return -9

    async def fake_create_subprocess_exec(*args, **kwargs):  # noqa: ANN001,ANN002
        exec_kwargs.update(kwargs)
        return _FakeProcess()

    def fake_killpg(pgid: int, sig: int) -> None:
        calls.append(f"killpg:{pgid}:{int(sig)}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(runner_image_build.os, "killpg", fake_killpg)
    monkeypatch.setattr(runner_image_build, "_BUILD_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(TimeoutError):
        await runner_image_build._run_subprocess(["true"], {}, ".")

    # Round 1 #11: the whole start_new_session group dies, not only `uv run`.
    assert exec_kwargs["start_new_session"] is True
    assert calls == ["communicate", "killpg:4242:9", "wait"]


async def test_cloud_build_executor_is_not_implemented() -> None:
    executor = RUNNER_IMAGE_BUILD_EXECUTORS["cloud_build"]

    with pytest.raises(NotImplementedError, match="233c-2"):
        await executor.build(_MATCHING_DIGEST, _settings(None))


def test_registry_has_both_environment_rows() -> None:
    assert set(RUNNER_IMAGE_BUILD_EXECUTORS) == {"beast_ssh", "cloud_build"}


def test_a_configured_tag_is_forwarded_as_image_version() -> None:
    """Round 4 (Codex): `registry/project/runner:stable` must publish `:stable`."""
    assert runner_image_build._parse_tag("reg/proj/runner:stable") == "stable"
    assert runner_image_build._parse_tag("reg/proj/runner") is None
    assert runner_image_build._parse_tag("reg/proj/runner@sha256:" + "a" * 64) is None
