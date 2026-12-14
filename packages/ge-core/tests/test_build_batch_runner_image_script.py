"""233a: OCI-label baking and the clean-tree gate in the batch-runner build
script, unit-tested without a real docker/harbor build (see PROGRESS)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "build_batch_runner_image.py"


def _load():
    spec = importlib.util.spec_from_file_location("build_batch_runner_image", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclasses resolves string annotations via sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "f.txt").write_text("1")
    subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=repo, check=True)
    return repo


def test_a_clean_tree_does_not_raise(tmp_path: Path) -> None:
    mod = _load()
    repo = _repo(tmp_path)
    mod._refuse_if_dirty(allow_dirty=False, repo_root=repo)  # must not raise


def test_a_dirty_tree_is_refused_without_the_flag(tmp_path: Path) -> None:
    mod = _load()
    repo = _repo(tmp_path)
    (repo / "f.txt").write_text("2")  # uncommitted change

    with pytest.raises(mod.DirtyCheckout, match="dirty tree"):
        mod._refuse_if_dirty(allow_dirty=False, repo_root=repo)


def test_allow_dirty_bypasses_the_refusal(tmp_path: Path) -> None:
    mod = _load()
    repo = _repo(tmp_path)
    (repo / "f.txt").write_text("2")  # uncommitted change

    mod._refuse_if_dirty(allow_dirty=True, repo_root=repo)  # must not raise


def test_current_source_commit_reads_head(tmp_path: Path) -> None:
    mod = _load()
    repo = _repo(tmp_path)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert mod._current_source_commit(repo) == head.lower()


def test_current_source_branch_reads_the_branch_name(tmp_path: Path) -> None:
    mod = _load()
    repo = _repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "branch", "-m", "feature-x"], check=True)

    assert mod._current_source_branch(repo) == "feature-x"


def test_current_source_branch_names_a_detached_head(tmp_path: Path) -> None:
    mod = _load()
    repo = _repo(tmp_path)
    head = mod._current_source_commit(repo)
    subprocess.run(["git", "-C", str(repo), "checkout", "--quiet", head], check=True)

    assert mod._current_source_branch(repo) == f"detached@{head[:12]}"


#: The fields every build has; `ge_core_wheel` only for `CODE_PROVIDERS`.
COMMON = dict(
    harbor_url="https://example.invalid/fork",
    harbor_commit="a" * 40,
    harbor_wheel="harbor-0.1-py3-none-any.whl",
    rewardkit_wheel="harbor_rewardkit-0.1-py3-none-any.whl",
    requirements="r" * 16,
    bootstrap="b" * 16,
    source_commit="deadbeef",
    source_branch="main",
    built_at="2026-09-09T00:00:00Z",
    tag="repo:main",
)


def test_build_args_bake_the_contract_and_provenance_labels() -> None:
    mod = _load()
    args = mod.BuildInputs(**COMMON).build_args()

    assert args["HARBOR_COMMIT"] == "a" * 40
    assert args["GE_REQUIREMENTS"] == "r" * 16
    assert args["GE_BOOTSTRAP"] == "b" * 16
    assert args["GE_SOURCE_COMMIT"] == "deadbeef"
    assert args["GE_SOURCE_BRANCH"] == "main"
    assert args["GE_BUILT_AT"] == "2026-09-09T00:00:00Z"


def test_a_runner_image_carries_no_ge_core() -> None:
    """Each job ships its own ge-core; an image that baked one would run it."""
    mod = _load()
    args = mod.BuildInputs(**COMMON, provider="gcpbatch").build_args()
    assert "GE_CORE_WHEEL" not in args
    assert "GE_WORKSPACE_WHEELS" not in args
    assert "gcpbatch" not in mod.CODE_PROVIDERS


@pytest.mark.parametrize("provider", ["gcpbatch", "catalogsync"])
def test_docker_command_selects_the_requested_target(
    tmp_path: Path, provider: str
) -> None:
    mod = _load()
    inputs = mod.BuildInputs(**COMMON, provider=provider)

    command = inputs.docker_command(push=False, context=tmp_path)

    target_index = command.index("--target")
    assert command[target_index + 1] == provider


def test_the_image_requirements_never_name_a_workspace_member() -> None:
    """Real export against this checkout: the members go in as wheels instead."""
    from ge_core.runner_code import export_requirements, uv_export, workspace_members

    mod = _load()
    requirements = [
        line.strip()
        for line in export_requirements(mod.REPO_ROOT).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not [line for line in requirements if line.startswith("-e ")]
    assert not [line for line in requirements if line.startswith("ge-")]
    assert not [line for line in requirements if line.startswith("claude-agent-sdk")]
    members = workspace_members(uv_export(mod.REPO_ROOT, "--no-emit-project"))
    assert "packages/ge-cloud-run-identity" in members


def test_catalogsync_build_args_carry_ge_core_and_its_workspace_wheels() -> None:
    mod = _load()
    staged = mod.BuildInputs(
        **COMMON,
        provider="catalogsync",
        ge_core_wheel="ge_core-0.1-py3-none-any.whl",
        workspace_wheels=(
            "ge_cloud_run_identity-0.1.0-py3-none-any.whl",
            "ge_other-0.2.0-py3-none-any.whl",
        ),
    )
    args = staged.build_args()
    assert "catalogsync" in mod.CODE_PROVIDERS
    assert args["GE_CORE_WHEEL"] == "ge_core-0.1-py3-none-any.whl"
    assert args["GE_WORKSPACE_WHEELS"] == (
        "ge_cloud_run_identity-0.1.0-py3-none-any.whl ge_other-0.2.0-py3-none-any.whl"
    )
    assert "--build-arg" in staged.docker_command(push=False, context=Path("/ctx"))


def test_the_retired_aws_runner_is_no_provider_or_target() -> None:
    """The AWS Batch lane is gone: no build provider, repository or Dockerfile stage."""
    mod = _load()
    assert set(mod.PROVIDER_REPOSITORIES) == {"gcpbatch", "catalogsync"}
    assert "AS awsbatch" not in mod.DOCKERFILE.read_text()


def test_the_retired_skill2env_runner_is_no_provider_or_target() -> None:
    """Skill2Env's runtime module is deleted: no build provider or Dockerfile stage."""
    mod = _load()
    assert "skill2env" not in mod.PROVIDER_REPOSITORIES
    assert "AS skill2env" not in mod.DOCKERFILE.read_text()


