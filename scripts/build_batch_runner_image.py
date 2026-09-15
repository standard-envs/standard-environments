"""Build and push the GCP Batch runner image, pinned by digest (ticket 121).

Stages three wheels into the build context -- `harbor` and `harbor-rewardkit`
from the exactly pinned private fork commit, `ge-core` from this checkout --
plus a `requirements.txt` exported from `uv.lock` for everything else. The
Dockerfile installs the requirements, then the wheels with `--no-deps`, so no
version is named twice (the 138.D lesson). Prints the `:main` tag to put in
`GE_GCPBATCH__RUNNER_IMAGE` (a tag, never a digest -- ruling 2026-09-03) and
the pushed digest for the boot-image bake.

    uv run python scripts/build_batch_runner_image.py --registry <host>/<proj>/ge
    uv run python scripts/build_batch_runner_image.py --print
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ge_core.gcp_batch.manifest import manifest_schema_hash
from ge_core.harbor.pin import HarborPin
from ge_core.runner_contract import runner_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
GE_CORE = REPO_ROOT / "packages" / "ge-core"
DOCKERFILE = REPO_ROOT / "images" / "batch-runner" / "Dockerfile"
STAGE_DIR = REPO_ROOT / ".ge-data" / "batch-runner-stage"
DEFAULT_IMAGE_VERSION = "main"
DEFAULT_REPOSITORY = "batch-runner"


class PinMismatch(RuntimeError):
    pass


class DirtyCheckout(RuntimeError):
    pass


def _refuse_if_dirty(*, allow_dirty: bool, repo_root: Path = REPO_ROOT) -> None:
    """233a: an uncommitted tree gets baked in silently otherwise -- the
    `ge.source_commit` label would name a commit the image doesn't match."""
    if allow_dirty:
        return
    status = _git("-C", str(repo_root), "status", "--porcelain")
    if status.strip():
        raise DirtyCheckout(
            "refusing to build from a dirty tree; commit or stash, or pass "
            "--allow-dirty"
        )


def _current_source_commit(repo_root: Path = REPO_ROOT) -> str:
    return _git("-C", str(repo_root), "rev-parse", "HEAD").strip().lower()


