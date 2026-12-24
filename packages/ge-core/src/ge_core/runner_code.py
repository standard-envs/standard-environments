"""The code a batch VM runs is this process's own ge-core: built once per process,
stored in the lane's CAS, and installed by `runner_bootstrap` at phase start."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ge_core.config import get_settings
from ge_core.ports.storage import ObjectStorage
from ge_core.runner_bootstrap import CODE_STORE_ENV, CODE_WHEELS_ENV
from ge_core.runner_contract import repo_root

#: ge-core's runtime closure from `uv.lock`; Harbor travels as the image's wheels.
REQUIREMENTS_EXPORT_ARGS: tuple[str, ...] = (
    "export",
    "--frozen",
    "--no-dev",
    "--package",
    "ge-core",
    "--no-emit-package",
    "harbor",
    "--no-emit-package",
    "harbor-rewardkit",
)


#: The package that runs a team inside its task; a release that carries it runs teams.
TEAM_WHEEL = "team_harness"


class CodeBundleUnavailable(RuntimeError):
    """This process cannot build the wheels a batch VM would install."""


@dataclass(frozen=True, slots=True)
class CodeWheel:
    filename: str
    digest: str
    path: Path


def uv_export(root: Path, *extra: str, hashes: bool = False) -> str:
    """Export frozen dependencies; editable workspace builds omit hashes."""
    return subprocess.run(
        ["uv", *REQUIREMENTS_EXPORT_ARGS, *([] if hashes else ["--no-hashes"]), *extra],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def workspace_members(export_text: str) -> list[str]:
    """Repo-relative paths of the editable (`-e ./...`) members in an export."""
    members: list[str] = []
    for raw in export_text.splitlines():
        line = raw.strip()
        if not line.startswith("-e "):
            continue
        path = line[3:].strip()
        if not path.startswith("./"):
            raise CodeBundleUnavailable(f"unexpected editable requirement: {line!r}")
        members.append(path[2:])
    return members


def export_requirements(root: Path, *, extras: tuple[str, ...] = ()) -> str:
    """The image's `requirements.txt`, workspace members left out, with *extras*."""
    # The shared export arguments omit both separately staged Harbor packages;
    # their VCS requirements cannot reach the hashed dependency install.
    extra_args = tuple(arg for extra in extras for arg in ("--extra", extra))
    return uv_export(root, "--no-emit-workspace", *extra_args, hashes=True)


def requirements_digest(export_text: str) -> str:
    """Bind each logical requirement and marker to its permitted artifact hashes."""
    pins: list[str] = []
    fragments: list[str] = []
    for raw in export_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        continued = line.endswith("\\")
        fragments.append(line[:-1].rstrip() if continued else line)
        if continued:
            continue
        logical = " ".join(fragments)
        hashes = sorted(re.findall(r"(?:^|\s)--hash=(\S+)", logical))
        requirement = re.sub(r"(?:^|\s)--hash=\S+", "", logical).strip()
        pins.append(" ".join([requirement, *("--hash=" + value for value in hashes)]))
        fragments.clear()
    if fragments:
        raise CodeBundleUnavailable("unterminated requirement continuation")
    return hashlib.sha256("\n".join(sorted(pins)).encode()).hexdigest()[:16]


def execution_members(root: Path) -> tuple[str, ...]:
    """Repo-relative paths of ge-core and the workspace members it depends on."""
    return (
        "packages/ge-core",
        *sorted(workspace_members(uv_export(root, "--no-emit-project"))),
    )


def _wheels_in(directory: Path) -> tuple[CodeWheel, ...]:
    """Every wheel file in *directory*, by name, with its digest."""
    return tuple(
        CodeWheel(
            filename=path.name,
            digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            path=path,
        )
        for path in sorted(directory.glob("*.whl"))
    )


def build_wheels(root: Path, out_dir: Path) -> tuple[CodeWheel, ...]:
    """ge-core plus the workspace members it depends on, built from `root`."""
    backend_wheels = os.environ.get("GE_RUNNER_BUILD_BACKENDS")
    build_options = (
        ["--offline", "--no-index", "--find-links", backend_wheels]
        if backend_wheels
        else []
    )
    for project in execution_members(root):
        subprocess.run(
            [
                "uv",
                "build",
                *build_options,
                "--quiet",
                "--wheel",
                "--out-dir",
                str(out_dir),
            ],
            cwd=root / project,
            check=True,
        )
    return _wheels_in(out_dir)


#: Filename and digest of every wheel in a prebuilt directory.
MANIFEST_NAME = "manifest.json"


