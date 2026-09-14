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


def test_build_inputs_build_args_bakes_the_233a_labels() -> None:
    mod = _load()
    inputs = mod.BuildInputs(
        harbor_url="https://example.invalid/fork",
        harbor_commit="a" * 40,
        harbor_wheel="harbor-0.1-py3-none-any.whl",
        rewardkit_wheel="harbor_rewardkit-0.1-py3-none-any.whl",
        ge_core_wheel="ge_core-0.1-py3-none-any.whl",
        manifest_schema="schema-hash",
        ge_core_version="0.1.0",
        source_commit="deadbeef",
        source_branch="main",
        built_at="2026-09-09T00:00:00Z",
        runner_contract="contract-digest-123",
        tag="repo:main",
    )

    args = inputs.build_args()

    assert args["GE_SOURCE_COMMIT"] == "deadbeef"
    assert args["GE_SOURCE_BRANCH"] == "main"
    assert args["GE_BUILT_AT"] == "2026-09-09T00:00:00Z"
    assert args["GE_RUNNER_CONTRACT"] == "contract-digest-123"


@pytest.mark.parametrize("provider", ["gcpbatch", "awsbatch", "catalogsync"])
def test_docker_command_selects_the_requested_target(
    tmp_path: Path, provider: str
) -> None:
    mod = _load()
    inputs = mod.BuildInputs(
        harbor_url="https://example.invalid/fork",
        harbor_commit="a" * 40,
        harbor_wheel="harbor-0.1-py3-none-any.whl",
        rewardkit_wheel="harbor_rewardkit-0.1-py3-none-any.whl",
        ge_core_wheel="ge_core-0.1-py3-none-any.whl",
        manifest_schema="schema-hash",
        ge_core_version="0.1.0",
        source_commit="deadbeef",
        source_branch="main",
        built_at="2026-09-09T00:00:00Z",
        runner_contract="contract-digest-123",
        tag="repo:main",
        provider=provider,
    )

    command = inputs.docker_command(push=False, context=tmp_path)

    target_index = command.index("--target")
    assert command[target_index + 1] == provider


def test_workspace_members_are_parsed_from_editable_export_lines() -> None:
    """#357 made ge-core depend on a workspace member; `uv export` emits it as
    `-e ./packages/...`, which pip cannot install inside the image build."""
    mod = _load()
    exported = "\n".join(
        [
            "# This file was autogenerated by uv.",
            "-e ./packages/ge-cloud-run-identity",
            "anyio==4.12.0",
            "    # via ge-core",
        ]
    )
    assert mod.workspace_members(exported) == ["packages/ge-cloud-run-identity"]
    assert mod.workspace_members("anyio==4.12.0\n") == []
    with pytest.raises(mod.PinMismatch):
        mod.workspace_members("-e git+https://example.invalid/x\n")


def test_the_image_requirements_never_name_a_workspace_member() -> None:
    """Real export against this checkout: the members go in as wheels instead."""
    mod = _load()
    requirements = [
        line.strip()
        for line in mod.export_requirements().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not [line for line in requirements if line.startswith("-e ")]
    assert not [line for line in requirements if line.startswith("ge-")]
    assert "packages/ge-cloud-run-identity" in mod.export_workspace_members()


def test_build_args_carry_the_workspace_wheels() -> None:
    mod = _load()
    common = dict(
        harbor_url="https://example.invalid/fork",
        harbor_commit="a" * 40,
        harbor_wheel="harbor-0.1-py3-none-any.whl",
        rewardkit_wheel="harbor_rewardkit-0.1-py3-none-any.whl",
        ge_core_wheel="ge_core-0.1-py3-none-any.whl",
        manifest_schema="schema-hash",
        ge_core_version="0.1.0",
        source_commit="deadbeef",
        source_branch="main",
        built_at="2026-09-09T00:00:00Z",
        runner_contract="contract-digest-123",
        tag="repo:main",
    )
    assert mod.BuildInputs(**common).build_args()["GE_WORKSPACE_WHEELS"] == ""
    staged = mod.BuildInputs(
        **common,
        workspace_wheels=(
            "ge_cloud_run_identity-0.1.0-py3-none-any.whl",
            "ge_other-0.2.0-py3-none-any.whl",
        ),
    )
    assert staged.build_args()["GE_WORKSPACE_WHEELS"] == (
        "ge_cloud_run_identity-0.1.0-py3-none-any.whl ge_other-0.2.0-py3-none-any.whl"
    )
    assert "--build-arg" in staged.docker_command(push=False, context=Path("/ctx"))