def test_the_dockerfile_runner_targets_start_the_bootstrap() -> None:
    mod = _load()
    dockerfile = mod.DOCKERFILE.read_text()
    for target, module in (("gcpbatch", "ge_core.gcp_batch.runner"),):
        stage = dockerfile.split(f"AS {target}\n", 1)[1].split("\nFROM ", 1)[0]
        assert (
            f'ENTRYPOINT ["python", "/opt/ge/runner_bootstrap.py", "{module}"]' in stage
        )
    toolchain = dockerfile.split("AS toolchain\n", 1)[1].split("\nFROM ", 1)[0]
    assert "GE_CORE_WHEEL" not in toolchain
    for label in ("ge.harbor.commit", "ge.requirements", "ge.bootstrap"):
        assert label in toolchain
    for name in mod.BuildInputs(**COMMON).build_args():
        assert f"ARG {name}\n" in toolchain, f"{name} is passed but never declared"


def test_hub_runtime_tar_lives_only_in_gcpbatch_target() -> None:
    """`/opt/ge/hub-runtime.tar` is baked in `gcpbatch` so `catalogsync` stays lean."""
    mod = _load()
    dockerfile = mod.DOCKERFILE.read_text()
    toolchain = dockerfile.split("AS toolchain\n", 1)[1].split("\nFROM ", 1)[0]
    gcpbatch = dockerfile.split("AS gcpbatch\n", 1)[1].split("\nFROM ", 1)[0]
    catalogsync = dockerfile.split("AS catalogsync\n", 1)[1]
    assert "/opt/ge/hub-runtime.tar" not in toolchain
    assert "HUB_UV_VERSION" not in toolchain
    assert "/opt/ge/hub-runtime.tar" in gcpbatch
    assert "/opt/ge/hub-runtime.tar" not in catalogsync


_FORK_URL = "https://github.com/standard-envs/harbor-patches"
_FORK_COMMIT = "104d81c8e098c5604a10f609503c6536d19f7516"
#: The filenames `uv build` produces at the pinned fork commit.
_BUILT = {
    ".": "harbor-0.22.0-py3-none-any.whl",
    "packages/rewardkit": "harbor_rewardkit-0.1.7-py3-none-any.whl",
}


def _fake_fork_build(
    mod, monkeypatch: pytest.MonkeyPatch, *, resolves_to: str
) -> list[Path]:
    """Fake the clone (HEAD resolves to `resolves_to`) and `uv build`'s wheels."""
    built: list[Path] = []

    def git(*args: str) -> str:
        """Answer `rev-parse HEAD` with `resolves_to`; every other call is a no-op."""
        return resolves_to + "\n" if args[-2:] == ("rev-parse", "HEAD") else ""

    def run(command, *, cwd, check):
        """Write the wheel `uv build` would write for this source directory."""
        out = Path(command[command.index("--out-dir") + 1])
        source = Path(cwd)
        name = _BUILT["packages/rewardkit" if source.name == "rewardkit" else "."]
        wheel = out / name
        wheel.write_bytes(f"wheel built from {source.name}".encode())
        built.append(wheel)

    monkeypatch.setattr(mod, "_git", git)
    monkeypatch.setattr(mod.subprocess, "run", run)
    return built


