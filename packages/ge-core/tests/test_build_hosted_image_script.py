"""The hosted VM image builder: clean-tree gate, one row per image, pushed digest."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest
from hosted_image_test_support import (
    SCRIPTS,
    _commit,
    _git,
    _load,
    _zero_repo,
)
from hosted_image_test_support import (
    _no_host_images as _no_host_images,
)


def test_every_image_row_names_a_dockerfile_in_the_repo() -> None:
    """Every image the builder knows, plugin-run's included, has its Dockerfile."""
    mod = _load()
    assert sorted(mod.IMAGES) == [
        "control-plane",
        "plugin-run",
        "runtime",
        "web",
        "zero",
    ]
    for image in mod.IMAGES.values():
        assert image.dockerfile.is_file(), image.dockerfile


def test_every_image_row_retries_its_downloads_with_doubling_backoff() -> None:
    """A merge builds every row, so a download that gives up on one 504 stops a release;
    curl's backoff waits about four minutes; flat retries all failed on 2026-11-09."""
    mod = _load()
    downloads = [
        command
        for image in mod.IMAGES.values()
        for command in re.findall(
            r"\bcurl\s+-[^;&]*", image.dockerfile.read_text().replace("\\\n", " ")
        )
    ]
    assert downloads
    for command in downloads:
        assert "--retry 8" in command, command
        assert "--retry-delay" not in command, command


def test_the_plugin_run_and_control_plane_build_on_the_same_runtime(
    tmp_path: Path,
) -> None:
    """plugin-run and control-plane inherit the shared runtime, never each other."""
    mod = _load()
    tag = "r.example/p/ge/plugin-run:sha-abc"

    command = mod.build_command(
        mod.IMAGES["plugin-run"], tag, "abc", tmp_path, push=True
    )

    assert "BASE=r.example/p/ge/runtime:sha-abc" in command
    control = mod.build_command(
        mod.IMAGES["control-plane"],
        "r.example/p/ge/control-plane:sha-abc",
        "abc",
        tmp_path,
        push=True,
    )
    assert "BASE=r.example/p/ge/runtime:sha-abc" in control
    assert not any(
        "control-plane:" in arg for arg in command if arg.startswith("BASE=")
    )
    web = mod.build_command(mod.IMAGES["web"], tag, "abc", tmp_path, push=True)
    assert not any(arg.startswith("BASE=") for arg in web)
    dockerfile = mod.IMAGES["plugin-run"].dockerfile.read_text()
    assert "FROM ${BASE}" in dockerfile and "USER 0:0" in dockerfile


def test_the_plugin_run_image_inherits_only_the_shared_runtime_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """plugin-run and control-plane build on runtime, which stages execution code."""
    from ge_core import runner_code

    mod = _load()
    runtime = mod.IMAGES["runtime"]
    assert runtime.base is None
    assert mod.IMAGES["plugin-run"].base == "runtime"
    assert mod.IMAGES["control-plane"].base == "runtime"
    plugin = mod.build_command(
        mod.IMAGES["plugin-run"],
        "r.example/p/ge/plugin-run:sha-abc",
        "abc",
        tmp_path,
        push=True,
    )
    assert "BASE=r.example/p/ge/runtime:sha-abc" in plugin
    control = mod.build_command(
        mod.IMAGES["control-plane"],
        "r.example/p/ge/control-plane:sha-abc",
        "abc",
        tmp_path,
        push=True,
    )
    assert "BASE=r.example/p/ge/runtime:sha-abc" in control
    control_dockerfile = mod.IMAGES["control-plane"].dockerfile.read_text()
    assert control_dockerfile.index("ARG BASE") < control_dockerfile.index(
        "FROM ${BASE}"
    )

    harbor: list[Path] = []

    def fake_harbor(_pin, out: Path) -> None:
        harbor.append(out)
        (out / "harbor-0.24.0-py3-none-any.whl").write_bytes(b"harbor")
        (out / "harbor-wheels.json").write_text('{"wheels": []}\n')

    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: None)
    monkeypatch.setattr(mod, "stage_harbor_wheels", fake_harbor)
    monkeypatch.setattr(
        mod,
        "export_requirements",
        lambda _root, **_kwargs: "pydantic==1.0 --hash=sha256:" + "a" * 64 + "\n",
    )
    monkeypatch.setattr(mod, "runner_contract_digest", lambda: "c" * 64)

    def fake_build(root: Path, out_dir: Path) -> tuple[runner_code.CodeWheel, ...]:
        assert root == mod.REPO_ROOT
        body = b"ge-core wheel"
        path = out_dir / "ge_core-0.1.0-py3-none-any.whl"
        path.write_bytes(body)
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        return (runner_code.CodeWheel(path.name, digest, path),)

    monkeypatch.setattr(mod, "build_wheels", fake_build)
    mod._stage_runtime(tmp_path)

    assert harbor == [tmp_path / "stage"]
    assert sorted(
        path.relative_to(tmp_path).as_posix()
        for path in tmp_path.rglob("*")
        if path.is_file()
    ) == [
        "runner-code/ge_core-0.1.0-py3-none-any.whl",
        "runner-code/manifest.json",
        "runner-code/runner-contract.json",
        "stage/harbor-0.24.0-py3-none-any.whl",
        "stage/harbor-wheels.json",
        "stage/requirements.txt",
    ]
    staged = runner_code.read_manifest(tmp_path / "runner-code")
    assert [w.filename for w in staged] == ["ge_core-0.1.0-py3-none-any.whl"]
    assert (tmp_path / "runner-code" / "runner-contract.json").is_file()


def test_the_runtime_image_carries_no_application_or_private_layers() -> None:
    """runtime and plugin-run Dockerfiles name no app, migration or private path."""
    runtime = (SCRIPTS.parent / "images" / "runtime" / "Dockerfile").read_text()
    plugin = (SCRIPTS.parent / "images" / "plugin-run" / "Dockerfile").read_text()
    control = (SCRIPTS.parent / "images" / "control-plane" / "Dockerfile").read_text()

    assert "COPY app" not in runtime
    assert "COPY clis" not in runtime
    assert "ge_hosted" not in runtime
    assert "services/api" not in runtime
    assert "COPY app" not in plugin
    assert "COPY clis" not in plugin
    assert "ge_hosted" not in plugin
    assert "services/api" not in plugin
    assert "COPY app /app" in control
    assert "COPY clis/" in control


def test_the_plugin_run_image_ships_plugin_tree_for_install_and_runtime(
    tmp_path: Path,
) -> None:
    """plugin-run carries the plugin tree its build install and entrypoint read."""
    mod = _load()
    mod._stage_plugin_run(tmp_path)
    plugins = tmp_path / "packages" / "plugins"
    assert (plugins / "run-analysis" / "plugin.toml").is_file()
    assert (plugins / "run-analysis" / "src").is_dir()
    assert (plugins / "shared" / "failure-analysis" / "METHOD.md").is_file()
    assert (plugins / "code-review" / "plugin.toml").is_file()
    assert not (plugins / "code-review" / "src").exists()
    assert not (plugins / "run-analysis" / "tests").exists()
    dockerfile = (SCRIPTS.parent / "images" / "plugin-run" / "Dockerfile").read_text()
    copy = "COPY packages/plugins /app/packages/plugins"
    env = "ENV GE_PLUGINS_ROOT=/app/packages/plugins"
    install = "RUN python -m ge_core.claude_plugins install"
    assert copy in dockerfile and env in dockerfile
    assert dockerfile.index(copy) < dockerfile.index(install)
    assert dockerfile.index(env) < dockerfile.index(install)
    assert "WORKDIR /app" in dockerfile


def test_plugin_run_content_key_hashes_plugin_definitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing a staged plugin manifest changes the plugin-run content key."""
    mod = _load()
    original = mod.REPO_ROOT
    image = mod.IMAGES["plugin-run"]
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in (*image.inputs, str(image.dockerfile.relative_to(original))):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((original / name).read_bytes())
    _commit(
        repo,
        "web/package.json",
        json.dumps({"packageManager": "pnpm@10.32.1+sha512." + "a" * 128}),
    )
    _commit(repo, "packages/plugins/demo/plugin.toml", 'name = "demo"\n')
    _commit(repo, "packages/plugins/demo/src/app.py", "X = 1\n")
    image = replace(image, dockerfile=repo / image.dockerfile.relative_to(original))
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    monkeypatch.setattr(
        mod,
        "plugin_paths",
        lambda: ("packages/plugins/demo/plugin.toml", "packages/plugins/demo/src"),
    )
    first = mod.content_version(image, {})
    _commit(repo, "packages/plugins/demo/plugin.toml", 'name = "demo2"\n')
    assert mod.content_version(image, {}) != first
    context = tmp_path / "context"
    context.mkdir()
    image.stage(context)
    assert (context / "packages/plugins/demo/plugin.toml").is_file()


def _api_ge_core_extras(root: Path) -> tuple[str, ...]:
    """Parse the ge-core extras services/api names, independently of the script."""
    import tomllib

    from packaging.requirements import Requirement

    project = tomllib.loads((root / "services" / "api" / "pyproject.toml").read_text())
    extras: set[str] = set()
    for raw in project["project"]["dependencies"]:
        requirement = Requirement(raw)
        if requirement.name == "ge-core":
            extras.update(requirement.extras)
    return tuple(sorted(extras))


def test_the_runtime_requirements_include_plugin_core_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime exports the ge-core extras services/api's dependency names."""
    script = _load()
    captured: list[tuple[Path, dict[str, object]]] = []
    monkeypatch.setattr(script, "harbor_fork_pin", lambda: None)
    monkeypatch.setattr(script, "stage_harbor_wheels", lambda _pin, _out: None)

    def fake_export(root: Path, **kwargs: object) -> str:
        """Record the export inputs and return a marker requirements file."""
        captured.append((root, kwargs))
        return "deepagents==0.7.30 --hash=sha256:" + "a" * 64 + "\n"

    monkeypatch.setattr(script, "export_requirements", fake_export)
    monkeypatch.setattr(script, "_stage_runner_code", lambda _context: None)
    script._stage_runtime(tmp_path)
    assert (tmp_path / "stage" / "requirements.txt").read_text() == (
        "deepagents==0.7.30 --hash=sha256:" + "a" * 64 + "\n"
    )
    expected = _api_ge_core_extras(script.REPO_ROOT)
    assert expected == ("anthropic-usage", "langgraph-runner")
    assert captured == [(script.REPO_ROOT, {"extras": expected})]


