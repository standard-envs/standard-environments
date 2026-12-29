from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKER = REPO_ROOT / "scripts" / "check_dependency_policy.py"
PLATFORMS = ("linux-x64", "macos-arm64")
# The release-file suffix HashiCorp publishes for each mise platform name.
HASHICORP = {"linux-x64": "linux_amd64", "macos-arm64": "darwin_arm64"}


def _write_valid_repository(root: Path) -> None:
    (root / "pyproject.toml").write_text(
        """[project]
name = "fixture"
version = "0.1.0"
dependencies = ["httpx==0.28.1"]

[tool.uv]
exclude-newer = "1 week"
"""
    )
    web = root / "web"
    web.mkdir()
    (web / "pnpm-workspace.yaml").write_text("minimumReleaseAge: 10080\n")
    (web / "package.json").write_text(
        '{"dependencies":{"react":"19.2.0"},"devDependencies":{},'
        '"packageManager":"pnpm@10.32.1"}\n'
    )


def _run_policy(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), str(root)],
        capture_output=True,
        check=False,
        text=True,
    )


def test_valid_exact_pins_and_seven_day_cooldowns_pass(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "dependency policy ok: exact pins, 7-day cooldowns\n"


def test_generated_next_packages_are_not_dependency_manifests(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    build = tmp_path / "web" / ".next" / "build"
    build.mkdir(parents=True)
    (build / "package.json").write_text('{"name":"generated-output"}\n')

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr


def test_package_manager_itself_must_be_exactly_pinned(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    package = tmp_path / "web" / "package.json"
    package.write_text(package.read_text().replace("pnpm@10.32.1", "pnpm@latest"))

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "web/package.json: packageManager is not exactly pinned" in result.stderr


def test_npm_package_manager_requires_an_exact_version(tmp_path: Path) -> None:
    """Standalone npm services follow the same exact-pin rule as pnpm workspaces."""
    _write_valid_repository(tmp_path)
    service = tmp_path / "services" / "zero"
    service.mkdir(parents=True)
    package = service / "package.json"
    for version, expected in (("10.9.8", 0), ("latest", 1), ("^10.9.8", 1)):
        package.write_text('{"packageManager":"npm@' + version + '"}\n')
        result = _run_policy(tmp_path)
        assert result.returncode == expected, result.stderr
        if expected:
            assert "packageManager is not exactly pinned" in result.stderr


def test_exact_package_manager_can_include_a_sha512_pin(tmp_path: Path) -> None:
    """Accept a full Corepack digest while refusing malformed pins."""
    _write_valid_repository(tmp_path)
    package = tmp_path / "web" / "package.json"
    original = package.read_text()
    for digest, expected in (("a" * 128, 0), ("a" * 127, 1), ("z" * 128, 1)):
        package.write_text(
            original.replace("pnpm@10.32.1", f"pnpm@10.32.1+sha512.{digest}")
        )
        result = _run_policy(tmp_path)
        assert result.returncode == expected, result.stderr


def _bun_root(root: Path, pin: str | None, lock: bool = True) -> None:
    """Add a package beside bun.lock (when *lock*) with no packageManager, and the
    repository's `.bun-version` holding *pin* (absent when None)."""
    tool = root / "scripts" / "tool"
    tool.mkdir(parents=True)
    (tool / "package.json").write_text('{"dependencies":{"eslint":"9.39.5"}}\n')
    (tool / "bunfig.toml").write_text(
        '[install]\nlinker = "isolated"\nminimumReleaseAge = 604800\n'
    )
    if lock:
        (tool / "bun.lock").write_text("{}\n")
    if pin is not None:
        (root / ".bun-version").write_text(pin)


def _fetch_bun_accepts(folder: Path, pin: str) -> bool:
    """Whether images/web/fetch_bun.py, which installs the pin, accepts *pin*."""
    spec = importlib.util.spec_from_file_location(
        "fetch_bun", REPO_ROOT / "images" / "web" / "fetch_bun.py"
    )
    assert spec is not None and spec.loader is not None
    fetch_bun = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fetch_bun)
    pin_file = folder / ".bun-version"
    pin_file.write_bytes(pin.encode())
    try:
        fetch_bun.parse_version(pin_file)
    except SystemExit:
        return False
    return True


@pytest.mark.parametrize(
    "pin",
    ["1.4.5\n", "1.4.5", "1.4.5\r\n", " 1.4.5\n", "1.4.5\n\n", "latest\n", "1.4\n"],
)
def test_a_bun_root_takes_the_pin_the_bun_installer_accepts(
    tmp_path: Path, pin: str
) -> None:
    """A package beside bun.lock needs no packageManager exactly when `.bun-version`
    holds a pin the images' Bun installer would install."""
    _write_valid_repository(tmp_path)
    _bun_root(tmp_path, pin)
    installer = tmp_path / "installer"
    installer.mkdir()

    result = _run_policy(tmp_path)

    assert (result.returncode == 0) is _fetch_bun_accepts(installer, pin), result.stderr
    if result.returncode:
        assert "scripts/tool/package.json: .bun-version" in result.stderr


@pytest.mark.parametrize(("pin", "lock"), [(None, True), ("1.4.5\n", False)])
def test_a_package_without_a_bun_pin_or_lock_still_needs_a_package_manager(
    tmp_path: Path, pin: str | None, lock: bool
) -> None:
    """No `.bun-version`, or no bun.lock beside it, keeps the package refused."""
    _write_valid_repository(tmp_path)
    _bun_root(tmp_path, pin, lock)

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "scripts/tool/package.json" in result.stderr


def test_only_a_tracked_bun_lock_makes_a_bun_root(tmp_path: Path) -> None:
    """In a git tree a bun.lock counts only once git tracks it, as every other file
    the policy reads."""
    _write_valid_repository(tmp_path)
    _bun_root(tmp_path, "1.4.5\n")
    _git_init(tmp_path)
    subprocess.run(
        [
            "git",
            "add",
            ".bun-version",
            "scripts/tool/package.json",
            "scripts/tool/bunfig.toml",
        ],
        cwd=tmp_path,
        check=True,
    )

    untracked = _run_policy(tmp_path)
    subprocess.run(["git", "add", "scripts/tool/bun.lock"], cwd=tmp_path, check=True)
    tracked = _run_policy(tmp_path)

    assert untracked.returncode == 1
    assert "scripts/tool/package.json: packageManager" in untracked.stderr
    assert tracked.returncode == 0, tracked.stderr


@pytest.mark.parametrize(
    ("config", "problem"),
    [
        (None, "bunfig.toml"),
        ('linker = "hoisted"\nminimumReleaseAge = 604800', "linker"),
        ('linker = "isolated"\nminimumReleaseAge = 1209600', "604800"),
    ],
)
def test_each_bun_lock_requires_isolated_seven_day_installs(
    tmp_path: Path, config: str | None, problem: str
) -> None:
    """A compliant tool cannot mask a second lock with a missing or wrong config."""
    _write_valid_repository(tmp_path)
    _bun_root(tmp_path, "1.4.5\n")
    other = tmp_path / "other"
    other.mkdir()
    (other / "bun.lock").write_text("{}\n")
    if config is not None:
        (other / "bunfig.toml").write_text(f"[install]\n{config}\n")

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "other/bunfig.toml" in result.stderr
    assert problem in result.stderr


def test_python_cooldown_cannot_have_a_broad_bypass(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(
        project.read_text() + "exclude-newer-package = { httpx = false }\n"
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        "exclude-newer-package.httpx must be a fixed RFC 3339 cutoff" in result.stderr
    )


def test_existing_young_python_lock_can_use_a_fixed_cutoff(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(
        project.read_text()
        + 'exclude-newer-package = { httpx = "2025-01-01T00:00:00Z" }\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr


def test_python_dependency_must_be_exactly_pinned(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(project.read_text().replace("httpx==0.28.1", "httpx>=0.28.1"))

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "dependency is not exactly pinned: httpx>=0.28.1" in result.stderr


def test_node_dependency_must_be_exactly_pinned(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    package = tmp_path / "web" / "package.json"
    package.write_text(package.read_text().replace('"19.2.0"', '"^19.2.0"'))

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "dependencies.react is not exactly pinned: ^19.2.0" in result.stderr


def test_python_cooldown_must_remain_seven_days(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(project.read_text().replace('"1 week"', '"1 day"'))

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert '[tool.uv] exclude-newer must be "1 week"' in result.stderr


def test_pnpm_cooldown_must_remain_seven_days(tmp_path: Path) -> None:
    _write_valid_repository(tmp_path)
    workspace = tmp_path / "web" / "pnpm-workspace.yaml"
    workspace.write_text("minimumReleaseAge: 1440\n")

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "minimumReleaseAge must be 10080" in result.stderr


def test_lockless_standalone_uv_project_must_have_its_own_cooldown(
    tmp_path: Path,
) -> None:
    _write_valid_repository(tmp_path)
    gateway = tmp_path / "infra" / "gateway"
    gateway.mkdir(parents=True)
    (gateway / "pyproject.toml").write_text(
        """[project]
name = "gateway"
version = "0.1.0"
dependencies = ["httpx==0.28.1"]

[tool.uv]
package = false
"""
    )
    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        'infra/gateway/pyproject.toml: [tool.uv] exclude-newer must be "1 week"'
        in result.stderr
    )


def test_excluded_uv_workspace_project_must_have_its_own_cooldown(
    tmp_path: Path,
) -> None:
    _write_valid_repository(tmp_path)
    root_project = tmp_path / "pyproject.toml"
    root_project.write_text(
        root_project.read_text()
        + '\n[tool.uv.workspace]\nmembers = ["infra/*"]\n'
        + 'exclude = ["infra/gateway"]\n'
    )
    gateway = tmp_path / "infra" / "gateway"
    gateway.mkdir(parents=True)
    (gateway / "pyproject.toml").write_text(
        """[project]
name = "gateway"
version = "0.1.0"
dependencies = ["httpx==0.28.1"]

[tool.uv]
package = false
"""
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        'infra/gateway/pyproject.toml: [tool.uv] exclude-newer must be "1 week"'
        in result.stderr
    )


def test_legacy_uv_development_dependency_must_be_exactly_pinned(
    tmp_path: Path,
) -> None:
    _write_valid_repository(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(project.read_text() + 'dev-dependencies = ["pytest>=9"]\n')

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "dependency is not exactly pinned: pytest>=9" in result.stderr


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)


def test_git_ignored_directories_are_not_policed(tmp_path: Path) -> None:
    """The root checkout holds ignored runtime data (`.ge-data` task bundles,
    a vendored `.harbor`); their manifests are not this repo's dependencies."""
    _write_valid_repository(tmp_path)
    _git_init(tmp_path)
    (tmp_path / ".gitignore").write_text(".ge-data/\n.harbor\n")
    for ignored in (".ge-data/bundles/sha256-1bc8/environment/plane", ".harbor/docs"):
        directory = tmp_path / ignored
        directory.mkdir(parents=True)
        (directory / "package.json").write_text('{"dependencies":{"axios":"^1.8.4"}}\n')
        (directory / "pyproject.toml").write_text(
            '[project]\nname="vendored"\ndependencies=["requests>=2"]\n'
        )

    subprocess.run(["git", "-C", str(tmp_path), "add", "-A", "--", "."], check=True)

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "dependency policy ok" in result.stdout


def test_only_tracked_manifests_are_policed(tmp_path: Path) -> None:
    """Principal, 2026-09-18: "only source code that is committed". A tracked
    manifest is checked; the same file left untracked is not this gate's business."""
    _write_valid_repository(tmp_path)
    _git_init(tmp_path)
    fresh = tmp_path / "packages" / "brand-new"
    fresh.mkdir(parents=True)
    (fresh / "package.json").write_text(
        '{"packageManager":"pnpm@10.0.0","dependencies":{"axios":"^1.8.4"}}\n'
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A", "--", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "rm",
            "-q",
            "--cached",
            "packages/brand-new/package.json",
        ],
        check=True,
    )

    untracked = _run_policy(tmp_path)

    assert untracked.returncode == 0, untracked.stderr

    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "packages/brand-new/package.json"],
        check=True,
    )
    tracked = _run_policy(tmp_path)

    assert tracked.returncode == 1
    assert "packages/brand-new/package.json" in tracked.stderr
    assert "dependencies.axios is not exactly pinned" in tracked.stderr


def _lock(terraform: str, *, platforms: tuple[str, ...] = PLATFORMS) -> str:
    """A mise.lock in the shape `mise lock` writes (header, backend, per-platform
    checksum and url): the Temporal CLI on every platform, Terraform on `platforms`."""
    lines = [
        "# @generated - this file is auto-generated by `mise lock`\n",
        '[[tools."aqua:temporalio/cli"]]\nversion = "1.8.2"\n'
        'backend = "aqua:temporalio/cli"\n',
    ]
    lines += [
        f'[tools."aqua:temporalio/cli"."platforms.{name}"]\n'
        f'checksum = "sha256:{"a" * 64}"\nchecksum_source = "mise-versions"\n'
        f'url = "https://example.test/temporal_cli_{name}.tar.gz"\n'
        f'url_api = "https://api.example.test/assets/{name}"\n'
        for name in PLATFORMS
    ]
    lines.append(
        f'[[tools.terraform]]\nversion = "{terraform}"\n'
        'backend = "aqua:hashicorp/terraform"\n'
    )
    lines += [
        f'[tools.terraform."platforms.{name}"]\nchecksum = "sha256:{"b" * 64}"\n'
        f'url = "https://releases.hashicorp.com/terraform/{terraform}/'
        f'terraform_{terraform}_{HASHICORP[name]}.zip"\n'
        for name in platforms
    ]
    return "\n".join(lines)


def _write_terraform(
    root: Path, *, mise: str | None, required: list[str | None]
) -> None:
    """A mise.toml Terraform pin and one root module per entry, each committing its
    lock file as `terraform init` does; `None` omits the pin or the declaration."""
    (root / "mise.toml").write_text(
        f'[tools]\nterraform = "{mise}"\n' if mise else "[tools]\n"
    )
    if mise:
        (root / "mise.lock").write_text(_lock(mise))
    for index, version in enumerate(required):
        module = root / "infra" / f"stack{index}"
        module.mkdir(parents=True)
        (module / ".terraform.lock.hcl").write_text("# lock\n")
        declaration = f'  required_version = "{version}"\n' if version else ""
        (module / "versions.tf").write_text(f"terraform {{\n{declaration}}}\n")


def test_terraform_required_versions_match_the_mise_pin(tmp_path: Path) -> None:
    """Roots that each require exactly the mise pin pass."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4", "= 1.16.4"])

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr


def test_a_terraform_required_version_off_the_mise_pin_fails(tmp_path: Path) -> None:
    """A root requiring any other version fails, naming the file."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4", "= 1.16.0"])

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        'infra/stack1/versions.tf: required_version "= 1.16.0" must be "= 1.16.4" '
        "(mise.toml's terraform pin)" in result.stderr
    )


def test_terraform_roots_without_a_mise_pin_fail(tmp_path: Path) -> None:
    """Roots with no mise pin fail, so PATH's Terraform cannot stand in for it."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise=None, required=["= 1.16.4"])

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "mise.toml: [tools].terraform must pin the version every root requires" in (
        result.stderr
    )


def test_a_terraform_root_without_required_version_fails(tmp_path: Path) -> None:
    """A root that omits required_version fails, naming its directory."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4", None])

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'infra/stack1: root module must declare required_version = "= 1.16.4"' in (
        result.stderr
    )


