"""Source-selected build code stays on the separate, keyless Docker host."""

import socket

import pytest

from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_orchestrator import runner_build_executor as module


@pytest.mark.parametrize(
    "host",
    [
        None,
        "unix:///var/run/docker.sock",
        "tcp://remote:2376",
        "ssh://localhost",
        "ssh://127.0.0.1",
        "ssh://[::1]",
        "ssh://127.1",
        "ssh://127.0001",
        "ssh://2130706433",
        "ssh://0177.0.0.1",
        "ssh://0x7f000001",
        "ssh://0.0.0.0",
        "ssh://0",
        "ssh://[::]",
        "ssh://[::ffff:127.0.0.1]",
        "ssh://[::ffff:0.0.0.0]",
        "ssh://localhost.",
        "ssh://127.0.0.1.",
    ],
)
def test_signing_refuses_local_or_non_ssh_execution(host):
    """No signing request can run selected source on a local Docker host."""
    with pytest.raises(RunnerPublicationConfigurationError):
        module.remote_target(host)


@pytest.mark.parametrize(
    ("host", "target"),
    [
        ("ssh://build@runner.example.invalid:2222", "build@runner.example.invalid"),
        ("ssh://203.0.113.2", "203.0.113.2"),
        ("ssh://0xcb007102", "203.0.113.2"),
    ],
)
def test_remote_targets_preserve_hostnames_and_normalize_ipv4_literals(host, target):
    """Literal parsing needs no resolver and preserves remote hostname targets."""
    actual, options, port = module.remote_target(host)
    assert actual == target
    assert "ForwardAgent=no" in options
    assert port == (2222 if host.endswith(":2222") else None)


@pytest.mark.parametrize("name", [socket.gethostname(), socket.getfqdn()])
@pytest.mark.parametrize("suffix", ["", "."])
def test_signing_refuses_the_current_host_name(name, suffix):
    """A literal current-host SSH target cannot disguise local execution."""
    with pytest.raises(RunnerPublicationConfigurationError):
        module.remote_target("ssh://" + name + suffix)


@pytest.mark.parametrize("status", [0, 42, 1])
async def test_source_execution_and_cleanup_use_only_remote_ssh(tmp_path, status):
    """Only a credential-free Git bundle crosses the remote execution boundary."""
    checkout = tmp_path / "source"
    checkout.mkdir()
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    calls = []
    environment = {
        "DOCKER_HOST": "ssh://build@remote-builder:2222",
        "GE_RUNNER_PUBLICATION__SIGNING_KEY_FILE": "/private/signer.pem",
        "SSH_AUTH_SOCK": "/private/agent.sock",
    }

    async def run(argv, **kwargs):
        """Capture boundary commands without SSH, Docker, or source execution."""
        calls.append(argv)
        assert argv[0] in {"git", "ssh", "scp"}
        if argv[0] == "ssh" and "mktemp" in argv[-1]:
            return 0, "/var/cache/ge-runner-builds/ge-source.fixture123\n", ""
        if argv[0] == "ssh" and "runner_contract_digest" in argv[-1]:
            return status, request.contract, ""
        if argv[0] == "ssh" and "uv run" in argv[-1]:
            return status, "pushed registry.test/ge/runner@sha256:" + "c" * 64, ""
        return 0, "", ""

    if status:
        with pytest.raises(
            Exception, match="toolchain differs|remote runner image build failed"
        ):
            await module.remote_build(request, checkout, environment, run)
    else:
        assert (
            await module.remote_build(request, checkout, environment, run)
        ).startswith("pushed ")
    assert calls[0] == [
        "git",
        "bundle",
        "create",
        str(tmp_path / "source.bundle"),
        "HEAD",
    ]
    transfer = next(argv for argv in calls if argv[0] == "scp")
    assert transfer[-2] == str(tmp_path / "source.bundle")
    assert transfer[-1].endswith("/source.bundle")
    execution = next(
        argv for argv in calls if argv[0] == "ssh" and "uv run" in argv[-1]
    )
    script = execution[-1]
    assert "env -i" in script
    assert request.source_commit in script and "git rev-parse HEAD" in script
    assert "GE_RUNNER_PUBLICATION" not in script and "SSH_AUTH_SOCK" not in script
    assert "DOCKER_HOST=unix:///var/run/docker.sock" in script
    assert "ssh://build@remote-builder" not in script and "/private/" not in script
    assert "source.bundle" in script and ".git/config" not in script
    assert "rm -rf -- /var/cache/ge-runner-builds/ge-source.fixture123" in calls[-1][-1]
    for argv in calls[1:]:
        assert "ForwardAgent=no" in argv and "ClearAllForwardings=yes" in argv
        assert argv[1:3] == ["-F", "/dev/null"]