def test_runtime_ge_core_extras_follow_the_api_pyproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding an extra in services/api reaches the runtime export with no code edit."""
    script = _load()
    api = tmp_path / "services" / "api"
    api.mkdir(parents=True)
    (api / "pyproject.toml").write_text(
        '[project]\ndependencies = ["ge-core[zeta, alpha]"]\n'
    )
    monkeypatch.setattr(script, "REPO_ROOT", tmp_path)
    assert script._runtime_ge_core_extras() == ("alpha", "zeta")


def test_plugin_run_only_hashes_the_shared_pnpm_locator(
    tmp_path: Path, monkeypatch
) -> None:
    """Web dependency edits leave the plugin key alone, and locator edits change it."""
    mod = _load()
    monkeypatch.setattr(mod, "plugin_paths", lambda: ())
    original = mod.REPO_ROOT
    image = mod.IMAGES["plugin-run"]
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in (*image.inputs, str(image.dockerfile.relative_to(original))):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((original / name).read_bytes())
    image = replace(image, dockerfile=repo / image.dockerfile.relative_to(original))
    monkeypatch.setattr(mod, "REPO_ROOT", repo)

    pin = "pnpm@10.32.1+sha512." + "a" * 128
    manifest = {"packageManager": pin, "dependencies": {"react": "19.2.0"}}
    _commit(repo, "web/package.json", json.dumps(manifest))
    first = mod.content_version(image, {})
    manifest["dependencies"]["react"] = "19.3.0"
    _commit(repo, "web/package.json", json.dumps(manifest))
    assert mod.content_version(image, {}) == first

    manifest["packageManager"] = "pnpm@10.32.1+sha512." + "b" * 128
    _commit(repo, "web/package.json", json.dumps(manifest))
    assert mod.content_version(image, {}) != first
    context = tmp_path / "context"
    context.mkdir()
    image.stage(context)
    assert json.loads((context / "pnpm-package.json").read_text()) == {
        "packageManager": manifest["packageManager"]
    }
    assert not (context / "web/package.json").exists()


def test_plugin_run_stages_and_hashes_python_version_pin(
    tmp_path: Path, monkeypatch
) -> None:
    """Moving `.python-version` changes the plugin-run key and stages the new pin."""
    mod = _load()
    monkeypatch.setattr(mod, "plugin_paths", lambda: ())
    original = mod.REPO_ROOT
    image = mod.IMAGES["plugin-run"]
    assert ".python-version" in image.inputs
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in (*image.inputs, str(image.dockerfile.relative_to(original))):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((original / name).read_bytes())
    image = replace(image, dockerfile=repo / image.dockerfile.relative_to(original))
    monkeypatch.setattr(mod, "REPO_ROOT", repo)

    pin = "pnpm@10.32.1+sha512." + "a" * 128
    _commit(repo, "web/package.json", json.dumps({"packageManager": pin}))
    _commit(repo, ".python-version", "3.99.0\n")
    first = mod.content_version(image, {})

    _commit(repo, ".python-version", "3.99.1\n")
    assert mod.content_version(image, {}) != first
    context = tmp_path / "context"
    context.mkdir()
    image.stage(context)
    assert (context / ".python-version").read_text().strip() == "3.99.1"


def test_plugin_run_stages_and_hashes_bun_pin_and_assets(
    tmp_path: Path, monkeypatch
) -> None:
    """Changing `.bun-version`, `bun-releases.json` or `fetch_bun.py` moves the key."""
    mod = _load()
    monkeypatch.setattr(mod, "plugin_paths", lambda: ())
    original = mod.REPO_ROOT
    image = mod.IMAGES["plugin-run"]
    bun_inputs = (
        ".bun-version",
        "images/web/fetch_bun.py",
        "images/web/bun-releases.json",
    )
    for path in bun_inputs:
        assert path in image.inputs, path
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in (*image.inputs, str(image.dockerfile.relative_to(original))):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((original / name).read_bytes())
    image = replace(image, dockerfile=repo / image.dockerfile.relative_to(original))
    monkeypatch.setattr(mod, "REPO_ROOT", repo)

    pin = "pnpm@10.32.1+sha512." + "a" * 128
    manifest = {"packageManager": pin, "dependencies": {"react": "19.2.0"}}
    _commit(repo, "web/package.json", json.dumps(manifest))
    first = mod.content_version(image, {})
    manifest["dependencies"]["react"] = "19.3.0"
    _commit(repo, "web/package.json", json.dumps(manifest))
    assert mod.content_version(image, {}) == first

    _commit(repo, ".bun-version", "9.9.9\n")
    second = mod.content_version(image, {})
    assert second != first

    _commit(repo, "images/web/bun-releases.json", json.dumps({"9.9.9": {}}) + "\n")
    third = mod.content_version(image, {})
    assert third not in (first, second)

    _commit(
        repo,
        "images/web/fetch_bun.py",
        (repo / "images/web/fetch_bun.py").read_text() + "\n",
    )
    fourth = mod.content_version(image, {})
    assert fourth not in (first, second, third)

    context = tmp_path / "context"
    context.mkdir()
    image.stage(context)
    assert (context / ".bun-version").read_text().strip() == "9.9.9"
    assert (context / "images/web/fetch_bun.py").is_file()
    assert (context / "images/web/bun-releases.json").is_file()


def test_a_dirty_checkout_is_refused_without_the_flag(monkeypatch) -> None:
    mod = _load()

    def dirty(*, allow_dirty: bool) -> None:
        if not allow_dirty:
            raise mod.DirtyCheckout("refusing to build from a dirty tree")

    monkeypatch.setattr(mod, "_refuse_if_dirty", dirty)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))

    with pytest.raises(SystemExit, match="dirty tree"):
        mod.main(["web"])


def test_a_dirty_checkout_is_refused_before_the_registry_or_alpine_is_read(
    monkeypatch,
) -> None:
    """PR 2081 review: the dirty-tree refusal comes first, so a refused build
    neither reads the registry nor runs the Dockerfile's base image."""
    mod = _load()
    ran: list[str] = []

    def dirty(*, allow_dirty: bool) -> None:
        """Refuse as a checkout with uncommitted changes does."""
        if not allow_dirty:
            raise mod.DirtyCheckout("refusing to build from a dirty tree")

    monkeypatch.setattr(mod, "_refuse_if_dirty", dirty)
    monkeypatch.setattr(mod, "pushed_reference", lambda tag: ran.append(tag))
    monkeypatch.setattr(
        mod, "alpine_package_digest", lambda image, _name: ran.append(image) or "1"
    )
    release = "--image-version=sha-" + "a" * 40
    with pytest.raises(SystemExit, match="dirty tree"):
        mod.main(["zero", "--registry", "r.example/p/ge", release, "--reuse"])
    assert ran == []


def test_a_push_prints_the_digest_reference_buildx_reported(
    monkeypatch, capsys
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    staged: list[Path] = []
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, staged.append),
    )

    def build(command: list[str]) -> int:
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "a" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    assert (
        mod.main(["web", "--registry", "r.example/p/ge", "--image-version", "v1"]) == 0
    )

    assert len(staged) == 1
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"pushed r.example/p/ge/web@sha256:{'a' * 64}"
    )


@pytest.mark.parametrize("terminal", [False, True])
def test_the_buildx_build_runs_through_the_network_retry_helper(
    monkeypatch, terminal: bool
) -> None:
    """Build images 46801298160 died on a DNS blip, so the build streams through the
    helper; a terminal run calls buildx directly to keep its own progress."""
    mod = _load()

    class Stderr(io.StringIO):
        """A stderr that is, or is not, a terminal."""

        def isatty(self) -> bool:
            """Whether this run is at a terminal."""
            return terminal

    monkeypatch.setattr(mod.sys, "stderr", Stderr())
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    commands: list[list[str]] = []

    def build(command: list[str]) -> int:
        """Record the command and write the digest file buildx would."""
        commands.append(command)
        Path(command[command.index("--metadata-file") + 1]).write_text(
            json.dumps({"containerimage.digest": "sha256:" + "a" * 64})
        )
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    mod.main(["web", "--registry", "r.example/p/ge", "--image-version", "v1"])

    helper = [] if terminal else [str(mod.RETRY_NETWORK), "--stream"]
    assert commands[0][: len(helper) + 3] == [*helper, "docker", "buildx", "build"]
    assert mod.RETRY_NETWORK.is_file()


def test_the_control_plane_image_installs_the_anthropic_usage_sdk() -> None:
    """The API image verifies locked artifacts, including the Agent SDK."""
    mod = _load()
    requirements = mod.control_plane_export(
        "--no-emit-workspace",
        "--no-emit-package",
        "harbor",
        "--no-emit-package",
        "harbor-rewardkit",
    )
    assert "claude-agent-sdk==0.2.200" in requirements
    entries = requirements.replace("\\\n", "").splitlines()
    assert all(
        "--hash=sha256:" in line
        for line in entries
        if line.strip() and not line.lstrip().startswith("#")
    )
    dockerfile = mod.IMAGES["control-plane"].dockerfile.read_text()
    assert "--require-hashes --requirement /stage/requirements.txt" in dockerfile


def test_the_control_plane_requirements_leave_out_workspace_and_harbor(
    monkeypatch,
) -> None:
    mod = _load()
    seen: list[list[str]] = []

    def run(command, **_kwargs):
        seen.append(command)

        class Done:
            stdout = ""

        return Done()

    monkeypatch.setattr(mod.subprocess, "run", run)
    mod.control_plane_export("--no-emit-workspace")

    command = seen[0]
    assert command[:2] == ["uv", "export"]
    packages = [command[i + 1] for i, arg in enumerate(command) if arg == "--package"]
    assert packages == ["ge-api", "ge-worker", "ge-orchestrator"]
    assert "--frozen" in command and "--no-emit-workspace" in command


def test_runner_code_is_staged_with_a_manifest_the_worker_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage built wheels with a manifest and contract metadata the worker reads."""
    from ge_core import runner_code, runner_contract

    script = _load()

    def fake_build(root: Path, out_dir: Path) -> tuple[runner_code.CodeWheel, ...]:
        assert root == script.REPO_ROOT
        body = b"ge-core wheel"
        path = out_dir / "ge_core-0.1.0-py3-none-any.whl"
        path.write_bytes(body)
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        return (runner_code.CodeWheel(path.name, digest, path),)

    export_line = "pydantic==2.14.4 --hash=sha256:" + "a" * 64 + "\n"
    monkeypatch.setattr(script, "build_wheels", fake_build)
    monkeypatch.setattr(runner_code, "uv_export", lambda *_a, **_kw: export_line)
    monkeypatch.setattr(runner_contract, "recipe_ingredient", lambda: "0" * 16)
    runner_contract._lock_export_digest.cache_clear()
    try:
        script._stage_runner_code(tmp_path)

        staged = runner_code.read_manifest(tmp_path / "runner-code")
        assert [w.filename for w in staged] == ["ge_core-0.1.0-py3-none-any.whl"]

        metadata = json.loads(
            (tmp_path / "runner-code" / "runner-contract.json").read_text()
        )
        expected = runner_contract.contract_digest(
            harbor_commit=runner_contract.harbor_commit_ingredient(),
            requirements=runner_code.requirements_digest(export_line),
            bootstrap=runner_contract.bootstrap_ingredient(),
            recipe="0" * 16,
        )
        assert metadata["contract"] == expected
        assert len(metadata["source_commit"]) == 40
    finally:
        runner_contract._lock_export_digest.cache_clear()


def test_the_runtime_image_points_the_worker_at_its_runner_code() -> None:
    runtime = (SCRIPTS.parent / "images" / "runtime" / "Dockerfile").read_text()
    control = (SCRIPTS.parent / "images" / "control-plane" / "Dockerfile").read_text()

    assert "COPY runner-code /opt/ge/runner-code" in runtime
    assert "GE_RUNNER__CODE_WHEELS_DIR=/opt/ge/runner-code" in runtime
    assert "GE_RUNNER_METADATA=/opt/ge/runner-code/runner-contract.json" in runtime
    assert "FROM ${BASE}" in control
    assert "COPY runner-code" not in control


@pytest.mark.parametrize("wheel", [None, "team_harness-1.0.0-py3-none-any.whl"])
def test_the_control_plane_image_installs_and_lists_a_staged_team_wheel(
    tmp_path: Path, wheel: str | None
) -> None:
    """The Dockerfile's own step runs here on scratch folders with a stand-in pip."""
    from ge_core import runner_code

    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()
    step = dockerfile.split("COPY team /team\nRUN ", 1)[1].split("\n\n", 1)[0]
    # A temp folder may itself sit under a /team path, so each path is swapped once.
    team, listed = tmp_path / "team" / "team", tmp_path / "team" / "runner-code"
    for folder in (team, listed, tmp_path / "bin"):
        folder.mkdir(parents=True)
    runner_code.write_manifest([], listed)
    if wheel is not None:
        (team / wheel).write_bytes(b"team")
    paths = {"/opt/ge/runner-code": str(listed), "/team": str(team)}
    pip = tmp_path / "bin" / "pip"
    pip.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/pip.log\n')
    pip.chmod(0o755)

    subprocess.run(
        [
            "/bin/sh",
            "-c",
            re.sub("/opt/ge/runner-code|/team", lambda m: paths[m[0]], step),
        ],
        check=True,
        env={"PATH": f"{pip.parent}:{Path(sys.executable).parent}:/usr/bin:/bin"},
    )

    names = [w.filename for w in runner_code.read_manifest(listed)]
    installed = (tmp_path / "pip.log").read_text() if wheel else ""
    assert names == ([wheel] if wheel else [])
    assert (tmp_path / "pip.log").exists() == (wheel is not None)
    assert installed.split() == (
        ["install", "--no-cache-dir", "--no-deps", str(team / wheel)] if wheel else []
    )
    assert not team.exists()


