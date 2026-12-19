"""Build and push our copy of Harbor's egress-control sidecar (ticket 166).

Harbor's own Dockerfile starts from a Docker Hub image; ours starts from the
registry base and installs gost from its GitHub release, then copies the
pinned Harbor's sidecar context so the allowlist, the entrypoint and
`egress-proxy` match the Harbor the VM runs. Prints the tag to put in
`GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` and the local name the VM stages it under.

    DOCKER_HOST=ssh://beast uv run python scripts/build_egress_sidecar_image.py \\
        --registry <host>/<project>/ge --image-version main
"""

from __future__ import annotations

import argparse
import fcntl
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ge_core.gcp_batch.egress import sidecar_context_path, sidecar_local_name

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO_ROOT / "images" / "egress-sidecar" / "Dockerfile"
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
DEFAULT_REPOSITORY = "harbor-egress-sidecar"
DEFAULT_IMAGE_VERSION = "main"
LOCK_ROOT = Path.home() / ".cache" / "ge-harbor-sidecar-locks"


def docker_command(*, tag: str, push: bool, context: Path) -> list[str]:
    command = [
        "docker",
        "buildx",
        "build",
        "--platform",
        "linux/amd64",
        "-t",
        tag,
        "-f",
        str(DOCKERFILE),
    ]
    command.append("--push" if push else "--load")
    command.append(str(context))
    return command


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
    repository = tag.rsplit(":", 1)[0]
    return f"{repository}@{json.loads(out)['digest']}"


@contextmanager
def _tag_lock(image_version: str):
    """Serialize a commit-tag publication across Builds on this host."""
    if not image_version.startswith("sha-"):
        yield
        return
    LOCK_ROOT.mkdir(parents=True, exist_ok=True)
    with (LOCK_ROOT / f"{image_version}.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _publish(args: argparse.Namespace, tag: str) -> int:
    """Reuse or build one tag and report its digest."""
    if not args.no_push and args.image_version.startswith("sha-"):
        existing = subprocess.run(
            ["docker", "buildx", "imagetools", "inspect", tag],
            capture_output=True,
            text=True,
            check=False,
        )
        if existing.returncode == 0:
            print(f"reusing immutable sidecar tag {tag}")
            return 0
        output = (existing.stdout or "") + (existing.stderr or "")
        if not any(
            word in output.lower()
            for word in ("manifest unknown", "not found", "no such manifest")
        ):
            print(output, file=sys.stderr, end="")
            print(
                f"cannot tell whether {tag} exists; refusing to rebuild",
                file=sys.stderr,
            )
            return existing.returncode or 1
    with tempfile.TemporaryDirectory(prefix="egress-sidecar-ctx-") as tmp:
        context = Path(tmp)
        shutil.copytree(sidecar_context_path(), context / "harbor-sidecar")
        command = docker_command(tag=tag, push=not args.no_push, context=context)
        print(shlex.join(command), flush=True)
        status = subprocess.call(command)
    if status != 0:
        return status
    print(f"GE_GCPBATCH__EGRESS_SIDECAR_IMAGE={tag}")
    print(f"staged on the VM as {sidecar_local_name()}")
    if not args.no_push:
        print(f"pushed {pushed_digest(tag)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--registry", default=DEFAULT_REGISTRY, help="<host>/<project>/<repo>"
    )
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY)
    parser.add_argument("--image-version", default=DEFAULT_IMAGE_VERSION)
    parser.add_argument("--no-push", action="store_true")
    args = parser.parse_args(argv)

    tag = f"{args.registry}/{args.repository}:{args.image_version}"
    with _tag_lock(args.image_version):
        return _publish(args, tag)


if __name__ == "__main__":
    sys.exit(main())