def test_staging_records_each_built_wheel_with_the_pinned_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wheel manifest is what lets an image prove which commit it installed."""
    import hashlib
    import json

    mod = _load()
    pin = mod.HarborPin(kind="git", version=None, url=_FORK_URL, commit=_FORK_COMMIT)
    out = tmp_path / "stage"
    out.mkdir()
    # The control-plane stage also receives workspace wheels; they are not Harbor.
    (out / "ge_core-0.1.0-py3-none-any.whl").write_bytes(b"ge-core")
    _fake_fork_build(mod, monkeypatch, resolves_to=_FORK_COMMIT)

    mod.stage_harbor_wheels(pin, out)

    manifest = json.loads((out / "harbor-wheels.json").read_text())
    assert manifest["url"] == _FORK_URL
    assert manifest["commit"] == _FORK_COMMIT
    assert manifest["wheels"] == [
        {
            "filename": name,
            "digest": "sha256:" + hashlib.sha256((out / name).read_bytes()).hexdigest(),
        }
        for name in sorted(_BUILT.values())
    ]


def test_a_checkout_at_another_commit_writes_no_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone that resolves elsewhere is refused before anything is built."""
    mod = _load()
    pin = mod.HarborPin(kind="git", version=None, url=_FORK_URL, commit=_FORK_COMMIT)
    built = _fake_fork_build(mod, monkeypatch, resolves_to="f" * 40)

    with pytest.raises(mod.PinMismatch):
        mod.stage_harbor_wheels(pin, tmp_path)

    assert built == []
    assert list(tmp_path.iterdir()) == []


def test_the_toolchain_keeps_the_harbor_manifest_where_pin_reads_it() -> None:
    """`/stage` is deleted, so the manifest must be copied out first."""
    from ge_cli_core.harbor import pin

    mod = _load()
    dockerfile = mod.DOCKERFILE.read_text()
    toolchain = dockerfile.split("AS toolchain\n", 1)[1].split("\nFROM ", 1)[0]
    keep = "install -D -m 0644 /stage/harbor-wheels.json /opt/ge/harbor-wheels.json"
    guard = 'sha256sum "/stage/${HARBOR_WHEEL}"'
    assert keep in toolchain
    assert guard in toolchain
    cleanup = toolchain.index("rm -rf /stage")
    assert toolchain.index(keep) < cleanup
    assert toolchain.index(guard) < cleanup
    assert str(pin.WHEEL_MANIFEST_PATH) == "/opt/ge/harbor-wheels.json"


@pytest.mark.parametrize(
    ("provider", "repository"),
    [
        ("gcpbatch", "batch-runner"),
        ("catalogsync", "catalog-sync"),
    ],
)
def test_each_provider_publishes_under_its_own_repository(
    provider: str, repository: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """2026-09-30: an awsbatch build without --repository was pushed as
    batch-runner:main, and every GCP grader after it ran the AWS runner."""
    mod = _load()
    argv = [
        "--provider",
        provider,
        "--registry",
        "r",
        "--image-version",
        "v",
        "--print",
    ]
    assert mod.main(argv) == 0
    assert f'"tag": "r/{repository}:v"' in capsys.readouterr().out


def test_managed_harbor_staging_is_offline_and_uses_trusted_backend_wheels(
    tmp_path, monkeypatch
):
    """Managed builds resolve backend artifacts only from their trusted wheelhouse."""
    mod = _load()
    pin = mod.HarborPin(kind="git", version=None, url=_FORK_URL, commit=_FORK_COMMIT)
    out = tmp_path / "stage"
    out.mkdir()
    backend = tmp_path / "verified-backends"
    backend.mkdir()
    monkeypatch.setenv("GE_RUNNER_BUILD_BACKENDS", str(backend))
    _fake_fork_build(mod, monkeypatch, resolves_to=_FORK_COMMIT)
    original = mod.subprocess.run
    commands = []

    def run(command, **kwargs):
        """Capture the actual staging subprocess arguments and still emit its wheels."""
        commands.append(command)
        return original(command, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", run)
    mod.stage_harbor_wheels(pin, out)
    assert len(commands) == 2
    for command in commands:
        assert "--offline" in command and "--no-index" in command
        assert command[command.index("--find-links") + 1] == str(backend)