def test_hosted_build_refuses_an_unknown_runner_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed lock export must stop the build before invalid metadata is staged."""
    script = _load()
    monkeypatch.setattr(script, "build_wheels", lambda _root, _out: ())
    monkeypatch.setattr(script, "runner_contract_digest", lambda: None)

    with pytest.raises(ValueError, match="runner contract is unavailable"):
        script._stage_runner_code(tmp_path)
    assert not (tmp_path / "runner-code" / "runner-contract.json").exists()


def test_json_ends_with_the_pushed_reference_the_deploy_payload_reads(
    monkeypatch, capsys
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )

    def build(command: list[str]) -> int:
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "b" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    status = mod.main(
        ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc", "--json"]
    )

    assert status == 0
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["image"] == "web"
    assert record["tag"] == "r.example/p/ge/web:sha-abc"
    assert record["ref"] == f"r.example/p/ge/web@sha256:{'b' * 64}"
    assert len(record["commit"]) == 40


def test_json_is_never_printed_when_buildx_reports_no_digest(
    monkeypatch, capsys
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(mod.subprocess, "call", lambda _command: 0)

    with pytest.raises(SystemExit, match="reported no digest"):
        mod.main(["web", "--json"])
    assert "{" not in capsys.readouterr().out


def _registry(monkeypatch, mod, manifests: dict[str, str]) -> list[list[str]]:
    """`docker buildx imagetools inspect` over pushed tags, as probed on 2026-09-28:
    the index JSON with its digest, or exit 1 and "not found"."""
    inspected: list[list[str]] = []
    real_run = mod.subprocess.run

    def run(command, *args, **kwargs):
        if command[:4] != ["docker", "buildx", "imagetools", "inspect"]:
            return real_run(command, *args, **kwargs)
        inspected.append(command)
        digest = manifests.get(command[4])
        if digest is None:
            return mod.subprocess.CompletedProcess(
                command, 1, "", f"ERROR: {command[4]}: not found\n"
            )
        index = {"schemaVersion": 2, "digest": digest, "manifests": []}
        return mod.subprocess.CompletedProcess(command, 0, json.dumps(index), "")

    monkeypatch.setattr(mod.subprocess, "run", run)
    return inspected


def test_reuse_names_the_digest_already_pushed_for_the_tag_without_building(
    monkeypatch, capsys
) -> None:
    """A release promotes the images CI built on merge, not a rebuild of them."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))
    tag = "r.example/p/ge/web:sha-abc"
    inspected = _registry(monkeypatch, mod, {tag: "sha256:" + "c" * 64})

    status = mod.main(
        ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0
    assert inspected[0][4] == tag
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["ref"] == f"r.example/p/ge/web@sha256:{'c' * 64}"
    assert record["tag"] == tag


def test_reuse_builds_when_the_tag_was_never_pushed(monkeypatch, capsys) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    _registry(monkeypatch, mod, {})

    def build(command: list[str]) -> int:
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "d" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    status = mod.main(
        ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["ref"] == f"r.example/p/ge/web@sha256:{'d' * 64}"


def test_reuse_stops_when_the_registry_fails_for_another_reason(monkeypatch) -> None:
    """PR 527 review: an expired credential or a network error is not a missing tag;
    rebuilding would overwrite the digest the merge pushed."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))
    real_run = mod.subprocess.run

    def run(command, *args, **kwargs):
        if command[:4] != ["docker", "buildx", "imagetools", "inspect"]:
            return real_run(command, *args, **kwargs)
        return mod.subprocess.CompletedProcess(
            command, 1, "", "ERROR: failed to authorize: 401 Unauthorized\n"
        )

    monkeypatch.setattr(mod.subprocess, "run", run)

    with pytest.raises(SystemExit, match="401 Unauthorized"):
        mod.main(
            ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
            + ["--reuse"]
        )


def test_the_control_plane_image_ships_the_sandbox_shell_digest(
    tmp_path: Path,
) -> None:
    """The unpaired and paired staging paths both put the shell pin under app/."""
    from test_build_hosted_image_paired import _init_hosted_repo

    script = _load()
    pin = (SCRIPTS.parent / "sandbox_image" / "shell.digest").read_bytes()

    script._stage_app(tmp_path)
    assert (tmp_path / "app" / "sandbox_image" / "shell.digest").read_bytes() == pin
    assert not (tmp_path / "app" / "scripts" / "sandbox_bake_job.py").exists()

    hosted = tmp_path / "hosted"
    sha = _init_hosted_repo(hosted)
    paired = tmp_path / "paired"
    paired.mkdir()
    script._stage_app(paired, hosted=script.HostedPair(hosted, sha, "production"))
    assert (paired / "app" / "sandbox_image" / "shell.digest").read_bytes() == pin
    assert not (paired / "app" / "scripts" / "sandbox_bake_job.py").exists()

    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()
    assert "COPY app /app" in dockerfile


def test_the_image_ships_the_gateway_smoke_ledger_where_settings_find_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core import config

    script = _load()

    script._stage_app(tmp_path)

    app = tmp_path / "app"
    monkeypatch.chdir(app)
    monkeypatch.setattr(
        config, "__file__", str(tmp_path / "a" / "b" / "c" / "d" / "e.py")
    )
    assert config._default_smoke_proof_seed() == (
        app / "okf" / "research" / "gateway-smokes.json"
    )


def test_the_image_ships_the_in_app_plugins_where_settings_find_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker reads each plugin's manifest and skill files from the image."""
    from ge_core import run_plugins

    script = _load()

    script._stage_app(tmp_path)

    app = tmp_path / "app"
    monkeypatch.chdir(app)
    monkeypatch.delenv("GE_PLUGINS_ROOT", raising=False)
    monkeypatch.setattr(
        run_plugins, "__file__", str(tmp_path / "a" / "b" / "c" / "d" / "e.py")
    )
    assert run_plugins.plugins_root() == app / "packages" / "plugins"
    assert (app / "packages" / "plugins" / "run-analysis" / "plugin.toml").is_file()


def test_the_image_ships_only_what_a_plugin_runs_from(tmp_path: Path) -> None:
    """Codex (PR 827): a plugin's manifest and `src/` ship, and an external plugin's
    manifest alone; tests and evals (code-review's are ~140 MB) stay out."""
    script = _load()

    script._stage_app(tmp_path)

    plugins = tmp_path / "app" / "packages" / "plugins"
    # The plugins whose manifest is committed at HEAD, the tree the image is cut from.
    tracked = subprocess.run(
        ["git", "-C", str(SCRIPTS.parent), "ls-tree", "-r", "--name-only", "HEAD"]
        + ["packages/plugins"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    manifested = sorted(
        PurePosixPath(path).parts[2]
        for path in tracked
        if PurePosixPath(path).name == "plugin.toml"
        and len(PurePosixPath(path).parts) == 4
    )
    from ge_core.run_plugins import SHARED_FOLDER, plugin

    assert "run-analysis" in manifested
    # Shared components ship beside the plugins, or Task QA's skill would not load.
    assert sorted(path.name for path in plugins.iterdir()) == sorted(
        [*manifested, SHARED_FOLDER]
    )
    assert (plugins / SHARED_FOLDER / "failure-analysis" / "METHOD.md").is_file()
    for packaged in (plugins / name for name in manifested):
        # The app shows an external plugin's card and reads none of its `src/`.
        external = plugin(packaged.name, plugins).manifest.external
        assert sorted(path.name for path in packaged.iterdir()) == (
            ["plugin.toml"] if external else ["plugin.toml", "src"]
        )
    assert plugin("code-review", plugins).manifest.external
    assert plugin("open-code-review", plugins).manifest.external

    task_qa = plugin("task-qa", plugins)
    assert task_qa.manifest.conversational is True
    assert task_qa.skill_entry.is_relative_to(plugins)
    source = SCRIPTS.parent / "packages" / "plugins" / "task-qa"
    assert (
        task_qa.skill_entry.read_bytes()
        == (source / task_qa.manifest.skill.entry).read_bytes()
    )
    instruction = task_qa.instruction(
        "jobs",
        ["selected-job"],
        model="fixture",
        skill_dir=str(task_qa.skill_entry.parent),
        out="/conversation",
    )
    assert str(task_qa.skill_entry) in instruction
    assert "selected-job" in instruction
    assert task_qa.omit_suffixes == ()


def test_the_control_plane_image_bakes_and_checks_every_listing_clis_newest_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest releases resolve at build into `baked_clis.toml`, which the CLI layer
    installs and version-checks above the wheel block, naming no CLI itself."""
    from ge_core.pinned_clis import PINNED_CLIS

    script = _load()
    monkeypatch.setattr(script, "_baked_clis_toml", lambda: "# resolved rows\n")

    script._stage_clis(tmp_path)

    staged = tmp_path / "clis" / "packages" / "ge-core" / "src" / "ge_core"
    assert (staged / "pinned_clis.py").is_file()
    assert (staged / "pinned_clis.toml").is_file()  # read at import for the run fields
    assert (tmp_path / "clis" / "baked_clis.toml").read_text() == "# resolved rows\n"
    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()
    block = dockerfile[dockerfile.index("COPY clis/") : dockerfile.index("COPY stage")]
    assert "clis/baked_clis.toml" in block
    rows = "--rows /opt/ge/clis/baked_clis.toml"
    assert f"pinned_clis.py {rows} install" in block
    assert f"pinned_clis.py {rows} check" in block and "--home-base" in block
    assert "/stage" not in block
    # Whole names: `pi` is also two letters of `pinned_clis`.
    names = "|".join(re.escape(row.name) for row in PINNED_CLIS)
    assert not re.findall(rf"(?<![A-Za-z0-9])(?:{names})(?![A-Za-z0-9])", block)


def test_the_build_resolves_baked_rows_from_the_registries(tmp_path: Path) -> None:
    """L6 review #5: the real resolution, over the recorded npm and GitHub answers."""
    import asyncio
    import tomllib

    import httpx

    fixtures = Path(__file__).parent / "fixtures"
    codex = json.loads((fixtures / "npm" / "codex-packument.json").read_text())
    agy = json.loads(
        (fixtures / "cli_listing" / "agy-github-releases.json").read_text()
    )

    def registries(request: httpx.Request) -> httpx.Response:
        """npm's codex packument and GitHub's agy releases, one page."""
        if request.url.path == "/@openai/codex":
            return httpx.Response(200, json=codex)
        page = request.url.params.get("page")
        return httpx.Response(200, json=agy if page == "1" else [])

    script = _load()
    text = asyncio.run(script._resolve_baked_clis(httpx.MockTransport(registries)))

    from ge_core.pinned_clis import pinned_cli

    cursor = pinned_cli("cursor")
    assert cursor is not None
    rows = {row["name"]: row["version"] for row in tomllib.loads(text)["cli"]}
    assert rows == {
        "codex": "0.156.1",
        "agy": "1.2.14",
        "cursor": cursor.version,
    }


def test_the_runtime_image_keeps_the_harbor_wheel_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging writes the manifest into `/stage`; runtime keeps it before cleanup."""
    from ge_cli_core.harbor import pin

    script = _load()
    staged: list[Path] = []
    monkeypatch.setattr(script, "harbor_fork_pin", lambda: None)
    monkeypatch.setattr(
        script, "stage_harbor_wheels", lambda _pin, out: staged.append(out)
    )
    monkeypatch.setattr(script, "export_requirements", lambda _root, **_kwargs: "")
    monkeypatch.setattr(script, "_stage_runner_code", lambda _context: None)

    script._stage_runtime(tmp_path)

    assert staged == [tmp_path / "stage"]
    dockerfile = (SCRIPTS.parent / "images" / "runtime" / "Dockerfile").read_text()
    keep = "install -D -m 0644 /stage/harbor-wheels.json /opt/ge/harbor-wheels.json"
    assert keep in dockerfile
    assert dockerfile.index(keep) < dockerfile.index("rm -rf /stage")
    assert str(pin.WHEEL_MANIFEST_PATH) == "/opt/ge/harbor-wheels.json"


def test_control_plane_stages_only_application_wheels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control-plane stage leaves runtime execution wheels to the shared base."""
    script = _load()
    built: list[Path] = []
    monkeypatch.setattr(
        script,
        "workspace_members",
        lambda _export: [
            "packages/ge-core",
            "packages/ge-cli-core",
            "packages/ge-cloud-run-identity",
            "packages/ge-api",
            "packages/ge-worker",
            "packages/ge-orchestrator",
        ],
    )
    monkeypatch.setattr(
        script,
        "execution_members",
        lambda _root: (
            "packages/ge-core",
            "packages/ge-cli-core",
            "packages/ge-cloud-run-identity",
        ),
    )
    monkeypatch.setattr(script, "control_plane_export", lambda *_extra: "")
    monkeypatch.setattr(script, "_stage_app", lambda _context: None)
    monkeypatch.setattr(script, "_stage_clis", lambda _context: None)
    monkeypatch.setattr(script, "_stage_runner_contract", lambda _context: None)

    def run(command, **kwargs):
        """Record each uv build working directory."""
        built.append(kwargs["cwd"])

        class Done:
            stdout = ""

        return Done()

    monkeypatch.setattr(script.subprocess, "run", run)
    script._stage_control_plane(tmp_path)

    assert [path.relative_to(script.REPO_ROOT).as_posix() for path in built] == [
        "packages/ge-api",
        "packages/ge-worker",
        "packages/ge-orchestrator",
    ]
    assert not list((tmp_path / "stage").glob("*.whl"))
    assert (tmp_path / "stage" / "requirements.txt").is_file()
    # The Dockerfile copies team/, so an unpaired build has it too, with no wheel.
    assert list((tmp_path / "team").iterdir()) == []


def test_control_plane_runner_contract_is_metadata_without_wheels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control-plane records the runner contract without staging execution wheels."""
    script = _load()
    monkeypatch.setattr(script, "runner_contract_digest", lambda: "c" * 64)

    class Done:
        stdout = "a" * 40 + "\n"

    monkeypatch.setattr(script.subprocess, "run", lambda *a, **k: Done())
    script._stage_runner_contract(tmp_path)

    assert sorted(
        path.relative_to(tmp_path).as_posix()
        for path in tmp_path.rglob("*")
        if path.is_file()
    ) == ["runner-code/runner-contract.json"]
    assert json.loads(
        (tmp_path / "runner-code" / "runner-contract.json").read_text()
    ) == {"contract": "c" * 64, "source_commit": "a" * 40}


def test_the_runtime_user_has_a_passwd_entry_and_home() -> None:
    """Harbor expands `~` on import, so the runtime uid needs a passwd entry and
    /home/ge (job dac7b07c failed without them, 2026-10-03)."""
    dockerfile = (SCRIPTS.parent / "images" / "runtime" / "Dockerfile").read_text()
    created = dockerfile.find("useradd --uid 65532")
    switched = dockerfile.rfind("USER 65532:65532")

    assert created != -1 and created < switched
    control = (SCRIPTS.parent / "images" / "control-plane" / "Dockerfile").read_text()
    assert "USER 0:0" in control and control.rstrip().endswith("USER 65532:65532")
    assert "--home-dir /home/ge" in dockerfile and "--create-home" in dockerfile


REPO = SCRIPTS.parent
WEB_IMAGE = REPO / "images" / "web"


def _load_fetch_node():
    """Import images/web/fetch_node.py, which is not on the package path."""
    spec = importlib.util.spec_from_file_location(
        "fetch_node", WEB_IMAGE / "fetch_node.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_every_node_pin_names_the_nvmrc_release_with_every_checksum() -> None:
    """.nvmrc states the Node release; pnpm's pin and the checksum row follow it,
    with web's two glibc arches and Zero's Alpine (musl) x64 build."""
    version = (REPO / ".nvmrc").read_text().strip()
    npmrc = dict(
        line.split("=", 1)
        for line in (REPO / "web" / ".npmrc").read_text().splitlines()
        if "=" in line
    )
    assert npmrc["use-node-version"] == version
    releases = json.loads((WEB_IMAGE / "node-releases.json").read_text())
    assert set(releases[version]) == {"x64", "arm64", "x64-musl"}
    for digest in releases[version].values():
        assert len(digest) == 64 and int(digest, 16) >= 0


def test_the_web_image_builds_from_artifact_registry_never_docker_hub() -> None:
    """Every base the web Dockerfile names is our registry's, or an earlier stage."""
    lines = (WEB_IMAGE / "Dockerfile").read_text().splitlines()
    bases = [line.split()[1] for line in lines if line.startswith("FROM ")]
    registry = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/"
    args = {
        line.split("=", 1)[0].split()[1]: line.split("=", 1)[1]
        for line in lines
        if line.startswith("ARG ") and "=" in line
    }
    for base in bases:
        resolved = args.get(base.removeprefix("${").removesuffix("}"), base)
        assert resolved.startswith(registry) and "@sha256:" in resolved, base


def test_the_web_context_carries_the_node_release_files(tmp_path: Path) -> None:
    """The Dockerfile's node stage copies these three from the staged context."""
    mod = _load()
    mod._stage_web(tmp_path)
    for path in (".nvmrc", "images/web/fetch_node.py", "images/web/node-releases.json"):
        assert (tmp_path / path).is_file(), path


@pytest.mark.parametrize("paired", [False, True])
def test_the_web_server_starts_on_a_port_the_next_release_can_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paired: bool,
) -> None:
    """Both builds stage the port and indexing preloads before the standalone server."""
    mod = _load()
    if paired:
        # The private assembler supplies app sources. The builder stages the helpers.
        monkeypatch.setattr(mod, "_run_assemble_web_zero", Mock())
        pair = mod.HostedPair(tmp_path, "a" * 40, "production")
        mod._stage_web(tmp_path, source_commit="b" * 40, hosted=pair)
    else:
        mod._stage_web(tmp_path)
    assert (tmp_path / "images/web/reuse-port.cjs").is_file()
    assert (tmp_path / "images/web/register.mjs").is_file()
    dockerfile = (WEB_IMAGE / "Dockerfile").read_text()
    assert "COPY images/web/reuse-port.cjs ./reuse-port.cjs" in dockerfile
    assert "COPY images/web/register.mjs ./register.mjs" in dockerfile
    assert (
        'CMD ["node", "--require", "./reuse-port.cjs", "--import", "./register.mjs", '
        '"web/server.js"]' in dockerfile
    )


def test_the_web_build_can_resolve_shared_analysis_fixtures(tmp_path: Path) -> None:
    """Both the archived context and build stage retain the shared test inputs."""
    mod = _load()
    mod._stage_web(tmp_path)
    fixtures = Path("packages/plugins/run-analysis/tests/fixtures")
    for name in (
        "judge_metrics.json",
        "execution_outcomes.json",
        "paired_metrics.json",
        "frozen_configuration.json",
    ):
        assert (tmp_path / fixtures / name).read_bytes() == (
            REPO / fixtures / name
        ).read_bytes()
    dockerfile = (WEB_IMAGE / "Dockerfile").read_text()
    build = dockerfile.split("FROM ${BASE} AS build", 1)[1].split("\nFROM ${BASE}", 1)[
        0
    ]
    assert f"COPY {fixtures}/ /repo/{fixtures}/" in build
    assert build.index(f"COPY {fixtures}/") < build.index("RUN pnpm build")


def _node_tarball(tmp_path: Path, version: str) -> Path:
    """A release-shaped tarball: one top folder holding bin/node."""
    import tarfile

    root = tmp_path / "src" / f"node-v{version}-linux-x64" / "bin"
    root.mkdir(parents=True)
    (root / "node").write_text("#!/bin/sh\n")
    dist = tmp_path / "dist" / f"v{version}"
    dist.mkdir(parents=True)
    tarball = dist / f"node-v{version}-linux-x64.tar.xz"
    with tarfile.open(tarball, "w:xz") as archive:
        archive.add(root.parent, arcname=f"node-v{version}-linux-x64")
    return tarball


def test_fetch_node_installs_a_tarball_whose_checksum_matches(tmp_path: Path) -> None:
    """The release's top folder is stripped, so bin/node lands under the target."""
    fetch = _load_fetch_node()
    tarball = _node_tarball(tmp_path, "9.9.9")
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    fetch.install(
        "9.9.9", digest, "x64", tmp_path / "out", dist=(tmp_path / "dist").as_uri()
    )
    assert (tmp_path / "out" / "bin" / "node").is_file()


def test_fetch_node_refuses_a_tarball_whose_checksum_differs(tmp_path: Path) -> None:
    """A tampered or wrong download never reaches the image."""
    fetch = _load_fetch_node()
    _node_tarball(tmp_path, "9.9.9")
    with pytest.raises(SystemExit, match="sha256"):
        fetch.install(
            "9.9.9",
            "0" * 64,
            "x64",
            tmp_path / "out",
            dist=(tmp_path / "dist").as_uri(),
        )
    assert not (tmp_path / "out").exists()


def test_fetch_node_takes_the_musl_build_from_nodejs_org(
    tmp_path: Path, monkeypatch
) -> None:
    """NODE_LIBC=musl reads the row's x64-musl checksum and takes the -musl tarball
    from nodejs.org's own dist, which publishes it beside the glibc builds."""
    fetch = _load_fetch_node()
    (tmp_path / ".nvmrc").write_text("9.9.9\n")
    releases = {"9.9.9": {"x64": "a" * 64, "arm64": "b" * 64, "x64-musl": "c" * 64}}
    (tmp_path / "node-releases.json").write_text(json.dumps(releases))
    calls: list[tuple] = []

    def record_install(*args: object, **kwargs: object) -> None:
        """Stand in for install and keep the arguments main passes it."""
        calls.append((args, kwargs))

    monkeypatch.setattr(fetch, "install", record_install)
    monkeypatch.setenv("TARGETARCH", "amd64")
    monkeypatch.setenv("NODE_LIBC", "musl")
    target = tmp_path / "out"
    fetch.main(
        [str(tmp_path / ".nvmrc"), str(tmp_path / "node-releases.json"), str(target)]
    )
    assert calls == [(("9.9.9", "c" * 64, "x64-musl", target), {})]


def test_fetch_node_sends_the_pinned_client_name(tmp_path: Path, monkeypatch) -> None:
    """nodejs.org gets the pinned_clis client name, never Python-urllib."""
    import urllib.request

    from ge_core import pinned_clis

    fetch = _load_fetch_node()
    tarball = _node_tarball(tmp_path, "9.9.9")
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    sent: list[object] = []

    def urlopen(request: object) -> object:
        """Record the request and stream the canned tarball."""
        sent.append(request)
        return tarball.open("rb")

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    fetch.install("9.9.9", digest, "x64", tmp_path / "out")

    (request,) = sent
    assert fetch.USER_AGENT == pinned_clis.USER_AGENT
    assert isinstance(request, urllib.request.Request)
    assert request.get_header("User-agent") == pinned_clis.USER_AGENT
    assert (tmp_path / "out" / "bin" / "node").is_file()


def _load_fetch_bun():
    """Import images/web/fetch_bun.py, which is not on the package path."""
    spec = importlib.util.spec_from_file_location(
        "fetch_bun", WEB_IMAGE / "fetch_bun.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_bun_pin_names_the_release_with_every_linux_checksum() -> None:
    """.bun-version sets the Bun release; bun-releases.json holds four Linux hashes."""
    version = (REPO / ".bun-version").read_text().strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    releases = json.loads((WEB_IMAGE / "bun-releases.json").read_text())
    assert set(releases[version]) == {
        "x64-baseline",
        "aarch64",
        "x64-musl-baseline",
        "aarch64-musl",
    }
    for digest in releases[version].values():
        assert len(digest) == 64 and int(digest, 16) >= 0


def _bun_zip(
    tmp_path: Path,
    version: str,
    arch: str = "x64-baseline",
    *,
    include_bin: bool = True,
) -> Path:
    """Build a release-shaped Bun zip holding `bun-linux-<arch>/bun`."""
    import zipfile

    dist = tmp_path / "dist" / f"bun-v{version}"
    dist.mkdir(parents=True, exist_ok=True)
    archive_path = dist / f"bun-linux-{arch}.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        if include_bin:
            archive.writestr(f"bun-linux-{arch}/bun", "#!/bin/sh\necho bun-fixture\n")
        else:
            archive.writestr(f"bun-linux-{arch}/README.txt", "no binary here\n")
    return archive_path


def test_fetch_bun_installs_a_zip_whose_checksum_matches(tmp_path: Path) -> None:
    """Install 0755 bin/bun and relative bin/bunx symlink on matching SHA-256."""
    fetch = _load_fetch_bun()
    archive = _bun_zip(tmp_path, "9.9.9", "x64-baseline")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    target = tmp_path / "out"
    fetch.install(
        "9.9.9", digest, "x64-baseline", target, dist=(tmp_path / "dist").as_uri()
    )
    bun = target / "bin" / "bun"
    bunx = target / "bin" / "bunx"
    assert bun.is_file()
    assert (bun.stat().st_mode & 0o777) == 0o755
    assert bunx.is_symlink() and os.readlink(bunx) == "bun"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_fetch_bun_refuses_a_zip_whose_checksum_differs(tmp_path: Path) -> None:
    """A tampered or wrong Bun download never reaches the target directory."""
    fetch = _load_fetch_bun()
    _bun_zip(tmp_path, "9.9.9", "x64-baseline")
    target = tmp_path / "out"
    with pytest.raises(SystemExit, match="sha256"):
        fetch.install(
            "9.9.9",
            "0" * 64,
            "x64-baseline",
            target,
            dist=(tmp_path / "dist").as_uri(),
        )
    assert not target.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_fetch_bun_refuses_existing_target_without_modifying_it(
    tmp_path: Path,
) -> None:
    """An existing target dir is refused instead of nesting the install inside."""
    fetch = _load_fetch_bun()
    archive = _bun_zip(tmp_path, "9.9.9", "x64-baseline")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    target = tmp_path / "out"
    target.mkdir()
    sentinel = target / "existing"
    sentinel.write_text("keep\n")
    with pytest.raises(SystemExit, match="target already exists"):
        fetch.install(
            "9.9.9", digest, "x64-baseline", target, dist=(tmp_path / "dist").as_uri()
        )
    assert [p.name for p in target.iterdir()] == ["existing"]
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_fetch_bun_refuses_zip_missing_binary_without_leaving_target(
    tmp_path: Path,
) -> None:
    """A zip lacking `bun-linux-<arch>/bun` fails cleanly without partial output."""
    fetch = _load_fetch_bun()
    archive = _bun_zip(tmp_path, "9.9.9", "x64-baseline", include_bin=False)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    target = tmp_path / "out"
    with pytest.raises(SystemExit, match="missing"):
        fetch.install(
            "9.9.9", digest, "x64-baseline", target, dist=(tmp_path / "dist").as_uri()
        )
    assert not target.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


@pytest.mark.parametrize(
    ("targetarch", "libc", "expected_arch", "expected_sha"),
    [
        ("amd64", None, "x64-baseline", "a" * 64),
        ("", "", "x64-baseline", "a" * 64),
        ("arm64", None, "aarch64", "b" * 64),
        ("amd64", "musl", "x64-musl-baseline", "c" * 64),
        ("arm64", "musl", "aarch64-musl", "d" * 64),
    ],
)
def test_fetch_bun_selects_arch_and_musl_from_env(
    tmp_path: Path,
    monkeypatch,
    targetarch: str,
    libc: str | None,
    expected_arch: str,
    expected_sha: str,
) -> None:
    """TARGETARCH and BUN_LIBC select the matching glibc or musl Linux release key."""
    fetch = _load_fetch_bun()
    (tmp_path / ".bun-version").write_text("9.9.9\n")
    releases = {
        "9.9.9": {
            "x64-baseline": "a" * 64,
            "aarch64": "b" * 64,
            "x64-musl-baseline": "c" * 64,
            "aarch64-musl": "d" * 64,
        }
    }
    (tmp_path / "bun-releases.json").write_text(json.dumps(releases))
    calls: list[tuple] = []

    def record_install(*args: object, **kwargs: object) -> None:
        """Record the arguments main passes to install."""
        calls.append((args, kwargs))

    monkeypatch.setattr(fetch, "install", record_install)
    monkeypatch.setenv("TARGETARCH", targetarch)
    if libc is None:
        monkeypatch.delenv("BUN_LIBC", raising=False)
    else:
        monkeypatch.setenv("BUN_LIBC", libc)
    target = tmp_path / "out"
    fetch.main(
        [
            str(tmp_path / ".bun-version"),
            str(tmp_path / "bun-releases.json"),
            str(target),
        ]
    )
    assert calls == [(("9.9.9", expected_sha, expected_arch, target), {})]


@pytest.mark.parametrize(
    "contents", ["", "1.4\n", "1.4.5-canary.1\n", "1.4.5\n1.4.6\n"]
)
def test_fetch_bun_rejects_malformed_version_pin(tmp_path: Path, contents: str) -> None:
    """Malformed `.bun-version` files fail loudly before any download."""
    fetch = _load_fetch_bun()
    pin = tmp_path / ".bun-version"
    pin.write_text(contents)
    releases = tmp_path / "bun-releases.json"
    releases.write_text("{}\n")
    with pytest.raises(SystemExit, match="invalid .bun-version"):
        fetch.main([str(pin), str(releases), str(tmp_path / "out")])


@pytest.mark.parametrize(
    ("targetarch", "libc"),
    [("s390x", "glibc"), ("amd64", "uclibc")],
)
def test_fetch_bun_rejects_unsupported_libc_or_arch(
    tmp_path: Path, monkeypatch, targetarch: str, libc: str
) -> None:
    """Unsupported TARGETARCH or BUN_LIBC fails loudly before reading checksums."""
    fetch = _load_fetch_bun()
    pin = tmp_path / ".bun-version"
    pin.write_text("9.9.9\n")
    releases = tmp_path / "bun-releases.json"
    releases.write_text("{}\n")
    monkeypatch.setenv("TARGETARCH", targetarch)
    monkeypatch.setenv("BUN_LIBC", libc)
    with pytest.raises(SystemExit, match="unsupported Bun target"):
        fetch.main([str(pin), str(releases), str(tmp_path / "out")])


def test_fetch_bun_sends_the_pinned_client_name(tmp_path: Path, monkeypatch) -> None:
    """GitHub release fetches send the pinned_clis client name, never Python-urllib."""
    import urllib.request

    from ge_core import pinned_clis

    fetch = _load_fetch_bun()
    archive = _bun_zip(tmp_path, "9.9.9", "x64-baseline")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    sent: list[object] = []

    def urlopen(request: object) -> object:
        """Record the request and stream the canned zip."""
        sent.append(request)
        return archive.open("rb")

    monkeypatch.setattr(fetch.urllib.request, "urlopen", urlopen)
    fetch.install("9.9.9", digest, "x64-baseline", tmp_path / "out")

    (request,) = sent
    assert fetch.USER_AGENT == pinned_clis.USER_AGENT
    assert isinstance(request, urllib.request.Request)
    assert request.get_header("User-agent") == pinned_clis.USER_AGENT
    assert (tmp_path / "out" / "bin" / "bun").is_file()


def _local_store(
    monkeypatch, mod, listing: str, *, rm_status: int = 0, ids: list[str] | None = None
) -> list[list[str]]:
    """`docker image ls <repository>` as beast printed it on 2026-10-18, the tag's
    image *ids* in inspection order, and the removals asked for."""
    calls: list[list[str]] = []
    real_run = mod.subprocess.run
    inspected = list(ids or [])

    def run(command, *args, **kwargs):
        """Answer the image store's listing, inspection and removal from the fixture."""
        if command[:3] == ["docker", "image", "inspect"]:
            found = inspected.pop(0) if inspected else ""
            return mod.subprocess.CompletedProcess(command, int(not found), found, "")
        if command[:3] == ["docker", "image", "ls"]:
            calls.append(command)
            return mod.subprocess.CompletedProcess(command, 0, listing, "")
        if command[:3] == ["docker", "image", "rm"]:
            calls.append(command)
            return mod.subprocess.CompletedProcess(command, rm_status, "", "in use\n")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", run)
    return calls


def _pushing_build(mod, digest: str):
    """A buildx push that reports *digest* in its metadata file."""

    def build(command: list[str]) -> int:
        """Write the pushed digest where buildx's --metadata-file points."""
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": digest}))
        return 0

    return build


BEAST_WEB = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/web"


def test_a_push_drops_the_repositorys_older_local_copies(monkeypatch) -> None:
    """Beast's Docker disk filled on 2026-10-18 with ~965 pushed release copies; the
    registry keeps every tag, so only the one just pushed stays local."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(
        mod.subprocess, "call", _pushing_build(mod, "sha256:" + "e" * 64)
    )
    calls = _local_store(
        monkeypatch,
        mod,
        f"{BEAST_WEB}:sha-new 82a1f7479d6f\n"
        f"{BEAST_WEB}:sha-old1 727516c0324b\n"
        f"{BEAST_WEB}:sha-old2 d620635a3dac\n"
        f"{BEAST_WEB}:<none> 5b0c1f2a9e44\n",
    )

    status = mod.main(
        ["web", "--registry", BEAST_WEB.rsplit("/", 1)[0], "--image-version", "sha-new"]
    )

    assert status == 0
    assert calls[0][:4] == ["docker", "image", "ls", BEAST_WEB]
    assert calls[1] == [
        "docker",
        "image",
        "rm",
        f"{BEAST_WEB}:sha-old1",
        f"{BEAST_WEB}:sha-old2",
        "5b0c1f2a9e44",
    ]


def test_a_copy_still_in_use_never_fails_the_build(monkeypatch, capsys) -> None:
    """A container running an old copy keeps it; the release still gets its digest."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(
        mod.subprocess, "call", _pushing_build(mod, "sha256:" + "f" * 64)
    )
    _local_store(
        monkeypatch,
        mod,
        f"{BEAST_WEB}:sha-new 82a1f7479d6f\n{BEAST_WEB}:sha-old 727516c0324b\n",
        rm_status=1,
    )

    status = mod.main(
        ["web", "--registry", BEAST_WEB.rsplit("/", 1)[0], "--image-version", "sha-new"]
        + ["--json"]
    )

    assert status == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ref"] == (
        f"{BEAST_WEB}@sha256:{'f' * 64}"
    )


def test_a_local_build_keeps_every_copy(monkeypatch) -> None:
    """--no-push loads the image to try it out, so nothing local is removed."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(mod.subprocess, "call", lambda _command: 0)
    calls = _local_store(monkeypatch, mod, f"{BEAST_WEB}:sha-old 727516c0324b\n")

    assert mod.main(["web", "--no-push"]) == 0
    assert calls == []


def test_a_stray_listing_line_never_costs_the_pushed_record(
    monkeypatch, capsys
) -> None:
    """PR 1050 review: a line that is not `ref id` is skipped, so Deploy still reads the
    JSON record of an image that is already pushed."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(
        mod.subprocess, "call", _pushing_build(mod, "sha256:" + "9" * 64)
    )
    calls = _local_store(
        monkeypatch,
        mod,
        f"WARNING: daemon is low on space\n{BEAST_WEB}:sha-old 727516c0324b\n",
    )

    status = mod.main(
        ["web", "--registry", BEAST_WEB.rsplit("/", 1)[0], "--image-version", "sha-new"]
        + ["--json"]
    )

    assert status == 0
    assert calls[1] == ["docker", "image", "rm", f"{BEAST_WEB}:sha-old"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ref"] == (
        f"{BEAST_WEB}@sha256:{'9' * 64}"
    )


@pytest.mark.parametrize(
    ("after", "removed"), [("sha256:new", True), ("sha256:old", False)]
)
def test_a_same_tag_rebuild_drops_the_image_it_displaced(
    monkeypatch, after: str, removed: bool
) -> None:
    """A manual rebuild at the same tag leaves the image it replaced dangling, which the
    repository listing never shows; an identical rebuild keeps its one image."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(
        mod.subprocess, "call", _pushing_build(mod, "sha256:" + "8" * 64)
    )
    calls = _local_store(
        monkeypatch,
        mod,
        f"{BEAST_WEB}:sha-new 82a1f7479d6f\n",
        ids=["sha256:old", after],
    )

    status = mod.main(
        ["web", "--registry", BEAST_WEB.rsplit("/", 1)[0], "--image-version", "sha-new"]
    )

    assert status == 0
    removals = [call for call in calls if call[:3] == ["docker", "image", "rm"]]
    assert removals == ([["docker", "image", "rm", "sha256:old"]] if removed else [])


def test_web_build_forwards_only_declared_public_build_arguments(
    tmp_path: Path,
) -> None:
    """The pilot URL reaches the web build without forwarding either signing secret."""
    mod = _load()
    environment = {
        "NEXT_PUBLIC_GE_ZERO_URL": "https://zero.example.test",
        "GE_API_ZERO_SIGNING_SECRET": "private-api-secret",
        "ZERO_ADMIN_PASSWORD": "private-admin-secret",
    }
    command = mod.build_command(
        mod.IMAGES["web"],
        "r/web:test",
        "abc",
        tmp_path,
        push=False,
        build_environment=environment,
    )
    assert "NEXT_PUBLIC_GE_ZERO_URL=https://zero.example.test" in command
    # Review finding (bare "private-" check weakened) shown invalid: these are the only
    # private values the environment seeds, and the bare prefix also matched the --file
    # and context paths of a checkout under `.worktrees/private-*`.
    assert not any(
        secret in argument
        for secret in ("private-api-secret", "private-admin-secret")
        for argument in command
    )
    disabled = mod.build_command(
        mod.IMAGES["web"],
        "r/web:test",
        "abc",
        tmp_path,
        push=False,
        build_environment={},
    )
    assert not any(
        argument.startswith("NEXT_PUBLIC_GE_ZERO_URL=") for argument in disabled
    )


def _zero_client_dependencies(repo: Path) -> set[str]:
    """Collect Zero sources reached by the web client's imports."""
    zero_src = repo / "services/zero/src"
    client = repo / "web/src/lib/zero-reads.tsx"
    imports = re.compile(
        r"""(?:\bfrom\s*|\bimport\s*(?:\(\s*)?)['"](\.{1,2}/[^'"]+)['"]"""
    )
    reachable: set[Path] = set()
    pending = [client]
    while pending:
        source = pending.pop()
        if source in reachable:
            continue
        reachable.add(source)
        for specifier in imports.findall(source.read_text()):
            target = (source.parent / specifier).resolve()
            candidates = (
                [target]
                if target.suffix
                else [
                    target.with_suffix(suffix)
                    for suffix in (".ts", ".tsx", ".js", ".jsx")
                ]
                + [
                    target / f"index{suffix}"
                    for suffix in (".ts", ".tsx", ".js", ".jsx")
                ]
            )
            resolved = next(
                (candidate for candidate in candidates if candidate.is_file()), None
            )
            if resolved is None:
                assert not target.is_relative_to(zero_src), (
                    f"unresolved in-scope Zero import: {source}: {specifier}"
                )
                continue
            if resolved.is_relative_to(zero_src):
                pending.append(resolved)

    return {
        path.relative_to(repo).as_posix()
        for path in reachable
        if path.is_relative_to(zero_src)
    }


def test_web_stages_zero_sources_required_by_the_client(
    tmp_path: Path, monkeypatch
) -> None:
    """The web build context includes the Zero sources its client imports."""
    mod = _load()
    paths: list[str] = []

    def archive(context: Path, *selected: str) -> None:
        """Record the source paths selected for the real git archive."""
        assert context == tmp_path
        paths.extend(selected)

    monkeypatch.setattr(mod, "_archive", archive)
    mod._stage_web(tmp_path)
    # The whole directory, as the Zero image stages it: a file the web starts importing
    # needs no list edit.
    assert [path for path in paths if path.startswith("services/zero")] == [
        "services/zero/src"
    ]
    build = (WEB_IMAGE / "Dockerfile").read_text()
    assert "COPY services/zero/src /repo/services/zero/src/" in build
    assert "ln -s /repo/web/node_modules /repo/services/zero/node_modules" in build
    assert build.index("COPY services/zero/") < build.index("RUN pnpm build")

    required = _zero_client_dependencies(mod.REPO_ROOT)
    assert {
        "services/zero/src/queries.ts",
        "services/zero/src/schema.ts",
        "services/zero/src/public-schema.ts",
    } <= required
    assert all(path.startswith("services/zero/src/") for path in required)


def test_the_zero_image_stages_the_files_its_dockerfile_copies(
    tmp_path: Path, monkeypatch
) -> None:
    """Zero was built by hand; its row stages what services/zero/Dockerfile COPYs."""
    mod = _load()
    paths: list[str] = []

    def record_archive(context: Path, *selected: str) -> None:
        """Stand in for _archive and keep the paths the stage selects."""
        paths.extend(selected)

    monkeypatch.setattr(mod, "_archive", record_archive)
    mod.IMAGES["zero"].stage(tmp_path)
    assert paths == [
        "services/zero/package.json",
        "services/zero/package-lock.json",
        "services/zero/src",
        ".nvmrc",
        "images/web/fetch_node.py",
        "images/web/node-releases.json",
    ]
    # BuildKit applies the Dockerfile's own ignore file to the staged context too.
    ignore = mod.IMAGES["zero"].dockerfile.with_name("Dockerfile.dockerignore")
    allowed = set(ignore.read_text().splitlines())
    assert [p for p in paths if {f"!{p}", f"!{p}/"}.isdisjoint(allowed)] == []
    dockerfile = mod.IMAGES["zero"].dockerfile.read_text()
    # Zero runs .nvmrc's Node (Alpine build), not upstream's Node 22.23.1.
    assert "ARG NODE_LIBC=musl" in dockerfile
    assert "COPY --from=node /opt/node/bin/node /usr/local/bin/node" in dockerfile
    assert (
        "COPY services/zero/package.json services/zero/package-lock.json ./"
        in dockerfile
    )
    assert "COPY services/zero/src ./src" in dockerfile
    tag = "r.example/p/ge/zero:sha-abc"
    offered = {"ca-certificates-bundle": "a" * 64}
    command = mod.build_command(
        mod.IMAGES["zero"], tag, "abc", tmp_path, push=True, offered=offered
    )
    assert command[-1] == str(tmp_path) and tag in command


# Review note (PR 2081): the Zero tests stay beside the `_load` and `_registry` helpers
# they share, since a split module would have to copy them. ge-core's test modules
# already run to 8,662 lines (test_gcp_batch_runner.py).
#: What `_stage_zero` archives, with the Dockerfile and the ignore file BuildKit reads.


def _printed_tag(mod, capsys, *extra: str) -> str:
    """The tag `--print` names for Zero at the checkout's HEAD."""
    assert mod.main(["zero", "--registry", "r.example/p/ge", "--print", *extra]) == 0
    return json.loads(capsys.readouterr().out)["tag"]


def test_two_commits_with_the_same_zero_inputs_name_the_same_image(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """PR 09b: a merge that leaves Zero's inputs alone names the same image, so
    `--reuse` finds its digest and the Zero VM keeps its container."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    first = _printed_tag(mod, capsys)

    _commit(repo, "README.md", "two\n")

    assert _printed_tag(mod, capsys) == first


@pytest.mark.parametrize(
    ("path", "edit"),
    [
        ("services/zero/src/launcher.ts", "\nvoid 0;\n"),
        ("services/zero/package.json", None),
        ("services/zero/package-lock.json", "\n"),
        (".nvmrc", "\n"),
        ("images/web/fetch_node.py", "\n"),
        ("images/web/node-releases.json", "\n"),
        ("services/zero/Dockerfile", "\n"),
        ("services/zero/Dockerfile.dockerignore", "\n"),
    ],
)
def test_one_changed_byte_in_any_zero_input_names_a_new_image(
    path: str, edit: str | None, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Every Zero input moves the tag when its runtime behavior changes."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    first = _printed_tag(mod, capsys)

    if path == "services/zero/package.json":
        data = json.loads((repo / path).read_text())
        data["dependencies"]["zod"] = "0.0.0-test"
        updated = json.dumps(data, indent=2) + "\n"
    else:
        assert edit is not None
        updated = (repo / path).read_text() + edit
    _commit(repo, path, updated)

    assert _printed_tag(mod, capsys) != first


def test_zero_comment_and_formatting_edits_keep_the_same_tag(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Comment and blank-line edits outside templates keep the same Zero tag."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    first = _printed_tag(mod, capsys)

    target = repo / "services/zero/src/config.ts"
    original = target.read_text()
    _commit(
        repo,
        "services/zero/src/config.ts",
        "// header comment\n" + original + "\n/* trailing\n   note */\n",
    )
    assert _printed_tag(mod, capsys) == first

    _commit(repo, "services/zero/src/config.ts", original + "\nvoid 0;\n")
    assert _printed_tag(mod, capsys) != first


def test_zero_added_or_renamed_src_file_names_a_new_image(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Adding or renaming a file under services/zero/src moves the Zero tag."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    first = _printed_tag(mod, capsys)

    _commit(repo, "services/zero/src/extra.ts", "// comment only\n")
    added = _printed_tag(mod, capsys)
    assert added != first

    (repo / "services/zero/src/extra.ts").unlink()
    _commit(repo, "services/zero/src/renamed.ts", "// comment only\n")
    assert _printed_tag(mod, capsys) != added


@pytest.mark.parametrize(
    ("mutate", "should_change"),
    [
        (lambda d: d["scripts"].__setitem__("test", "echo modified"), False),
        (lambda d: d["devDependencies"].__setitem__("typescript", "9.9.9"), False),
        (lambda d: d.__setitem__("version", "9.9.9"), False),
        (lambda d: d["dependencies"].__setitem__("zod", "9.9.9"), True),
        (lambda d: d.__setitem__("optionalDependencies", {"fsevents": "2.3.3"}), True),
        (lambda d: d.__setitem__("peerDependencies", {"pg": "^8.0.0"}), True),
        (lambda d: d["overrides"].__setitem__("undici@^7", "7.30.2"), True),
        (
            lambda d: d.__setitem__("peerDependenciesMeta", {"x": {"optional": True}}),
            True,
        ),
        (lambda d: d.__setitem__("bundleDependencies", ["zod"]), True),
        (lambda d: d.__setitem__("bundledDependencies", ["zod"]), True),
        (lambda d: d.__setitem__("workspaces", ["packages/*"]), True),
        (lambda d: d.__setitem__("cpu", ["x64"]), True),
        (lambda d: d.__setitem__("os", ["linux"]), True),
        (lambda d: d.__setitem__("libc", ["musl"]), True),
        (lambda d: d.__setitem__("type", "commonjs"), True),
        (lambda d: d.__setitem__("imports", {"#x": "./src/config.ts"}), True),
        (lambda d: d["scripts"].__setitem__("preinstall", "echo hi"), True),
        (lambda d: d["scripts"].__setitem__("install", "echo hi"), True),
        (lambda d: d["scripts"].__setitem__("postinstall", "echo hi"), True),
        (lambda d: d["scripts"].__setitem__("prepublish", "echo hi"), True),
        (lambda d: d["scripts"].__setitem__("preprepare", "echo hi"), True),
        (lambda d: d["scripts"].__setitem__("prepare", "echo hi"), True),
        (lambda d: d["scripts"].__setitem__("postprepare", "echo hi"), True),
    ],
)
def test_zero_package_json_hashes_only_runtime_and_lifecycle_fields(
    mutate, should_change: bool, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Non-runtime package.json edits keep the tag; runtime/lifecycle edits move it."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    first = _printed_tag(mod, capsys)

    data = json.loads((repo / "services/zero/package.json").read_text())
    mutate(data)
    _commit(repo, "services/zero/package.json", json.dumps(data, indent=4) + "\n")

    assert (_printed_tag(mod, capsys) != first) is should_change


def test_zero_package_json_preserves_conditional_imports_order() -> None:
    """Reordering conditional targets inside `imports` changes the manifest hash."""
    zero_package_runtime_manifest = _load(
        "zero_runtime_inputs"
    ).zero_package_runtime_manifest

    first = zero_package_runtime_manifest(
        json.dumps(
            {"imports": {"#t": {"node": "./a.ts", "default": "./b.ts"}}}
        ).encode()
    )
    swapped = zero_package_runtime_manifest(
        json.dumps(
            {"imports": {"#t": {"default": "./b.ts", "node": "./a.ts"}}}
        ).encode()
    )
    assert first != swapped


def test_zero_package_json_with_lifecycle_script_hashes_version_changes() -> None:
    """When an install lifecycle script exists, changing `version` moves the hash."""
    zero_package_runtime_manifest = _load(
        "zero_runtime_inputs"
    ).zero_package_runtime_manifest

    v1 = zero_package_runtime_manifest(
        json.dumps({"version": "1.0.0", "scripts": {"postinstall": "echo x"}}).encode()
    )
    v2 = zero_package_runtime_manifest(
        json.dumps({"version": "2.0.0", "scripts": {"postinstall": "echo x"}}).encode()
    )
    assert v1 != v2


@pytest.mark.parametrize(
    ("source", "expected", "fallback"),
    [
        (
            "const a = '//' + \"http://x\"; // strip",
            "const a = '//' + \"http://x\";",
            False,
        ),
        ("const r = /\\/\\*/; // comment", "const r = /\\/\\*/;", False),
        ("const r = /[/]/; /* block */", "const r = /[/]/;", False),
        ("const z = a / b / c; // div", "const z = a / b / c;", False),
        (
            "const u = `${x + '//'} /* keep */ ${y /* strip */}`;",
            "const u = `${x + '//'} /* keep */ ${y}`;",
            False,
        ),
        ("return /*\nmulti\n*/ x;", "return\nx;", False),
        (
            "debugger\n/[//]/.exec(sideEffect()); // c",
            "debugger\n/[//]/.exec(sideEffect());",
            False,
        ),
        (
            "const x = a.return / 1 + /[//]/.test(s); // c",
            "const x = a.return / 1 + /[//]/.test(s);",
            False,
        ),
        (
            "for (const x of /[//]/.source) { console.log(1); }",
            "for (const x of /[//]/.source) { console.log(1); }",
            True,
        ),
        (
            'let x\n/[//]/.test("x"); console.log("old");',
            'let x\n/[//]/.test("x"); console.log("old");',
            True,
        ),
        (
            '\ufeff/[//]/.test("x"); console.log("old");',
            '\ufeff/[//]/.test("x"); console.log("old");',
            True,
        ),
        (
            'const caf\u00e9 = 1;/[//]/.test("x");',
            'const caf\u00e9 = 1;/[//]/.test("x");',
            True,
        ),
        ('let x\v/[//]/.test("x");', 'let x\v/[//]/.test("x");', True),
        ('let x\f/[//]/.test("x");', 'let x\f/[//]/.test("x");', True),
        (
            "const await = 4; console.log(await / 2 / /[//]a/.source.length);",
            "const await = 4; console.log(await / 2 / /[//]a/.source.length);",
            True,
        ),
        (
            "const \\u{61}return = 4; "
            "console.log(\\u{61}return / 2 / /[//]a/.source.length);",
            "const \\u{61}return = 4; "
            "console.log(\\u{61}return / 2 / /[//]a/.source.length);",
            True,
        ),
        (
            "class X extends /[//]/.constructor { value() { return 1; } } // c",
            "class X extends /[//]/.constructor { value() { return 1; } }",
            False,
        ),
        (
            "const x = (a + b) / c; // ambiguous",
            "const x = (a + b) / c; // ambiguous",
            True,
        ),
        ("// note\rconst x = 1;\n", "// note\rconst x = 1;\n", True),
        ("// note\u2028const x = 1;\n", "// note\u2028const x = 1;\n", True),
        ("const s = 'unterminated; // raw", "const s = 'unterminated; // raw", True),
        ("const c = 1; /* unterminated", "const c = 1; /* unterminated", True),
    ],
)
def test_strip_js_comments_traps_and_safe_fallbacks(
    source: str, expected: str, fallback: bool
) -> None:
    """Strings, regexes, template ${...}, division, ASI newlines behave safely."""
    strip_js_comments = _load("zero_runtime_inputs").strip_js_comments

    out, fell_back = strip_js_comments(source.encode())
    assert fell_back is fallback
    assert out.decode() == expected


def test_strip_js_comments_on_all_real_zero_sources() -> None:
    """All real zero/src files strip without fallback, idempotently, keeping strings."""
    strip_js_comments = _load("zero_runtime_inputs").strip_js_comments

    src_dir = SCRIPTS.parent / "services" / "zero" / "src"
    files = sorted(src_dir.glob("*.ts"))
    assert files
    for path in files:
        raw = path.read_bytes()
        stripped, fell_back = strip_js_comments(raw)
        assert not fell_back, f"{path.name} fell back to raw bytes"
        again, fell_back2 = strip_js_comments(stripped)
        assert not fell_back2 and again == stripped, f"{path.name} is not idempotent"
        # Every quoted literal on non-comment lines must survive verbatim.
        decoded = stripped.decode()
        for line in raw.decode().splitlines():
            s = line.lstrip()
            if not s or s.startswith(("//", "/*", "*")) or "/*" in line or "//" in line:
                continue
            for lit in re.findall(
                r"'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"", line
            ):
                assert lit in decoded, f"{path.name} lost string literal {lit}"


def test_zero_symlink_blob_is_hashed_raw_and_distinguishes_targets(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Symlink blobs (`120000`) hold link targets, not JS, so `//` is not stripped."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    link = repo / "services/zero/src/current.ts"
    os.symlink("impl//a.ts", link)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "symlink a")
    first = _printed_tag(mod, capsys)

    link.unlink()
    os.symlink("impl//b.ts", link)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "symlink b")

    assert _printed_tag(mod, capsys) != first


def test_listed_inputs_preserves_raw_path_framing_for_newlines_and_non_utf8(
    monkeypatch,
) -> None:
    """Newline and non-UTF-8 paths in `ls-tree -z` do not collide or raise."""
    mod = _load()
    image = replace(mod.IMAGES["zero"], normalize_input=lambda _p, raw: raw)
    sha_a = b"a" * 40
    sha_b = b"b" * 40
    split_records = (
        b"100644 blob "
        + sha_a
        + b"\tservices/zero/a.txt\0"
        + b"100644 blob "
        + sha_b
        + b"\tservices/zero/b.txt\0"
    )
    smuggled_newline = (
        b"100644 blob "
        + sha_a
        + b"\tservices/zero/a.txt\n100644 blob "
        + sha_b
        + b"\tservices/zero/b.txt\0"
    )
    non_utf8 = b"100644 blob " + sha_a + b"\tservices/zero/src/bad\xff.ts\0"

    monkeypatch.setattr(mod, "_git_blobs", lambda blobs: {b: b"code" for b in blobs})

    def run_for(stdout: bytes) -> bytes:
        """Run `_listed_inputs` with `git ls-tree -z` returning *stdout*."""

        def fake_run(*_a, **_k):
            """Return stubbed `ls-tree -z` stdout."""
            return subprocess.CompletedProcess(["git"], 0, stdout=stdout, stderr=b"")

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        return mod._listed_inputs(image)

    assert run_for(split_records) != run_for(smuggled_newline)
    listed = run_for(non_utf8)
    assert b"services/zero/src/bad\xff.ts\0" in listed


def test_zero_runtime_inputs_lives_in_scripts_and_is_deployable() -> None:
    """Zero normalization sits beside build_hosted_image.py and triggers deploys."""
    assert (SCRIPTS / "zero_runtime_inputs.py").is_file()
    assert not (
        SCRIPTS.parent / "packages/ge-core/src/ge_core/zero_runtime_inputs.py"
    ).exists()
    spec = importlib.util.spec_from_file_location(
        "deploy_decide", SCRIPTS / "deploy_decide.py"
    )
    assert spec and spec.loader
    deploy_decide = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy_decide)
    assert deploy_decide.deployable(["scripts/zero_runtime_inputs.py"]) == [
        "scripts/zero_runtime_inputs.py"
    ]


@pytest.mark.parametrize("stage", [0, 1])
def test_a_new_base_digest_names_a_new_image(
    stage: int, tmp_path: Path, monkeypatch, capsys
) -> None:
    """The two base images are pinned by digest in the Dockerfile, read from it so a
    base bump needs no edit here, and moving either one renames the image."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    dockerfile = repo / "services" / "zero" / "Dockerfile"
    digests = re.findall(
        r"^FROM \S+@sha256:([0-9a-f]{64})\b", dockerfile.read_text(), re.M
    )
    assert len(digests) == 2
    pinned = digests[stage]
    first = _printed_tag(mod, capsys)

    _commit(
        repo,
        "services/zero/Dockerfile",
        dockerfile.read_text().replace(pinned, "e" * 64),
    )

    assert _printed_tag(mod, capsys) != first


def test_a_newer_ca_bundle_names_a_new_image(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Alpine serves only its newest bundle, and a new one renames Zero though no file
    changed."""
    mod = _load()
    bundle = ["20261020-r0"]
    _zero_repo(tmp_path, monkeypatch, mod, bundle)
    first = _printed_tag(mod, capsys)

    bundle[0] = "20261120-r0"

    assert _printed_tag(mod, capsys) != first


def test_the_staged_zero_files_are_the_files_its_tag_hashes(
    tmp_path: Path, monkeypatch
) -> None:
    """A file the stage ships outside the hash could change the image under an old tag,
    so Zero's stage archives its row's inputs and nothing else."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    context = tmp_path / "context"
    context.mkdir()

    mod.IMAGES["zero"].stage(context)

    staged = {
        p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file()
    }
    hashed = _git(
        repo, "ls-tree", "-r", "--name-only", "HEAD", "--", *mod.IMAGES["zero"].inputs
    )
    listed = {
        record.split(b"\t", 1)[1].decode()
        for record in mod._listed_inputs(mod.IMAGES["zero"]).split(b"\0")
        if record
    }
    assert staged == set(hashed.split()) == listed


@pytest.mark.parametrize(
    ("path", "edit"),
    [
        ("services/zero/Dockerfile", "\nENV GE_LOCAL_TRY=1\n"),
        ("services/zero/Dockerfile.dockerignore", "\n*.log\n"),
    ],
)
def test_an_uncommitted_dockerfile_or_ignore_edit_names_a_new_image(
    tmp_path: Path, monkeypatch, capsys, path: str, edit: str
) -> None:
    """PR 2081 review: buildx reads the Dockerfile and ignore file from the checkout, so
    an --allow-dirty edit to either names its own image, never the clean one's."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    clean = _printed_tag(mod, capsys)
    kept = (repo / path).read_text()

    (repo / path).write_text(kept + edit)
    assert _printed_tag(mod, capsys) != clean
    (repo / path).write_text(kept)
    assert _printed_tag(mod, capsys) == clean


# Review note (PR 2111: "remove review-history labels from test docstrings"): a
# `PR <n> review:` prefix is how this file marks a test added for a review finding
# (Code rule 1), and the PR number it names cannot go stale. This one note covers
# every such docstring in the file (Code rule 3: state a fact once).
def test_a_zero_command_without_its_bundle_digest_is_refused(tmp_path: Path) -> None:
    """PR 2111 review: the bundle step refuses a build without its file's SHA-256, so
    build_command refuses to write a Zero command that lacks one."""
    mod = _load()
    tag = "r.example/p/ge/zero:content-abc"

    with pytest.raises(ValueError, match="ca-certificates-bundle"):
        mod.build_command(mod.IMAGES["zero"], tag, "abc", tmp_path, push=True)


def test_zero_builds_with_its_version_in_place_of_the_commit(tmp_path: Path) -> None:
    """Zero's build arg is the content version instead of the commit, so a new Alpine
    bundle, which changes that version, reruns the Dockerfile's CA refresh."""
    mod = _load()
    tag = "r.example/p/ge/zero:content-abc"

    command = mod.build_command(
        mod.IMAGES["zero"],
        tag,
        "f00d",
        tmp_path,
        push=True,
        release="r/ge/zero:sha-f00d",
        offered={"ca-certificates-bundle": "b" * 64},
    )

    assert "GE_CONTENT_VERSION=content-abc" in command
    assert f"GE_APK_SHA256_CA_CERTIFICATES_BUNDLE={'b' * 64}" in command
    assert not [arg for arg in command if "GE_SOURCE_COMMIT" in arg]
    assert command[command.index("--tag") : command.index("--tag") + 4] == [
        "--tag",
        tag,
        "--tag",
        "r/ge/zero:sha-f00d",
    ]


def _tagging(monkeypatch, mod, exit_code: int = 0) -> list[list[str]]:
    """`gcloud artifacts docker tags add`, recorded; other commands run as before."""
    added: list[list[str]] = []
    earlier = mod.subprocess.run

    def run(command, *args, **kwargs):
        """Record `tags add`, exiting with *exit_code*; other commands run for real."""
        if command[:5] != ["gcloud", "artifacts", "docker", "tags", "add"]:
            return earlier(command, *args, **kwargs)
        added.append(command)
        said = "" if exit_code == 0 else "ERROR: (gcloud) PERMISSION_DENIED\n"
        return mod.subprocess.CompletedProcess(command, exit_code, "", said)

    monkeypatch.setattr(mod.subprocess, "run", run)
    return added


def test_a_reused_zero_image_gets_the_releases_tag_on_the_same_digest(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """PR 09b: a release that reuses a digest puts its own `sha-` tag on it, so the
    prune's release and later-commit holds keep the build Zero runs."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))
    tag = _printed_tag(mod, capsys)
    _registry(monkeypatch, mod, {tag: "sha256:" + "c" * 64})
    added = _tagging(monkeypatch, mod)

    status = mod.main(
        ["zero", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0
    ref = f"r.example/p/ge/zero@sha256:{'c' * 64}"
    assert added == [
        ["gcloud", "artifacts", "docker", "tags", "add", ref]
        + ["r.example/p/ge/zero:sha-abc", "--quiet"]
    ]
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (record["ref"], record["tag"]) == (ref, tag)


def test_a_new_zero_image_is_pushed_under_both_tags(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A first build of new inputs pushes the content tag and the release's tag."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    tag = _printed_tag(mod, capsys)
    _registry(monkeypatch, mod, {})
    added = _tagging(monkeypatch, mod)
    built: list[list[str]] = []

    def build(command: list[str]) -> int:
        """Record the buildx call and write a digest to the metadata file it names."""
        built.append(command)
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "d" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    status = mod.main(
        ["zero", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0 and added == []
    assert built[0][built[0].index("--tag") : built[0].index("--tag") + 4] == [
        "--tag",
        tag,
        "--tag",
        "r.example/p/ge/zero:sha-abc",
    ]
    assert f"GE_CONTENT_VERSION={tag.rsplit(':', 1)[1]}" in built[0]


def test_a_refused_release_tag_stops_the_release(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Without its `sha-` tag the prune's release hold cannot find the reused build, so
    the step fails instead of naming a digest the next prune may delete."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    tag = _printed_tag(mod, capsys)
    _registry(monkeypatch, mod, {tag: "sha256:" + "c" * 64})
    _tagging(monkeypatch, mod, exit_code=1)

    with pytest.raises(SystemExit, match="PERMISSION_DENIED"):
        mod.main(
            ["zero", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
            + ["--json", "--reuse"]
        )
    assert "{" not in capsys.readouterr().out


def test_a_reuse_with_no_release_version_tags_nothing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A hand run with no `--image-version` names the image by its content alone."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    tag = _printed_tag(mod, capsys)
    _registry(monkeypatch, mod, {tag: "sha256:" + "c" * 64})
    added = _tagging(monkeypatch, mod)

    assert mod.main(["zero", "--registry", "r.example/p/ge", "--reuse"]) == 0
    assert added == []


def test_new_bundle_bytes_under_the_same_version_name_a_new_image(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """PR 2081 review: Alpine serving other bytes under the same CA bundle version
    names a new image, so reuse cannot keep a build of the old bytes."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, None)
    served = [b"bundle bytes"]
    real_run = mod.subprocess.run

    def run(command, *args, **kwargs):
        """Answer apk's search with one version and its fetch with *served*; other
        commands run for real."""
        if command[:2] != ["docker", "run"]:
            return real_run(command, *args, **kwargs)
        # Review note: the code no longer searches; this gives both files one version,
        # so a tag that hashed the version alone would fail the assert below.
        if "search" in command:
            printed = "ca-certificates-bundle-20261020-r0\n"
            return mod.subprocess.CompletedProcess(command, 0, printed, "")
        return mod.subprocess.CompletedProcess(command, 0, served[0], b"")

    monkeypatch.setattr(mod.subprocess, "run", run)
    first = _printed_tag(mod, capsys)
    served[0] = b"other bundle bytes"

    assert _printed_tag(mod, capsys) != first


def test_the_bundle_file_is_fetched_in_the_last_stages_base(monkeypatch) -> None:
    """The fetch runs in the final stage's base with that image's own apk; the stub
    returns a gzip stream, as the real fetch there did on 2026-11-16."""
    mod = _load()
    asked: list[list[str]] = []
    real_run = mod.subprocess.run
    served = b"\x1f\x8b\x08\x00 bundle"

    def run(command, *args, **kwargs):
        """Answer `docker run` with the bundle file; other commands run for real."""
        if command[:2] != ["docker", "run"]:
            return real_run(command, *args, **kwargs)
        asked.append(command)
        return mod.subprocess.CompletedProcess(command, 0, served, b"")

    monkeypatch.setattr(mod.subprocess, "run", run)
    base, fetched = mod.final_stage(mod.IMAGES["zero"].dockerfile)

    assert fetched == ["ca-certificates-bundle"]

    assert base.startswith("ghcr.io/rocicorp/zero:")
    digest = mod.alpine_package_digest(base, "ca-certificates-bundle")
    assert digest == hashlib.sha256(served).hexdigest()
    assert asked[0][-7:] == ["--entrypoint", "apk", base, "--no-cache", "fetch"] + [
        "--stdout",
        "ca-certificates-bundle",
    ]
    assert asked[0][asked[0].index("--platform") + 1] == "linux/amd64"


@pytest.mark.parametrize(("code", "printed"), [(0, b""), (1, b"\x1f\x8b partial")])
def test_an_unreadable_bundle_stops_the_build(
    monkeypatch, code: int, printed: bytes
) -> None:
    """With no bytes, or bytes from an apk that then failed, the tag cannot cover the
    bundle, so the build stops."""
    mod = _load()
    real_run = mod.subprocess.run

    def run(command, *args, **kwargs):
        """Answer `docker run` with *code*, *printed* and a DNS warning; other commands
        run for real."""
        if command[:2] != ["docker", "run"]:
            return real_run(command, *args, **kwargs)
        said = b"WARNING: fetching https://dl-cdn.alpinelinux.org/...: DNS lookup error"
        return mod.subprocess.CompletedProcess(command, code, printed, said)

    monkeypatch.setattr(mod.subprocess, "run", run)

    with pytest.raises(SystemExit, match="DNS lookup error"):
        mod.alpine_package_digest("ghcr.io/rocicorp/zero:1", "ca-certificates-bundle")


def test_the_bundle_step_installs_only_the_file_its_build_arg_names(
    tmp_path: Path,
) -> None:
    """PR 2111 review: run with a stand-in apk, the Dockerfile's bundle step refuses a
    file whose SHA-256 differs from its build arg and installs one that matches."""
    mod = _load()
    stage = ("\n" + mod.IMAGES["zero"].dockerfile.read_text()).rsplit("\nFROM ", 1)[1]
    lines = iter(stage.splitlines())
    step = [next(line for line in lines if line.startswith("RUN apk fetch "))[4:]]
    while step[-1].endswith("\\"):
        step.append(next(lines))
    tools = tmp_path / "bin"
    tools.mkdir()
    apk = tools / "apk"
    apk.write_text(
        '#!/bin/sh\n[ "$1" = fetch ] && printf "bundle bytes" || echo "$*" >> added\n'
    )
    apk.chmod(0o755)
    arg = mod.digest_arg("ca-certificates-bundle")
    assert f"\nARG {arg}\n" in stage

    def run(served: bytes) -> int:
        """Run the step with its build arg set to the SHA-256 of *served*."""
        env = {
            **os.environ,
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            arg: hashlib.sha256(served).hexdigest(),
        }
        done = subprocess.run(
            ["sh", "-ec", "\n".join(step)], cwd=tmp_path, env=env, capture_output=True
        )
        return done.returncode

    assert run(b"other bytes") != 0
    assert not (tmp_path / "added").exists()
    assert run(b"bundle bytes") == 0
    assert (tmp_path / "added").read_text().split() == [
        "add",
        "--no-cache",
        "./ca-certificates-bundle.apk",
    ]


def _builds_after_refusals(
    monkeypatch, mod, served: list[str], refused: int
) -> tuple[int, list[list[str]]]:
    """Zero's main() status and buildx commands while Alpine serves *served* in turn
    and the first *refused* builds fail as the bundle step does."""
    digests = iter(served)
    monkeypatch.setattr(mod, "alpine_package_digest", lambda *_a: next(digests))
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod, "pushed_reference", lambda _tag: None)
    monkeypatch.setattr(mod, "local_image_id", lambda _tag: None)
    monkeypatch.setattr(mod, "drop_older_local_copies", lambda *_a: None)
    builds: list[list[str]] = []
    push = _pushing_build(mod, "sha256:" + "c" * 64)

    def build(command: list[str]) -> int:
        """Refuse the first *refused* builds as the bundle step does; push the rest."""
        builds.append(command)
        return 1 if len(builds) <= refused else push(command)

    monkeypatch.setattr(mod.subprocess, "call", build)
    status = mod.main(
        ["zero", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--reuse"]
    )
    return status, builds


def test_a_bundle_replaced_mid_build_is_read_again_and_built_once_more(
    tmp_path: Path, monkeypatch
) -> None:
    """PR 2111 review: when the bundle step refuses a file Alpine replaced after the tag
    was named, the script reads it again and builds once with the new hash and tag."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, None)

    status, builds = _builds_after_refusals(monkeypatch, mod, ["a" * 64, "b" * 64], 1)

    arg = mod.digest_arg("ca-certificates-bundle")
    assert status == 0
    assert len(builds) == 2
    assert f"{arg}={'a' * 64}" in builds[0]
    assert f"{arg}={'b' * 64}" in builds[1]
    first, second = (command[command.index("--tag") + 1] for command in builds)
    assert first != second


@pytest.mark.parametrize(
    ("served", "built"), [(["a" * 64, "b" * 64], 2), (["a" * 64, "a" * 64], 1)]
)
def test_a_second_refusal_or_an_unchanged_bundle_builds_no_more(
    tmp_path: Path, monkeypatch, served: list[str], built: int
) -> None:
    """PR 2111 review: one rebuild at most, and only for a bundle that changed; after a
    second refusal, or a failure with the same bundle, main() fails."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, None)

    status, builds = _builds_after_refusals(monkeypatch, mod, served, refused=2)

    assert status != 0
    assert len(builds) == built


def test_a_release_already_tagged_is_reused_without_reading_alpine(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """PR 2081 review: Deploy finds the `sha-` tag Build images pushed and reuses it
    as before, so it needs neither Alpine's index nor another tag write."""
    mod = _load()
    _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(
        mod, "alpine_package_digest", lambda *_a: pytest.fail("read Alpine")
    )
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))
    _registry(monkeypatch, mod, {"r.example/p/ge/zero:sha-abc": "sha256:" + "e" * 64})
    added = _tagging(monkeypatch, mod)

    status = mod.main(
        ["zero", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0 and added == []
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["ref"] == f"r.example/p/ge/zero@sha256:{'e' * 64}"


def test_the_last_stage_names_its_base_and_fetched_packages_past_from_flags(
    tmp_path: Path,
) -> None:
    """PR 2081 review: `FROM --platform=...` still yields the base, and the packages
    come from the last stage's `apk fetch` steps, so no hand list can drift from it."""
    mod = _load()
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM python:3.13 AS node\nRUN apk fetch --no-cache --stdout ignored > i.apk\n"
        "FROM --platform=linux/amd64 alpine:3.23 AS app\n"
        "RUN apk fetch --no-cache --stdout ca-certificates-bundle > c.apk \\\n"
        "    && apk add --no-cache ./c.apk\n"
        "RUN apk fetch --no-cache --stdout musl > m.apk\n"
    )

    base, fetched = mod.final_stage(dockerfile)

    assert (base, fetched) == ("alpine:3.23", ["ca-certificates-bundle", "musl"])


def test_web_image_stages_only_guide_json_files_and_excludes_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web image inputs and Dockerfile carry guide JSON but never docs_seed/media/."""
    mod = _load()
    assert "services/api/src/ge_api/docs_seed.json" in mod._WEB_INPUTS
    assert "services/api/src/ge_api/docs_public.json" in mod._WEB_INPUTS
    docs_inputs = mod._web_docs_inputs()
    assert docs_inputs
    assert all(
        path.startswith("services/api/src/ge_api/docs_seed/")
        and path.endswith(".json")
        and "/media/" not in path
        for path in docs_inputs
    )
    assert "services/api/src/ge_api/docs_seed/quickstart.json" in docs_inputs
    assert "services/api/src/ge_api/docs_seed/billing.json" in docs_inputs
    assert not any("media" in path for path in (*mod._WEB_INPUTS, *docs_inputs))

    dockerfile = (SCRIPTS.parent / "images" / "web" / "Dockerfile").read_text()
    expected_copies = (
        "COPY services/api/src/ge_api/docs_seed.json /repo/services/api/src/ge_api/",
        "COPY services/api/src/ge_api/docs_public.json /repo/services/api/src/ge_api/",
        "COPY services/api/src/ge_api/docs_seed/*.json "
        "/repo/services/api/src/ge_api/docs_seed/",
        "COPY --from=build --chown=node:node "
        "/repo/services/api/src/ge_api/docs_public.json ./services/api/src/ge_api/",
    )
    for line in expected_copies:
        assert line in dockerfile, line

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel in (
        "web/package.json",
        "services/zero/src/schema.ts",
        "packages/ge-cli-core/src/ge_cli_core/sensitive-key-policy.json",
        "packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json",
        "packages/plugins/run-analysis/tests/fixtures/x.json",
        "services/api/src/ge_api/docs_seed.json",
        "services/api/src/ge_api/docs_public.json",
        "services/api/src/ge_api/docs_seed/quickstart.json",
        "services/api/src/ge_api/docs_seed/media/clip.mp4",
        ".nvmrc",
        "images/web/fetch_node.py",
        "images/web/node-releases.json",
        "images/web/reuse-port.cjs",
        "images/web/register.mjs",
    ):
        _commit(repo, rel, "{}\n")
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    context = tmp_path / "web-context"
    context.mkdir()
    mod._stage_web(context)
    assert (context / "services/api/src/ge_api/docs_seed.json").is_file()
    assert (context / "services/api/src/ge_api/docs_public.json").is_file()
    assert (context / "services/api/src/ge_api/docs_seed/quickstart.json").is_file()
    assert not (context / "services/api/src/ge_api/docs_seed/media").exists()
