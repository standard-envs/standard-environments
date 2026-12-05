"""Build the inference-only gateway image from the reviewed lockfile."""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO_ROOT / "images" / "gateway-runtime" / "Dockerfile"
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
#: The image's own build files; the packages it installs come from the lockfile export.
IMAGE_DIR = "images/gateway-runtime"
#: The workspace packages the image installs as wheels, by path from the repo root.
# Review finding declined: the Dockerfile takes one build arg per wheel, so a third
# package needs a Dockerfile edit whatever derives this list, and fails the pip install
# until then, as before this list existed.
WHEEL_PACKAGES = ("services/gateway-runtime", "packages/ge-cloud-run-identity")


def _git(*args: str) -> str:
    """Run git and return its stripped stdout."""
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _require_clean_checkout(allow_dirty: bool, push: bool) -> None:
    """Refuse a dirty checkout unless `--allow-dirty` keeps it local (`--no-push`):
    the tag and `GE_SOURCE_COMMIT` label would name a commit it was not built from."""
    if not _git("-C", str(REPO_ROOT), "status", "--porcelain"):
        return
    if not allow_dirty:
        raise SystemExit(
            "refusing to build from a dirty checkout; commit first or pass "
            "--allow-dirty with --no-push"
        )
    if push:
        raise SystemExit("a dirty build stays local: pass --no-push with --allow-dirty")


def _export(*flags: str) -> str:
    """`uv export` of the facade's locked, non-dev requirements, with extra *flags*."""
    return subprocess.run(
        [
            "uv",
            "export",
            "--locked",
            "--package",
            "ge-gateway-runtime",
            "--no-dev",
            *flags,
            "--no-hashes",
            "--no-header",
            "--no-annotate",
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _requirements() -> str:
    """The facade's third-party requirements, exported from the reviewed lockfile."""
    return _export(
        "--no-emit-package",
        "ge-gateway-runtime",
        "--no-emit-package",
        "ge-cloud-run-identity",
    )


def workspace_sources(export: str) -> list[str]:
    """The `src` and `pyproject.toml` of each workspace package an export installs."""
    packages = [
        line[len("-e ./") :] for line in export.splitlines() if line.startswith("-e ./")
    ]
    return [
        f"{package}/{part}"
        for package in packages
        for part in ("src", "pyproject.toml")
    ]


def _snapshot(export: str, working_tree: bool = False) -> dict[str, bytes]:
    """The files the image is built from, read once so a build and its digest agree:
    the tracked ones, or with *working_tree* the tree as it is (new in, deleted out)."""
    sources = [*workspace_sources(export), IMAGE_DIR]
    # Review 2026-11-10: `ls-files` quotes unusual names, but these paths hold none,
    # and a tracked file deleted locally makes the pin test fail, as it should.
    flags = ["--cached", "--others", "--exclude-standard"] if working_tree else []
    names = _git("-C", str(REPO_ROOT), "ls-files", *flags, "--", *sources).splitlines()
    kept = [n for n in sorted(names) if not working_tree or (REPO_ROOT / n).exists()]
    return {name: (REPO_ROOT / name).read_bytes() for name in kept}


def _digest(files: dict[str, bytes], requirements: str) -> str:
    """SHA-256 of *files* and the exported *requirements*."""
    digest = hashlib.sha256()
    for path, content in files.items():
        digest.update(path.encode() + b"\0" + content + b"\0")
    digest.update(requirements.encode())
    return digest.hexdigest()


def source_digest() -> str:
    """SHA-256 of every tracked file the image is built from, plus its requirements;
    `infra/litellm/gcp/variables.tf` records it beside the pinned image."""
    return _digest(_snapshot(_export()), _requirements())


def _stage(context: Path, source: Path, requirements: str) -> tuple[str, str]:
    """Build both wheels from the snapshot in *source*, and stage them and the
    requirements in *context*; return the wheel names."""
    stage = context / "stage"
    stage.mkdir()
    for package in WHEEL_PACKAGES:
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
            cwd=source / package,
            check=True,
        )
    (stage / "requirements.txt").write_text(requirements)
    wheels = list(stage.glob("ge_gateway_runtime-*.whl"))
    if len(wheels) != 1:
        raise SystemExit("expected exactly one ge-gateway-runtime wheel")
    identity_wheels = list(stage.glob("ge_cloud_run_identity-*.whl"))
    if len(identity_wheels) != 1:
        raise SystemExit("expected exactly one ge-cloud-run-identity wheel")
    return wheels[0].name, identity_wheels[0].name


def _pushed_ref(metadata: Path, tag: str) -> str:
    """The digest reference of the image buildx just pushed."""
    digest = json.loads(metadata.read_text())["containerimage.digest"]
    return f"{tag.rsplit(':', 1)[0]}@{digest}"


def main(argv: list[str] | None = None) -> int:
    """Build the facade image and push it unless `--no-push`; print the pushed ref
    and the facade source digest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--image-version", default=None)
    parser.add_argument("--print", dest="print_only", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)

    source_commit = _git("-C", str(REPO_ROOT), "rev-parse", "HEAD")
    version = args.image_version or source_commit[:12]
    tag = f"{args.registry}/gateway-runtime:{version}"
    if args.print_only:
        print(json.dumps({"tag": tag, "dockerfile": str(DOCKERFILE)}, indent=2))
        return 0
    _require_clean_checkout(args.allow_dirty, not args.no_push)

    # Review findings declined: the clean check, both `uv export` calls and this read
    # span a second and read the tree, not HEAD. A snapshot that differs from HEAD
    # prints a digest the pin test rejects against the commit, so it cannot be pinned.
    files = _snapshot(_export(), working_tree=True)
    requirements = _requirements()
    digest = _digest(files, requirements)
    with tempfile.TemporaryDirectory(prefix="gateway-runtime-") as tmp:
        # The build reads only these copies, so an edit mid-build cannot reach the
        # image, and the digest printed below names exactly what was built.
        source = Path(tmp) / "source"
        for name, content in files.items():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_bytes(content)
        context = Path(tmp) / "context"
        context.mkdir()
        wheel, identity_wheel = _stage(context, source, requirements)
        metadata = context / "metadata.json"
        command = [
            "docker",
            "buildx",
            "build",
            "--platform",
            "linux/amd64",
            "--tag",
            tag,
            "--file",
            str(source / IMAGE_DIR / "Dockerfile"),
            "--build-arg",
            f"GE_GATEWAY_RUNTIME_WHEEL={wheel}",
            "--build-arg",
            f"GE_CLOUD_RUN_IDENTITY_WHEEL={identity_wheel}",
            "--build-arg",
            f"GE_SOURCE_COMMIT={source_commit}",
        ]
        if not args.no_push:
            command += ["--metadata-file", str(metadata), "--push"]
        else:
            command.append("--load")
        command.append(str(context))
        print(shlex.join(command), flush=True)
        status = subprocess.call(command)
        if status != 0:
            return status
        if args.no_push:
            print(f"loaded {tag}")
        else:
            print(f"pushed {_pushed_ref(metadata, tag)}")
        print(f"facade source sha256:{digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