def _current_source_branch(repo_root: Path = REPO_ROOT) -> str:
    branch = _git("-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch != "HEAD":
        return branch
    return f"detached@{_current_source_commit(repo_root)[:12]}"


@dataclass(frozen=True)
class BuildInputs:
    harbor_url: str
    harbor_commit: str
    harbor_wheel: str
    rewardkit_wheel: str
    ge_core_wheel: str
    #: 187: baked as OCI labels so a worker can preflight-refuse a stale image.
    manifest_schema: str
    ge_core_version: str
    #: 233a: baked as OCI labels for provenance surfacing (never a refusal).
    source_commit: str
    source_branch: str
    built_at: str
    #: 233c: `runner_contract_digest()` of this checkout, baked alongside them.
    runner_contract: str
    tag: str
    provider: str = "gcpbatch"
    #: Wheels of the workspace members ge-core depends on (`ge-cloud-run-identity`
    #: since #357): pip cannot install `-e ./packages/...` inside the build.
    workspace_wheels: tuple[str, ...] = ()

    def build_args(self) -> dict[str, str]:
        return {
            "HARBOR_WHEEL": self.harbor_wheel,
            "REWARDKIT_WHEEL": self.rewardkit_wheel,
            "GE_CORE_WHEEL": self.ge_core_wheel,
            "GE_WORKSPACE_WHEELS": " ".join(self.workspace_wheels),
            "HARBOR_COMMIT": self.harbor_commit,
            "GE_MANIFEST_SCHEMA": self.manifest_schema,
            "GE_CORE_VERSION": self.ge_core_version,
            "GE_SOURCE_COMMIT": self.source_commit,
            "GE_SOURCE_BRANCH": self.source_branch,
            "GE_BUILT_AT": self.built_at,
            "GE_RUNNER_CONTRACT": self.runner_contract,
        }

    def docker_command(
        self, *, push: bool, context: Path, metadata_file: Path | None = None
    ) -> list[str]:
        command = [
            "docker",
            "buildx",
            "build",
            "--platform",
            "linux/amd64",
            "-t",
            self.tag,
            "-f",
            str(DOCKERFILE),
        ]
        for name, value in self.build_args().items():
            command += ["--build-arg", f"{name}={value}"]
        command += ["--target", self.provider]
        if push and metadata_file is not None:
            command += ["--metadata-file", str(metadata_file)]
        command.append("--push" if push else "--load")
        command.append(str(context))
        return command


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def declared_harbor_spec() -> str:
    import tomllib

    data = tomllib.loads((GE_CORE / "pyproject.toml").read_text())
    for spec in data["project"]["dependencies"]:
        if spec.split("@", 1)[0].split("[", 1)[0].strip() == "harbor":
            return spec
    raise PinMismatch("ge-core declares no harbor dependency")


def ge_core_version() -> str:
    import tomllib

    data = tomllib.loads((GE_CORE / "pyproject.toml").read_text())
    return str(data["project"]["version"])


#: What ge-core needs at runtime, from `uv.lock`; harbor and rewardkit travel as
#: wheels from the pinned fork commit, so they are never named here.
REQUIREMENTS_EXPORT_ARGS: tuple[str, ...] = (
    "export",
    "--frozen",
    "--no-hashes",
    "--no-dev",
    "--package",
    "ge-core",
    "--no-emit-package",
    "harbor",
    "--no-emit-package",
    "harbor-rewardkit",
)


def _uv_export(*extra: str) -> str:
    return subprocess.run(
        ["uv", *REQUIREMENTS_EXPORT_ARGS, *extra],
        cwd=REPO_ROOT,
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
            raise PinMismatch(f"unexpected editable requirement: {line!r}")
        members.append(path[2:])
    return members


def export_workspace_members() -> list[str]:
    """Workspace members ge-core depends on, other than ge-core itself."""
    return workspace_members(_uv_export("--no-emit-project"))


def export_requirements() -> str:
    """`requirements.txt` for the image: every workspace member left out, since
    each one is staged as a wheel and installed with `--no-deps`."""
    return _uv_export("--no-emit-workspace")


def _wheel_key(project_dir: Path) -> str:
    import re
    import tomllib

    name = tomllib.loads((project_dir / "pyproject.toml").read_text())["project"][
        "name"
    ]
    return re.sub(r"[-_.]+", "_", str(name)).lower()


def stage(stage_dir: Path = STAGE_DIR, *, allow_dirty: bool = False) -> BuildInputs:
    _refuse_if_dirty(allow_dirty=allow_dirty)
    pin = HarborPin.parse(declared_harbor_spec(), distribution="harbor")
    if pin.kind != "git" or pin.commit is None or pin.url is None:
        raise PinMismatch(f"harbor is pinned as {pin.identity}, not a fork commit")
    if shutil.which("git") is None or shutil.which("uv") is None:
        raise PinMismatch("git and uv must be on PATH")
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True)

    with tempfile.TemporaryDirectory(prefix="ge-harbor-") as scratch:
        checkout = Path(scratch) / "fork"
        _git(
            "clone",
            "--quiet",
            "--no-checkout",
            "--filter=blob:none",
            pin.url,
            str(checkout),
        )
        _git(
            "-C",
            str(checkout),
            "fetch",
            "--quiet",
            "--depth",
            "1",
            "origin",
            pin.commit,
        )
        _git("-C", str(checkout), "checkout", "--quiet", pin.commit)
        head = _git("-C", str(checkout), "rev-parse", "HEAD").strip().lower()
        if head != pin.commit:
            raise PinMismatch(f"{pin.url} resolved to {head}, not {pin.commit}")
        for source in (checkout, checkout / "packages" / "rewardkit"):
            subprocess.run(
                ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage_dir)],
                cwd=source,
                check=True,
            )
    members = export_workspace_members()
    for project in (GE_CORE, *(REPO_ROOT / rel for rel in members)):
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage_dir)],
            cwd=project,
            check=True,
        )
    (stage_dir / "requirements.txt").write_text(export_requirements())

    wheels = {w.name.split("-", 1)[0]: w.name for w in stage_dir.glob("*.whl")}
    try:
        workspace_wheels = tuple(
            wheels[_wheel_key(REPO_ROOT / rel)] for rel in sorted(members)
        )
        return BuildInputs(
            harbor_url=pin.url,
            harbor_commit=pin.commit,
            harbor_wheel=wheels["harbor"],
            rewardkit_wheel=wheels["harbor_rewardkit"],
            ge_core_wheel=wheels["ge_core"],
            manifest_schema=manifest_schema_hash(),
            ge_core_version=ge_core_version(),
            source_commit=_current_source_commit(),
            source_branch=_current_source_branch(),
            built_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            runner_contract=runner_contract_digest(REPO_ROOT),
            tag="",
            workspace_wheels=workspace_wheels,
        )
    except KeyError as exc:
        raise PinMismatch(f"staged wheels {sorted(wheels)} lack {exc}") from exc