def test_a_block_commented_required_version_is_not_a_declaration(
    tmp_path: Path,
) -> None:
    """Terraform ignores a `/* ... */` block, so the policy must too."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=[None])
    (tmp_path / "infra" / "stack0" / "versions.tf").write_text(
        'terraform {\n  /*\n  required_version = "= 1.16.4"\n  */\n}\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'infra/stack0: root module must declare required_version = "= 1.16.4"' in (
        result.stderr
    )


def test_a_child_module_may_keep_its_own_compatibility_floor(tmp_path: Path) -> None:
    """Only roots pick the binary; a reusable module's `>=` floor is not drift."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    child = tmp_path / "infra" / "modules" / "shared"
    child.mkdir(parents=True)
    (child / "versions.tf").write_text(
        'terraform {\n  required_version = ">= 1.5.0"\n}\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr


def test_a_heredoc_line_is_not_a_required_version_declaration(tmp_path: Path) -> None:
    """Only HCL code declares a constraint; heredoc text resembling one does not."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=[None])
    (tmp_path / "infra" / "stack0" / "main.tf").write_text(
        'locals {\n  notes = <<-EOT\n  required_version = "= 1.16.4"\n  EOT\n}\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'infra/stack0: root module must declare required_version = "= 1.16.4"' in (
        result.stderr
    )


def test_a_mise_lock_behind_the_terraform_pin_fails(tmp_path: Path) -> None:
    """`locked = true` refuses a version mise.lock lacks, so a bump must relock."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.5", required=["= 1.16.5"])
    (tmp_path / "mise.lock").write_text('[[tools.terraform]]\nversion = "1.16.4"\n')

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        'mise.lock: terraform is locked at "1.16.4", not mise.toml\'s "1.16.5"; '
        "run `MISE_LOCKED=0 mise lock terraform --platform linux-x64,macos-arm64`"
        in result.stderr
    )


