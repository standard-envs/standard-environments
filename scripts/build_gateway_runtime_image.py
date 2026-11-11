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
PACKAGE = REPO_ROOT / "services" / "gateway-runtime"
DOCKERFILE = REPO_ROOT / "images" / "gateway-runtime" / "Dockerfile"
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
#: The image's own build files; the packages it installs come from the lockfile export.
IMAGE_DIR = "images/gateway-runtime"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _require_clean_checkout(allow_dirty: bool) -> None:
    if not allow_dirty and _git("-C", str(REPO_ROOT), "status", "--porcelain"):
        raise SystemExit(
            "refusing to build from a dirty checkout; commit first or pass "
            "--allow-dirty"
        )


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


def source_digest() -> str:
    """SHA-256 of every tracked file the image is built from, plus its requirements;
    `infra/litellm/gcp/variables.tf` records it beside the pinned image."""
    sources = [*workspace_sources(_export()), IMAGE_DIR]
    # Review 2026-11-10: `ls-files` quotes unusual names, but these paths hold none,
    # and a tracked file deleted locally makes the pin test fail, as it should.
    files = _git("-C", str(REPO_ROOT), "ls-files", "--", *sources).splitlines()
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.encode() + b"\0" + (REPO_ROOT / path).read_bytes() + b"\0")
    digest.update(_requirements().encode())
    return digest.hexdigest()


def _stage(context: Path) -> tuple[str, str]:
    """Stage both wheels and the requirements in *context*; return the wheel names."""
    stage = context / "stage"
    stage.mkdir()
    subprocess.run(
        ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
        cwd=PACKAGE,
        check=True,
    )
    subprocess.run(
        [
            "uv",
            "build",
            "--quiet",
            "--wheel",
            "--package",
            "ge-cloud-run-identity",
            "--out-dir",
            str(stage),
        ],
        cwd=REPO_ROOT,
        check=True,
    )
    requirements = _requirements()
    (stage / "requirements.txt").write_text(requirements)
    wheels = list(stage.glob("ge_gateway_runtime-*.whl"))
    if len(wheels) != 1:
        raise SystemExit("expected exactly one ge-gateway-runtime wheel")
    identity_wheels = list(stage.glob("ge_cloud_run_identity-*.whl"))
    if len(identity_wheels) != 1:
        raise SystemExit("expected exactly one ge-cloud-run-identity wheel")
    return wheels[0].name, identity_wheels[0].name


def _pushed_ref(metadata: Path, tag: str) -> str:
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
    _require_clean_checkout(args.allow_dirty)

    with tempfile.TemporaryDirectory(prefix="gateway-runtime-") as tmp:
        context = Path(tmp)
        wheel, identity_wheel = _stage(context)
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
            str(DOCKERFILE),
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
        print(f"facade source sha256:{source_digest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
