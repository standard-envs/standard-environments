"""Build the production LiteLLM proxy image with locked overlay wheels."""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = "images/litellm-proxy"
DOCKERFILE = f"{IMAGE_DIR}/Dockerfile"
CHECKS = f"{IMAGE_DIR}/check_overlay.py"
LOCK = REPO_ROOT / "infra" / "litellm" / "uv.lock"
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
#: Pure-Python wheels; `uv pip --only-binary` installs the matching universal wheel.
WHEEL_SUFFIX = "-py3-none-any.whl"
#: Overlay packages in install order: (package, universal wheel?, build arg).
OVERLAY_SPECS: tuple[tuple[str, bool, str], ...] = (
    ("fastapi", True, "FASTAPI_VERSION"),
    ("pydantic", True, "PYDANTIC_VERSION"),
    ("pydantic-core", False, "PYDANTIC_CORE_VERSION"),
    ("typing-inspection", True, "TYPING_INSPECTION_VERSION"),
    ("typing-extensions", True, "TYPING_EXTENSIONS_VERSION"),
)


def _git(*args: str) -> str:
    """Run git in the repo and return its stripped stdout."""
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _require_clean_checkout(allow_dirty: bool, push: bool) -> None:
    """Refuse a dirty checkout unless `--allow-dirty` keeps it local (`--no-push`)."""
    if not _git("-C", str(REPO_ROOT), "status", "--porcelain"):
        return
    if not allow_dirty:
        raise SystemExit(
            "refusing to build from a dirty checkout; commit first or pass "
            "--allow-dirty with --no-push"
        )
    if push:
        raise SystemExit("a dirty build stays local: pass --no-push with --allow-dirty")


def locked_package(lock: dict[str, Any], name: str) -> dict[str, Any]:
    """The one `[[package]]` the lock holds under *name*."""
    found = [pkg for pkg in lock["package"] if pkg["name"] == name]
    if len(found) != 1:
        raise SystemExit(f"expected exactly one {name} in {LOCK}, found {len(found)}")
    return found[0]


def _is_linux_x86_64_cpython_wheel(url: str) -> bool:
    """True for a linux/amd64 CPython binary wheel URL."""
    filename = url.rsplit("/", 1)[-1]
    return (
        filename.endswith("x86_64.whl")
        and "-cp3" in filename
        and ("manylinux" in filename or "musllinux" in filename)
    )


def package_requirement(lock: dict[str, Any], name: str, *, universal: bool) -> str:
    """The pip requirement line for *name* with its lock wheel hash(es)."""
    package = locked_package(lock, name)
    if universal:
        wheels = [w for w in package["wheels"] if w["url"].endswith(WHEEL_SUFFIX)]
        if len(wheels) != 1:
            raise SystemExit(f"expected one {WHEEL_SUFFIX} {name} wheel in {LOCK}")
    else:
        wheels = sorted(
            (w for w in package["wheels"] if _is_linux_x86_64_cpython_wheel(w["url"])),
            key=lambda w: w["url"],
        )
        if not wheels:
            raise SystemExit(f"expected linux/x86_64 CPython {name} wheels in {LOCK}")
    hashes = " ".join(f"--hash={wheel['hash']}" for wheel in wheels)
    return f"{name}=={package['version']} {hashes}\n"


def overlay_requirements(lock: dict[str, Any]) -> str:
    """The pip requirements file for every overlaid package, with lock hashes."""
    return "".join(
        package_requirement(lock, name, universal=universal)
        for name, universal, _ in OVERLAY_SPECS
    )


def build_inputs() -> tuple[str, dict[str, str], str]:
    """The overlay requirements text, overlay versions by arg name, and LiteLLM pin."""
    lock = tomllib.loads(LOCK.read_text())
    requirements = overlay_requirements(lock)
    versions = {
        arg: locked_package(lock, name)["version"] for name, _, arg in OVERLAY_SPECS
    }
    return requirements, versions, locked_package(lock, "litellm")["version"]


def _image_files() -> dict[str, bytes]:
    """The image's tracked files by path, read once so a build and its digest agree."""
    names = _git("-C", str(REPO_ROOT), "ls-files", "--", IMAGE_DIR).splitlines()
    return {name: (REPO_ROOT / name).read_bytes() for name in sorted(names)}


def _digest(files: dict[str, bytes], requirements: str, litellm: str) -> str:
    """SHA-256 of *files*, the overlay requirements and the LiteLLM pin."""
    digest = hashlib.sha256()
    for path, content in files.items():
        digest.update(path.encode() + b"\0" + content + b"\0")
    digest.update(requirements.encode() + b"\0" + litellm.encode())
    return digest.hexdigest()


def source_digest() -> str:
    """SHA-256 of the image's inputs; `infra/litellm/gcp/variables.tf` records it."""
    # Review finding declined: this script is not hashed, as with the facade's. The
    # install flags live in the Dockerfile, so the digest names the image's inputs.
    requirements, _, litellm = build_inputs()
    return _digest(_image_files(), requirements, litellm)


def _pushed_ref(metadata: Path, tag: str) -> str:
    """The digest reference of the image buildx just pushed."""
    digest = json.loads(metadata.read_text())["containerimage.digest"]
    return f"{tag.rsplit(':', 1)[0]}@{digest}"


def main(argv: list[str] | None = None) -> int:
    """Build and optionally push the proxy image; print pushed ref and digest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--image-version", default=None)
    parser.add_argument("--print", dest="print_only", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)

    source_commit = _git("-C", str(REPO_ROOT), "rev-parse", "HEAD")
    tag = f"{args.registry}/litellm-proxy:{args.image_version or source_commit[:12]}"
    if args.print_only:
        print(
            json.dumps(
                {"tag": tag, "dockerfile": str(REPO_ROOT / DOCKERFILE)}, indent=2
            )
        )
        return 0
    _require_clean_checkout(args.allow_dirty, not args.no_push)

    requirements, versions, litellm = build_inputs()
    files = _image_files()
    digest = _digest(files, requirements, litellm)
    with tempfile.TemporaryDirectory(prefix="litellm-proxy-") as tmp:
        # The build reads only these copies, so an edit mid-build cannot reach the
        # image, and the digest printed below names exactly what was built.
        context = Path(tmp)
        (context / "stage").mkdir()
        (context / "stage" / "requirements.txt").write_text(requirements)
        (context / "stage" / "check_overlay.py").write_bytes(files[CHECKS])
        dockerfile = context / "Dockerfile"
        dockerfile.write_bytes(files[DOCKERFILE])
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
            str(dockerfile),
            "--build-arg",
            f"LITELLM_VERSION={litellm}",
            *[
                arg
                for key, value in versions.items()
                for arg in ("--build-arg", f"{key}={value}")
            ],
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
        print(f"litellm proxy source sha256:{digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