def test_required_version_outside_the_terraform_block_is_not_a_declaration(
    tmp_path: Path,
) -> None:
    """Terraform reads the constraint only from its own block; a local is just data."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=[None])
    (tmp_path / "infra" / "stack0" / "main.tf").write_text(
        'locals {\n  required_version = "= 1.16.4"\n}\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'infra/stack0: root module must declare required_version = "= 1.16.4"' in (
        result.stderr
    )


def test_a_mise_lock_missing_a_platform_for_terraform_fails(tmp_path: Path) -> None:
    """`locked = true` needs a URL for the running platform; every platform the lock
    carries for its other tools must carry Terraform too."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    (tmp_path / "mise.lock").write_text(_lock("1.16.4", platforms=("macos-arm64",)))

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'mise.lock: terraform "1.16.4" has no linux-x64 entry' in result.stderr


def test_a_locked_terraform_platform_without_a_url_fails(tmp_path: Path) -> None:
    """Locked mode installs from the entry's URL; an empty platform table is a gap."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    lock = _lock("1.16.4").replace(
        'url = "https://releases.hashicorp.com/terraform/1.16.4/'
        'terraform_1.16.4_linux_amd64.zip"\n',
        "",
    )
    (tmp_path / "mise.lock").write_text(lock)

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'mise.lock: terraform "1.16.4" has no linux-x64 entry' in result.stderr


def test_a_locked_terraform_url_for_another_version_fails(tmp_path: Path) -> None:
    """A hand-edited lock can bump `version` and leave a platform URL on the old
    release; locked mode would then install the old binary on that platform."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    lock = _lock("1.16.4").replace(
        "terraform/1.16.4/terraform_1.16.4_linux_amd64.zip",
        "terraform/1.16.0/terraform_1.16.0_linux_amd64.zip",
    )
    (tmp_path / "mise.lock").write_text(lock)

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        'mise.lock: terraform "1.16.4" linux-x64 url names 1.16.0, not the pin'
        in result.stderr
    )
    assert "macos-arm64 url" not in result.stderr