def write_manifest(wheels: tuple[CodeWheel, ...] | list[CodeWheel], out: Path) -> None:
    rows = [{"filename": w.filename, "digest": w.digest} for w in wheels]
    (out / MANIFEST_NAME).write_text(json.dumps({"wheels": rows}, indent=2) + "\n")


def read_manifest(directory: Path) -> tuple[CodeWheel, ...]:
    """The wheels a deployed image carries, each checked against its digest."""
    try:
        rows = json.loads((directory / MANIFEST_NAME).read_text())["wheels"]
        if not isinstance(rows, list) or not all(
            isinstance(row, dict)
            and isinstance(row.get("filename"), str)
            and isinstance(row.get("digest"), str)
            for row in rows
        ):
            raise ValueError("wheels must be a list of {filename, digest} strings")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CodeBundleUnavailable(
            f"GE_RUNNER__CODE_WHEELS_DIR={directory} has no readable manifest: {exc}"
        ) from exc
    wheels = []
    for row in rows:
        path = directory / Path(row["filename"]).name
        try:
            actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise CodeBundleUnavailable(f"prebuilt wheel {path.name}: {exc}") from exc
        if actual != row["digest"]:
            raise CodeBundleUnavailable(
                f"prebuilt wheel {path.name} does not match its manifest digest"
            )
        wheels.append(CodeWheel(filename=path.name, digest=actual, path=path))
    return tuple(wheels)


def add_wheels(source: Path, directory: Path) -> None:
    """Copy *source*'s wheels into a prebuilt *directory* and list them in its
    manifest, so every VM installs them; the image build runs it."""
    read_manifest(directory)  # Refuses a changed wheel before the list is rewritten.
    for wheel in _wheels_in(source):
        shutil.copy(wheel.path, directory)
    write_manifest(_wheels_in(directory), directory)


@lru_cache(maxsize=1)
def process_wheels() -> tuple[CodeWheel, ...]:
    prebuilt = get_settings().runner.code_wheels_dir
    if prebuilt is not None:
        return read_manifest(prebuilt)
    root = repo_root()
    if root is None:
        raise CodeBundleUnavailable(
            "this worker is not running from a checkout, so it cannot ship its code"
        )
    out_dir = Path(tempfile.mkdtemp(prefix="ge-runner-code-"))
    try:
        wheels = build_wheels(root, out_dir)
    except BaseException as exc:
        shutil.rmtree(out_dir, ignore_errors=True)
        if isinstance(exc, (OSError, subprocess.CalledProcessError)):
            raise CodeBundleUnavailable(
                f"building this worker's wheels failed: {exc}"
            ) from exc
        raise
    # Every later ship reads these paths, so they live exactly as long as the process.
    atexit.register(shutil.rmtree, out_dir, ignore_errors=True)
    return wheels


def _names_package(wheels: tuple[CodeWheel, ...], package: str) -> bool:
    """Whether one of *wheels* is *package*'s."""
    return any(wheel.filename.startswith(f"{package}-") for wheel in wheels)


def release_runs_teams() -> bool:
    """Whether this release was built with the team package; a checkout never is, and
    an image whose wheels cannot be read runs nothing."""
    if get_settings().runner.code_wheels_dir is None:
        return False
    # Review finding shown invalid (PR 4594: no shipped image has the wheel): by design.
    # Team runs stay off until a release is built with it (ADR-0095).
    try:
        return _names_package(process_wheels(), TEAM_WHEEL)
    except CodeBundleUnavailable:
        return False


class RunnerCode:
    """Ships this process's wheels to one lane store and names them for the VM."""

    def __init__(
        self, wheels: Callable[[], tuple[CodeWheel, ...]] = process_wheels
    ) -> None:
        self._wheels = wheels
        self._shipped: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()

    async def carries(self, package: str) -> bool:
        """Whether the VM of a job from this release gets *package*'s wheel."""
        wheels = await asyncio.to_thread(self._wheels)
        return _names_package(wheels, package)

    async def env(self, storage: ObjectStorage, store_url: str) -> dict[str, str]:
        async with self._lock:
            wheels = await asyncio.to_thread(self._wheels)
            for wheel in wheels:
                key = (store_url, wheel.digest)
                if key in self._shipped:
                    continue
                if not await storage.exists(wheel.digest):
                    await storage.put_file(wheel.path, expected_digest=wheel.digest)
                self._shipped.add(key)
        return {
            CODE_STORE_ENV: store_url,
            CODE_WHEELS_ENV: " ".join(f"{w.filename}={w.digest}" for w in wheels),
        }
