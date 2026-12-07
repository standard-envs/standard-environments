"""Build and push the batch runner image, pinned by digest (ticket 121).

Stages the toolchain into the build context: `harbor` and `harbor-rewardkit`
wheels from the exactly pinned private fork commit with their wheel manifest,
a `requirements.txt` exported from `uv.lock` for ge-core's dependencies, and the
bootstrap. The runner targets carry no ge-core: each job ships its own
(`ge_core.runner_code`).
Only `catalogsync`, a Cloud Run Job, also stages ge-core wheels from this
checkout. The Dockerfile installs the requirements, then the wheels with
`--no-deps`, so no version is named twice (the 138.D lesson). Prints the `:main`
tag to put in `GE_GCPBATCH__RUNNER_IMAGE` (a tag, never a digest -- ruling
2026-09-03) and the pushed digest for the boot-image bake.

    uv run python scripts/build_batch_runner_image.py --registry <host>/<proj>/ge
    uv run python scripts/build_batch_runner_image.py --print
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ge_core import runner_bootstrap
from ge_core.harbor.pin import HarborPin, write_wheel_manifest
from ge_core.runner_code import (
    build_wheels,
    export_requirements,
    requirements_digest,
    uv_export,
    workspace_members,
)
from ge_core.runner_contract import bootstrap_ingredient, recipe_ingredient

REPO_ROOT = Path(__file__).resolve().parents[1]
GE_CORE = REPO_ROOT / "packages" / "ge-core"
DOCKERFILE = REPO_ROOT / "images" / "batch-runner" / "Dockerfile"
STAGE_DIR = REPO_ROOT / ".ge-data" / "batch-runner-stage"
#: Only this target bakes ge-core; the runner targets install it per job.
CODE_PROVIDERS = frozenset({"catalogsync"})
DEFAULT_IMAGE_VERSION = "main"
#: Where each provider's build is published; a provider never lands on another's name.
PROVIDER_REPOSITORIES = {
    "gcpbatch": "batch-runner",
    "catalogsync": "catalog-sync",
}
DEFAULT_REPOSITORY = PROVIDER_REPOSITORIES["gcpbatch"]
#: Pinned `bespokelabs-sandbox` commit (2026-10-21, Apache-2.0) for `ge-docker`.
BESPOKELABS_SANDBOX_URL = "https://github.com/bespokelabsai/sandbox-router.git"
BESPOKELABS_SANDBOX_COMMIT = "a96416dd5b86bcb5245faafe5253bc2efd53b9fd"
#: Pinned upstream `multi-agent-harness` checkout (`harness/` subdir, 2026-11-18).
MULTI_AGENT_HARNESS_URL = (
    "https://github.com/bespokelabsai/multi-agent-coordination-bench.git"
)
MULTI_AGENT_HARNESS_COMMIT = "dbec43ff757c86c17077e61b37c7f584c880bdee"
MULTI_AGENT_HARNESS_SUBDIR = "harness"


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
    #: The contract ingredients (`ge_core.runner_contract`), baked as OCI labels.
    requirements: str
    bootstrap: str
    #: 233a: baked as OCI labels for provenance surfacing (never a refusal).
    source_commit: str
    source_branch: str
    built_at: str
    tag: str
    recipe: str = ""
    provider: str = "gcpbatch"
    #: Set only for `CODE_PROVIDERS`: ge-core and the workspace members it
    #: depends on, since pip cannot install `-e ./packages/...` in the build.
    ge_core_wheel: str = ""
    workspace_wheels: tuple[str, ...] = ()
    bespokelabs_sandbox_wheel: str = ""
    bespokelabs_sandbox_commit: str = BESPOKELABS_SANDBOX_COMMIT
    multi_agent_harness_commit: str = MULTI_AGENT_HARNESS_COMMIT

    def build_args(self) -> dict[str, str]:
        args = {
            "HARBOR_WHEEL": self.harbor_wheel,
            "REWARDKIT_WHEEL": self.rewardkit_wheel,
            "BESPOKELABS_SANDBOX_WHEEL": self.bespokelabs_sandbox_wheel,
            "HARBOR_COMMIT": self.harbor_commit,
            "BESPOKELABS_SANDBOX_COMMIT": self.bespokelabs_sandbox_commit,
            "MULTI_AGENT_HARNESS_COMMIT": self.multi_agent_harness_commit,
            "GE_REQUIREMENTS": self.requirements,
            "GE_BOOTSTRAP": self.bootstrap,
            "GE_RECIPE": self.recipe,
            "GE_SOURCE_COMMIT": self.source_commit,
            "GE_SOURCE_BRANCH": self.source_branch,
            "GE_BUILT_AT": self.built_at,
        }
        if self.ge_core_wheel:
            args["GE_CORE_WHEEL"] = self.ge_core_wheel
            args["GE_WORKSPACE_WHEELS"] = " ".join(self.workspace_wheels)
        return args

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


def harbor_fork_pin() -> HarborPin:
    pin = HarborPin.parse(declared_harbor_spec(), distribution="harbor")
    if pin.kind != "git" or pin.commit is None or pin.url is None:
        raise PinMismatch(f"harbor is pinned as {pin.identity}, not a fork commit")
    if shutil.which("git") is None or shutil.which("uv") is None:
        raise PinMismatch("git and uv must be on PATH")
    return pin


def stage_harbor_wheels(pin: HarborPin, out_dir: Path) -> None:
    """Build `harbor` and `harbor-rewardkit` wheels from the pinned fork commit
    into `out_dir`, recording exactly those wheels in its Harbor wheel manifest."""
    assert pin.url is not None and pin.commit is not None
    with tempfile.TemporaryDirectory(prefix="ge-harbor-") as scratch:
        checkout = Path(scratch) / "fork"
        built = Path(scratch) / "wheels"
        built.mkdir()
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
        staged = [
            Path(shutil.move(wheel, out_dir / wheel.name))
            for wheel in build_harbor_wheels(checkout, built)
        ]
        write_wheel_manifest(pin, staged, out_dir)


def build_harbor_wheels(checkout: Path, out_dir: Path) -> list[Path]:
    """Build the `harbor` and `harbor-rewardkit` wheels from a fork checkout into
    `out_dir`, offline when a managed build names its backend wheelhouse."""
    backend_wheels = os.environ.get("GE_RUNNER_BUILD_BACKENDS")
    build_options = (
        ["--offline", "--no-index", "--find-links", backend_wheels]
        if backend_wheels
        else []
    )
    for source in (checkout, checkout / "packages" / "rewardkit"):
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
            cwd=source,
            check=True,
        )
    return sorted(out_dir.glob("*.whl"))


def _checkout_pinned_commit(url: str, commit: str, checkout: Path) -> None:
    _git(
        "clone",
        "--quiet",
        "--no-checkout",
        "--filter=blob:none",
        url,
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
        commit,
    )
    _git("-C", str(checkout), "checkout", "--quiet", commit)
    head = _git("-C", str(checkout), "rev-parse", "HEAD").strip().lower()
    if head != commit:
        raise PinMismatch(f"{url} resolved to {head}, not {commit}")


def stage_bespokelabs_sandbox_wheel(out_dir: Path) -> Path:
    """Build the pinned `bespokelabs-sandbox` wheel into `out_dir`."""
    backend_wheels = os.environ.get("GE_RUNNER_BUILD_BACKENDS")
    build_options = (
        ["--offline", "--no-index", "--find-links", backend_wheels]
        if backend_wheels
        else []
    )
    with tempfile.TemporaryDirectory(prefix="ge-bespokelabs-") as scratch:
        checkout = Path(scratch) / "sandbox-router"
        built = Path(scratch) / "wheels"
        built.mkdir()
        _checkout_pinned_commit(
            BESPOKELABS_SANDBOX_URL, BESPOKELABS_SANDBOX_COMMIT, checkout
        )
        subprocess.run(
            [
                "uv",
                "build",
                *build_options,
                "--quiet",
                "--wheel",
                "--out-dir",
                str(built),
            ],
            cwd=checkout,
            check=True,
        )
        wheels = sorted(built.glob("bespokelabs_sandbox-*.whl"))
        if len(wheels) != 1:
            names = [w.name for w in wheels]
            raise PinMismatch(f"expected one bespokelabs_sandbox wheel, built {names}")
        return Path(shutil.move(wheels[0], out_dir / wheels[0].name))


def stage_multi_agent_harness_source(out_dir: Path) -> Path:
    """Stage the pinned `multi-agent-harness` checkout tree for editable `.pth` import
    and `hubruntime.build_wheel()`."""
    dest = out_dir / "multi-agent-harness"
    with tempfile.TemporaryDirectory(prefix="ge-mah-") as scratch:
        checkout = Path(scratch) / "mac-bench"
        _checkout_pinned_commit(
            MULTI_AGENT_HARNESS_URL, MULTI_AGENT_HARNESS_COMMIT, checkout
        )
        src_dir = checkout / MULTI_AGENT_HARNESS_SUBDIR
        if (
            not (src_dir / "pyproject.toml").is_file()
            or not (src_dir / "src" / "multi_agent_harness").is_dir()
        ):
            raise PinMismatch(
                "pinned multi-agent-harness checkout lacks "
                f"{MULTI_AGENT_HARNESS_SUBDIR}/"
            )
        shutil.copytree(src_dir, dest)
    return dest


def stage(
    stage_dir: Path = STAGE_DIR,
    *,
    provider: str = "gcpbatch",
    allow_dirty: bool = False,
) -> BuildInputs:
    _refuse_if_dirty(allow_dirty=allow_dirty)
    pin = harbor_fork_pin()
    assert pin.url is not None and pin.commit is not None  # harbor_fork_pin checked
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    toolchain = stage_dir / "toolchain"
    toolchain.mkdir(parents=True)
    stage_harbor_wheels(pin, toolchain)
    sandbox_wheel = stage_bespokelabs_sandbox_wheel(toolchain)
    stage_multi_agent_harness_source(toolchain)
    requirements = export_requirements(REPO_ROOT)
    (toolchain / "requirements.txt").write_text(requirements)
    shutil.copy2(runner_bootstrap.__file__, toolchain / "runner_bootstrap.py")

    wheels = {w.name.split("-", 1)[0]: w.name for w in toolchain.glob("*.whl")}
    code: dict[str, str] = {}
    if provider in CODE_PROVIDERS:
        code_dir = stage_dir / "code"
        code_dir.mkdir()
        code = {
            w.filename.split("-", 1)[0]: w.filename
            for w in build_wheels(REPO_ROOT, code_dir)
        }
    try:
        members = workspace_members(uv_export(REPO_ROOT, "--no-emit-project"))
        return BuildInputs(
            harbor_url=pin.url,
            harbor_commit=pin.commit,
            harbor_wheel=wheels["harbor"],
            rewardkit_wheel=wheels["harbor_rewardkit"],
            bespokelabs_sandbox_wheel=sandbox_wheel.name,
            requirements=requirements_digest(requirements),
            bootstrap=bootstrap_ingredient(),
            recipe=recipe_ingredient(),
            source_commit=_current_source_commit(),
            source_branch=_current_source_branch(),
            built_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            tag="",
            provider=provider,
            ge_core_wheel=code["ge_core"] if code else "",
            workspace_wheels=tuple(
                code[_wheel_key(REPO_ROOT / rel)] for rel in sorted(members)
            )
            if code
            else (),
        )
    except KeyError as exc:
        raise PinMismatch(f"staged wheels {sorted(wheels | code)} lack {exc}") from exc


def _wheel_key(project_dir: Path) -> str:
    import re
    import tomllib

    name = tomllib.loads((project_dir / "pyproject.toml").read_text())["project"][
        "name"
    ]
    return re.sub(r"[-_.]+", "_", str(name)).lower()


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
    parser.add_argument(
        "--repository", default=None, help="default: the provider's own repository"
    )
    parser.add_argument("--image-version", default=DEFAULT_IMAGE_VERSION)
    parser.add_argument("--print", dest="print_only", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument(
        "--provider",
        choices=sorted(PROVIDER_REPOSITORIES),
        default="gcpbatch",
    )
    parser.add_argument(
        "--allow-dirty", action="store_true", help="skip the 233a clean-tree check"
    )
    args = parser.parse_args(argv)

    prefix = f"{args.registry}/" if args.registry else ""
    repository = args.repository or PROVIDER_REPOSITORIES[args.provider]
    tag = f"{prefix}{repository}:{args.image_version}"
    if args.print_only:
        print(json.dumps({"tag": tag, "dockerfile": str(DOCKERFILE)}, indent=2))
        return 0
    inputs = stage(provider=args.provider, allow_dirty=args.allow_dirty)
    inputs = BuildInputs(**{**inputs.__dict__, "tag": tag})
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