def test_a_prerelease_terraform_pin_matches_its_own_urls(tmp_path: Path) -> None:
    """A release-candidate pin's URLs carry its suffix, so they name the pin."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.17.0-rc1", required=["= 1.17.0-rc1"])
    (tmp_path / "mise.lock").write_text(_lock("1.17.0-rc1"))

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr


def test_a_locked_terraform_url_naming_no_version_fails(tmp_path: Path) -> None:
    """Codex PR 613: a URL with no version at all cannot prove it is the pin."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    lock = _lock("1.16.4").replace(
        "terraform/1.16.4/terraform_1.16.4_linux_amd64.zip",
        "terraform/latest/terraform_linux_amd64.zip",
    )
    (tmp_path / "mise.lock").write_text(lock)

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert 'terraform "1.16.4" linux-x64 url names no version, not the pin' in (
        result.stderr
    )


def test_a_hyphenated_prerelease_pin_matches_its_own_urls(tmp_path: Path) -> None:
    """Codex PR 613: a prerelease identifier may itself contain hyphens."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.17.0-rc-1", required=["= 1.17.0-rc-1"])
    (tmp_path / "mise.lock").write_text(_lock("1.17.0-rc-1"))

    result = _run_policy(tmp_path)

    assert result.returncode == 0, result.stderr


def test_a_mise_lock_with_no_platform_entries_fails(tmp_path: Path) -> None:
    """With no platform tables at all, locked mode can install nothing anywhere."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    (tmp_path / "mise.lock").write_text(
        '[[tools.terraform]]\nversion = "1.16.4"\n'
        'backend = "aqua:hashicorp/terraform"\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert "mise.lock: no platform entries; locked mode cannot install terraform" in (
        result.stderr
    )


def test_a_terraform_json_override_is_held_to_the_pin(tmp_path: Path) -> None:
    """Terraform also loads `*.tf.json`, so an override there is a declaration too."""
    _write_valid_repository(tmp_path)
    _write_terraform(tmp_path, mise="1.16.4", required=["= 1.16.4"])
    (tmp_path / "infra" / "stack0" / "override.tf.json").write_text(
        '{"terraform": {"required_version": ">= 1.5.0"}}\n'
    )

    result = _run_policy(tmp_path)

    assert result.returncode == 1
    assert (
        'infra/stack0/override.tf.json: required_version ">= 1.5.0" must be "= 1.16.4"'
        in result.stderr
    )