def digest_from_metadata(path: Path | None, tag: str) -> str | None:
    """The digest this build pushed, read from buildx's own metadata -- immutable,
    unlike re-inspecting the mutable tag afterwards (CodeRabbit, PR 229)."""
    if path is None:
        return None
    try:
        digest = json.loads(path.read_text())["containerimage.digest"]
    except (OSError, ValueError, KeyError):
        return None
    return f"{tag.rsplit(':', 1)[0]}@{digest}"


def pushed_digest(tag: str) -> str:
    out = subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            "--format",
            "{{json .Manifest}}",
            tag,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    digest = json.loads(out)["digest"]
    repository = tag.rsplit(":", 1)[0]
    return f"{repository}@{digest}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=None, help="<host>/<project>/<repo>")
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY)
    parser.add_argument("--image-version", default=DEFAULT_IMAGE_VERSION)
    parser.add_argument("--print", dest="print_only", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument(
        "--provider",
        choices=["gcpbatch", "awsbatch", "catalogsync"],
        default="gcpbatch",
    )
    parser.add_argument(
        "--allow-dirty", action="store_true", help="skip the 233a clean-tree check"
    )
    args = parser.parse_args(argv)

    prefix = f"{args.registry}/" if args.registry else ""
    tag = f"{prefix}{args.repository}:{args.image_version}"
    if args.print_only:
        print(json.dumps({"tag": tag, "dockerfile": str(DOCKERFILE)}, indent=2))
        return 0
    inputs = stage(allow_dirty=args.allow_dirty)
    inputs = BuildInputs(**{**inputs.__dict__, "tag": tag, "provider": args.provider})
    # The context holds only the stage: a symlinked `.ge-data` (worktree stacks)
    # cannot be followed by Docker, and the repo's blobs must never be sent.
    push = not args.no_push
    with tempfile.TemporaryDirectory(prefix="batch-runner-ctx-") as tmp:
        context = Path(tmp)
        shutil.copytree(STAGE_DIR, context / ".ge-data" / "batch-runner-stage")
        metadata_file = context / "buildx-metadata.json" if push else None
        command = inputs.docker_command(
            push=push, context=context, metadata_file=metadata_file
        )
        print(shlex.join(command), flush=True)
        status = subprocess.call(command)
        pushed_ref = digest_from_metadata(metadata_file, tag) if status == 0 else None
    if status != 0:
        return status
    if not push:
        print(f"loaded {tag} into the local Docker store (not pushed)")
        return 0
    if args.provider == "gcpbatch":
        print(f"GE_GCPBATCH__RUNNER_IMAGE={tag}")
    print(f"pushed {pushed_ref or pushed_digest(tag)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
