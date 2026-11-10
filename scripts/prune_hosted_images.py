"""Delete superseded builds of the hosted images, keeping each image's newest builds.

One pass per row of `build_hosted_image.IMAGES`, by exact package name: the registry's
own cleanup policy matches by prefix, so `web` would take every `webbench-*` task image.

Everything older than the kept builds goes, whatever its tag: the owner keeps two builds
per image and nothing else (2026-11-10). A release names its own build with `--release`.

    uv run python scripts/prune_hosted_images.py            # prints what would go
    uv run python scripts/prune_hosted_images.py --delete --release sha-<commit>
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from build_hosted_image import DEFAULT_REGISTRY, IMAGES

#: The builds kept per image: the latest and the one before it (principal, 2026-11-10).
KEEP_BUILDS = 2
#: A release build's tag, `sha-<commit>` (`build-images.yml`).
BUILD_TAG_PREFIX = "sha-"
#: Asked for together: a kept build may be an index or one plain image.
_MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)

#: gcloud's last line when the version is deleted although the command exits non-zero.
_DONE_ANYWAY = ("Permission denied on operation ", "Requested entity was not found")


def builds(versions: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The versions a release build tagged, newest first."""
    tagged = [
        v
        for v in versions
        if any(t.startswith(BUILD_TAG_PREFIX) for t in v.get("tags", ()))
    ]
    return sorted(tagged, key=lambda v: v["createTime"], reverse=True)


def superseded(
    versions: Sequence[Mapping[str, Any]],
    children: Callable[[str], Iterable[str]],
    keep: int = KEEP_BUILDS,
    release: str | None = None,
) -> list[str]:
    """The digests to delete, parents first: every version older than the oldest of the
    *keep* newest builds, less the build tagged *release* and what kept indexes name."""
    newest = builds(versions)[:keep]
    if len(newest) < keep:
        return []
    # A rollback releases an older build; the VM pins it by digest, so it stays.
    kept = [*newest, *(v for v in versions if release in v.get("tags", ()))]
    held = {v["version"] for v in kept}
    for build in kept:
        held.update(children(build["version"]))
    oldest = min(v["createTime"] for v in newest)
    gone = [
        v for v in versions if v["createTime"] < oldest and v["version"] not in held
    ]
    # Parents first: the registry refuses a child an index still names.
    gone.sort(key=lambda v: (not v.get("tags"), v["createTime"]))
    return [v["version"] for v in gone]


def _gcloud(*args: str) -> str:
    """Run gcloud and return its stdout; a failure stops the pass."""
    return subprocess.run(
        ["gcloud", *args], check=True, capture_output=True, text=True
    ).stdout


def list_versions(package: str) -> list[dict[str, Any]]:
    """Every version of *package* with its tags and creation time."""
    listed = _gcloud(
        "artifacts",
        "docker",
        "images",
        "list",
        package,
        "--include-tags",
        "--format=json",
    )
    return [v for v in json.loads(listed) if v["package"] == package]


def index_children(package: str, token: str) -> Callable[[str], list[str]]:
    """A reader of the manifests an index names, over the registry's own API."""
    host, path = package.split("/", 1)

    def read(digest: str) -> list[str]:
        """The digests *digest* names when it is an index; none for a plain image."""
        request = urllib.request.Request(
            f"https://{host}/v2/{path}/manifests/{digest}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": ", ".join(_MANIFEST_TYPES),
            },
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            manifest = json.load(response)
        return [m["digest"] for m in manifest.get("manifests", ())]

    return read


def delete(package: str, digest: str) -> str | None:
    """Delete one version with its tags; the registry's refusal text, or None."""
    done = subprocess.run(
        [
            "gcloud",
            "artifacts",
            "docker",
            "images",
            "delete",
            f"{package}@{digest}",
            "--delete-tags",
            "--quiet",
        ],
        capture_output=True,
        text=True,
    )
    if done.returncode == 0:
        return None
    line = (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]
    # Accepted but its operation unreadable by this login, or gone with its index.
    return None if any(done_anyway in line for done_anyway in _DONE_ANYWAY) else line


def prune(
    package: str, token: str, keep: int, workers: int, release: str | None = None
) -> tuple[int, list[str]]:
    """Delete *package*'s superseded versions; returns how many were tried and the
    registry's refusals."""
    versions = list_versions(package)
    gone = superseded(versions, index_children(package, token), keep, release)
    tagged = {v["version"] for v in versions if v.get("tags")}
    failures: list[str | None] = []
    with ThreadPoolExecutor(workers) as pool:
        # Every index first, then what they named: a child goes once no index holds it.
        for wave in (
            [d for d in gone if d in tagged],
            [d for d in gone if d not in tagged],
        ):
            failures += pool.map(lambda digest: delete(package, digest), wave)
    return len(gone), [f for f in failures if f]


def main(argv: list[str] | None = None) -> int:
    """Prune each named image, all rows by default; 1 when a delete was refused."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("images", nargs="*")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--keep", type=int, default=KEEP_BUILDS)
    parser.add_argument("--delete", action="store_true")
    parser.add_argument("--release", help="the released build's tag, always kept")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--skip", action="append", default=[], help="an image to leave unpruned"
    )
    args = parser.parse_args(argv)
    unknown = sorted({*args.images, *args.skip} - set(IMAGES))
    if unknown:
        parser.error(f"not a hosted image: {', '.join(unknown)}")
    token = _gcloud("auth", "print-access-token").strip() if args.delete else ""
    refused = 0
    for name in sorted(set(args.images or IMAGES) - set(args.skip)):
        package = f"{args.registry}/{IMAGES[name].repository}"
        if not args.delete:
            # A dry pass does not read the kept indexes, so it may count their children.
            versions = list_versions(package)
            gone = superseded(versions, lambda _digest: (), args.keep, args.release)
            print(f"{name}: {len(versions)} versions, up to {len(gone)} to delete")
            continue
        try:
            tried, failures = prune(
                package, token, args.keep, args.workers, args.release
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            # An unreadable listing or index deletes nothing here; the rest go on.
            print(f"{name}: not pruned: {type(exc).__name__}: {exc}", file=sys.stderr)
            refused += 1
            continue
        print(f"{name}: deleted {tried - len(failures)} of {tried}")
        for line in sorted(set(failures))[:5]:
            print(f"  refused: {line}", file=sys.stderr)
        refused += len(failures)
    return 1 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