@pytest.mark.parametrize("status", [1, 42, 255])
@pytest.mark.parametrize("phase", ["bundle", "allocate", "transfer", "probe", "build"])
async def test_failed_remote_commands_remain_retryable(tmp_path, phase, status):
    """Process failures remain retryable through transport and probe boundaries."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    calls = []

    async def run(argv, **kwargs):
        """Fail one real command boundary with a transient process exit."""
        calls.append(argv)
        current = (
            "bundle"
            if argv[0] == "git"
            else "transfer"
            if argv[0] == "scp"
            else "allocate"
            if "mktemp" in argv[-1]
            else "probe"
            if "runner_contract_digest" in argv[-1]
            else "build"
            if "uv run" in argv[-1]
            else "cleanup"
        )
        if current == phase:
            return status, request.contract, "temporary failure"
        if current == "allocate":
            return 0, "/var/cache/ge-runner-builds/ge-source.retry123", ""
        return 0, request.contract, ""

    with pytest.raises(RuntimeError):
        await module.remote_build(
            request, tmp_path, {"DOCKER_HOST": "ssh://remote-builder"}, run
        )
    assert all(argv[0] != "uv" for argv in calls)


async def test_only_a_successful_mismatching_probe_is_permanent(tmp_path):
    """Permanent refusal requires successful incompatible contract metadata."""
    from temporalio.exceptions import ApplicationError

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    calls = []

    async def run(argv, **kwargs):
        """Return a valid transport with the wrong contract and record cleanup."""
        calls.append(argv)
        if "mktemp" in argv[-1]:
            return 0, "/var/cache/ge-runner-builds/ge-source.mismatch123", ""
        return 0, "wrong-contract", ""

    with pytest.raises(ApplicationError, match="toolchain differs") as error:
        await module.remote_build(
            request, tmp_path, {"DOCKER_HOST": "ssh://remote-builder"}, run
        )
    assert error.value.non_retryable
    assert not any("build_batch_runner_image.py" in argv[-1] for argv in calls)
    assert "rm -rf" in calls[-1][-1]


@pytest.mark.parametrize("missing_checkout", [False, True])
async def test_real_bundle_keeps_detached_source_provenance_without_host_config(
    tmp_path,
    missing_checkout,
):
    """Git bundles preserve detached provenance and exclude signer configuration."""
    import importlib.util
    import os
    import shlex
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    signer_home = tmp_path / "signer-home"
    remote_home = tmp_path / "remote-home"
    source = tmp_path / "authorized-source"
    remote_scratch = tmp_path / "remote-scratch"
    for directory in (signer_home, remote_home, source, remote_scratch):
        directory.mkdir()
    local_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(signer_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }

    def git(*args, cwd=source):
        """Operate only on the scratch repository with isolated Git identity/config."""
        return subprocess.check_output(
            ["git", *args], cwd=cwd, env=local_env, text=True
        ).strip()

    git("init", "-q", "--initial-branch=main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (source / "recipe").write_text("authorized source")
    git("add", "recipe")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "authorized")
    selected = git("rev-parse", "HEAD")
    (source / "recipe").write_text("newer source")
    git("add", "recipe")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "newer")
    newer = git("rev-parse", "HEAD")
    git("checkout", "--quiet", "--detach", selected)
    git(
        "config",
        "remote.origin.url",
        "https://example.invalid/private-config-not-in-bundle",
    )
    git("init", "-q", "--initial-branch=main", cwd=remote_home)
    git("config", "user.name", "Fixture", cwd=remote_home)
    git("config", "user.email", "fixture@example.invalid", cwd=remote_home)
    (remote_home / "recipe").write_text("unrelated default checkout")
    git("add", "recipe", cwd=remote_home)
    git("-c", "commit.gpgsign=false", "commit", "-qm", "fallback", cwd=remote_home)
    private = signer_home / "private.pem"
    private.write_text("fixture key marker; never transferred")
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, selected
    )
    tools = remote_home / ".local" / "bin"
    tools.mkdir(parents=True)
    uv = tools / "uv"
    temp_probe = (
        "import os,pathlib,tempfile; "
        "root=pathlib.Path(os.environ['TMPDIR']); "
        "assert root.is_dir() and root.stat().st_mode & 0o777 == 0o700; "
        "temporary=tempfile.TemporaryDirectory(); "
        "assert pathlib.Path(temporary.name).parent == root; "
        "marker='probe-temp' if '-c' in __import__('sys').argv[1:] else 'build-temp'; "
        "pathlib.Path(os.environ['HOME'],marker).write_text(temporary.name); "
        "temporary.cleanup()"
    )
    temp_command = (
        ""
        if missing_checkout
        else (shlex.join([sys.executable, "-c", temp_probe]) + ' "$@"\n')
    )
    uv.write_text(
        "#!/bin/sh\nset -eu\n"
        'test -z "${GE_RUNNER_PUBLICATION__SIGNING_KEY_FILE:-}"\n'
        'test -z "${SSH_AUTH_SOCK:-}"\n'
        'test "$DOCKER_HOST" = "unix:///var/run/docker.sock"\n'
        'test "$DOCKER_CONTEXT" = "default"\n'
        + temp_command
        + 'if [ "$4" = "-c" ]; then\n'
        f'  printf "%s\\n" "{request.contract}"\n'
        'else\n  git status --porcelain > "$HOME/build-status"\n'
        '  git rev-parse HEAD > "$HOME/build-head"\n'
        '  git rev-parse --abbrev-ref HEAD > "$HOME/build-branch"\n'
        '  printf "%s\\n" "pushed registry.test/ge/runner@sha256:'
        + "c" * 64
        + '"\nfi\n'
    )
    uv.chmod(0o700)
    advertised = "/var/cache/ge-runner-builds/ge-source.real123"
    calls = []

    async def run(argv, *, cwd, env):
        """Execute Git and remote shell logic through a local SSH fixture."""
        calls.append(argv)
        if argv[0] == "scp":
            shutil.copyfile(argv[-2], remote_scratch / "source.bundle")
            return 0, "", ""
        if argv[0] == "ssh":
            if "mktemp" in argv[-1]:
                return 0, advertised, ""
            if "rm -rf" in argv[-1]:
                return 0, "", ""
            if missing_checkout and "build_batch_runner_image.py" in argv[-1]:
                shutil.rmtree(remote_scratch / "source")
            remote_env = {**local_env, "HOME": str(remote_home)}
            result = subprocess.run(
                ["sh", "-c", argv[-1].replace(advertised, str(remote_scratch))],
                cwd=remote_home,
                env=remote_env,
                capture_output=True,
                text=True,
            )
        else:
            assert argv[0] == "git"
            result = subprocess.run(
                argv, cwd=cwd, env=local_env, capture_output=True, text=True
            )
        return result.returncode, result.stdout, result.stderr

    environment = {
        **local_env,
        "DOCKER_HOST": "ssh://remote-builder",
        "GE_RUNNER_PUBLICATION__SIGNING_KEY_FILE": str(private),
        "SSH_AUTH_SOCK": str(signer_home / "agent.sock"),
    }
    if missing_checkout:
        with pytest.raises(RuntimeError, match="remote runner image build failed"):
            await module.remote_build(request, source, environment, run)
        assert not (remote_home / "build-head").exists()
        assert (remote_home / "recipe").read_text() == "unrelated default checkout"
        assert "rm -rf" in calls[-1][-1]
        return
    assert (await module.remote_build(request, source, environment, run)).startswith(
        "pushed "
    )
    for phase in ("probe", "build"):
        temporary = Path((remote_home / f"{phase}-temp").read_text())
        assert temporary.parent == remote_scratch / "tmp"
        assert not temporary.exists()
    remote_source = remote_scratch / "source"
    assert git("rev-parse", "HEAD", cwd=remote_source) == selected
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=remote_source) == "HEAD"
    assert git("status", "--porcelain", cwd=remote_source) == ""
    assert (remote_source / "recipe").read_text() == "authorized source"
    assert (
        "private-config-not-in-bundle"
        not in (remote_source / ".git" / "config").read_text()
    )
    assert str(signer_home) not in (remote_source / ".git" / "config").read_text()
    assert (
        subprocess.run(
            ["git", "cat-file", "-e", newer],
            cwd=remote_source,
            env=local_env,
            capture_output=True,
        ).returncode
        != 0
    )
    assert (remote_home / "build-head").read_text().strip() == selected
    assert (remote_home / "build-branch").read_text().strip() == "HEAD"
    assert (remote_home / "build-status").read_text() == ""
    assert all(argv[0] != "uv" for argv in calls)

    builder_path = (
        Path(__file__).resolve().parents[3] / "scripts" / "build_batch_runner_image.py"
    )
    spec = importlib.util.spec_from_file_location(
        "fixture_bundle_builder", builder_path
    )
    assert spec is not None and spec.loader is not None
    import sys

    builder = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = builder
    try:
        spec.loader.exec_module(builder)
        assert builder._current_source_commit(remote_source) == selected
        assert (
            builder._current_source_branch(remote_source) == "detached@" + selected[:12]
        )
        builder._refuse_if_dirty(allow_dirty=False, repo_root=remote_source)
    finally:
        sys.modules.pop(spec.name, None)


async def test_remote_execution_ignores_persisted_catalog_docker_context(tmp_path):
    """Saved contexts cannot redirect the generated remote Docker environment."""
    import os
    import shutil
    import subprocess

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip(
            "Docker CLI is required for offline context precedence verification"
        )
    home = tmp_path / "build-home"
    tools = home / ".local/bin"
    tools.mkdir(parents=True)
    (tools / "docker").symlink_to(docker)
    remote_env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "DOCKER_CONFIG": str(home / ".docker"),
    }
    for args in (
        [
            "context",
            "create",
            "catalog",
            "--docker",
            "host=ssh://catalog.example.invalid",
        ],
        ["context", "use", "catalog"],
    ):
        subprocess.run([docker, *args], env=remote_env, check=True, capture_output=True)
    assert (
        subprocess.check_output(
            [docker, "context", "show"], env=remote_env, text=True
        ).strip()
        == "catalog"
    )
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    checked = []

    async def run(argv, **kwargs):
        """Inspect the generated environment without contacting a Docker daemon."""
        if "mktemp" in argv[-1]:
            return 0, "/var/cache/ge-runner-builds/ge-source.context123", ""
        if argv[0] == "ssh" and "uv run" in argv[-1]:
            clean_env = argv[-1].split("; exec ", 1)[1].split("uv run", 1)[0]
            for command, expected in (
                ("docker context show", "default"),
                (
                    "docker context inspect default "
                    "--format '{{.Endpoints.docker.Host}}'",
                    "unix:///var/run/docker.sock",
                ),
            ):
                result = subprocess.run(
                    ["sh", "-c", clean_env + command],
                    env=remote_env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                assert result.stdout.strip() == expected
            checked.append(argv[-1])
            return (
                0,
                request.contract if "runner_contract_digest" in argv[-1] else "pushed",
                "",
            )
        return 0, "", ""

    assert (
        await module.remote_build(
            request, tmp_path, {"DOCKER_HOST": "ssh://remote-builder"}, run
        )
        == "pushed"
    )
    assert len(checked) == 2
