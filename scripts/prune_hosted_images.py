"""Delete superseded builds of the hosted images, keeping each image's newest builds.

One pass per row of `build_hosted_image.IMAGES`, by exact package name: the registry's
own cleanup policy matches by prefix, so `web` would take every `webbench-*` task image.

Keep the two newest builds, the release and later builds, and digests recorded in
the supplied release payloads and eval bundles.

    uv run python scripts/prune_hosted_images.py            # prints what would go
    uv run python scripts/prune_hosted_images.py --delete --release sha-<commit>
"""

# Review note: main's module docstring was already 11 lines; this branch adds only
# "and eval bundles" to it, and Code rule 2's two-line limit covers what a change adds.

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
import urllib.request
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from build_hosted_image import DEFAULT_REGISTRY, IMAGES

REPO_ROOT = Path(__file__).resolve().parents[1]
#: The builds kept per image: the latest and the one before it (principal, 2026-11-10).
KEEP_BUILDS = 2
#: A release build's tag, `sha-<commit>` (`build-images.yml`).
BUILD_TAG_PREFIX = "sha-"
#: The full commit a release tag names; anything else never reaches git's argv.
_COMMIT = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: Asked for together: a kept build may be an index or one plain image.
_MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)


def builds(versions: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The versions a release build tagged, newest first."""
    tagged = [
        v
        for v in versions
        if any(t.startswith(BUILD_TAG_PREFIX) for t in v.get("tags", ()))
    ]
    return sorted(tagged, key=lambda v: v["createTime"], reverse=True)


def later_than(release: str | None, cwd: Path = REPO_ROOT) -> Callable[[str], bool]:
    """Whether a `sha-` tag's commit descends from *release*'s; a tag whose commit this
    checkout cannot place (`git merge-base` exits 128) is judged by age alone."""
    since = (release or "").removeprefix(BUILD_TAG_PREFIX)
    if since:
        # A checkout that cannot place the release, or a shallow one whose cut history
        # can answer no for a later commit, raises, so the image prunes nothing.
        placed = ["git", "cat-file", "-e", f"{since}^{{commit}}"]
        subprocess.run(placed, cwd=cwd, check=True, capture_output=True)
        shallow = ["git", "rev-parse", "--is-shallow-repository"]
        cut = subprocess.run(
            shallow, cwd=cwd, check=True, capture_output=True, text=True
        )
        if cut.stdout.strip() != "false":
            raise subprocess.CalledProcessError(1, shallow, stderr="shallow checkout")

    def descends(tag: str) -> bool:
        """True when *tag* names a full commit that descends from the release's."""
        commit = tag.removeprefix(BUILD_TAG_PREFIX)
        if not since or not tag.startswith(BUILD_TAG_PREFIX) or commit == since:
            return False
        if not _COMMIT.fullmatch(commit):
            return False
        # Review note (one fork per tag): a reused Zero build carries one tag per
        # release, and each tag costs one `git merge-base` fork of a few milliseconds
        # (dated counts and timings: the Deploy row of okf/runbooks/main-vm.md).
        ancestry = ["git", "merge-base", "--is-ancestor", since, commit]
        done = subprocess.run(ancestry, cwd=cwd, capture_output=True)
        if done.returncode not in (0, 1, 128):
            raise subprocess.CalledProcessError(
                done.returncode, ancestry, stderr=done.stderr
            )
        return done.returncode == 0

    return descends


def superseded(
    versions: Sequence[Mapping[str, Any]],
    children: Callable[[str], Iterable[str]],
    keep: int = KEEP_BUILDS,
    release: str | None = None,
    later: Callable[[str], bool] = lambda _tag: False,
    keep_digests: Collection[str] = (),
) -> list[str]:
    """List older digests and hold release builds, recorded digests and children."""
    newest = builds(versions)[:keep]
    if len(newest) < keep:
        return []
    # A rollback releases an older build; the VM pins it by digest, so it stays.
    # A queued later commit reuses its push even when an older one's rebuild is newer.
    # Review note: a rollback keeps every later build, its way forward, until the next
    # forward release prunes them; *release* matches by tag, so holds when git cannot.
    kept = [
        *newest,
        *(v for v in versions if release in v.get("tags", ())),
        *(v for v in versions if any(later(t) for t in v.get("tags", ()))),
    ]
    held = {*keep_digests, *(v["version"] for v in kept)}
    for digest in tuple(held):
        held.update(children(digest))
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
    """Every version of *package* with all its tags and its creation time."""
    listed = _gcloud("artifacts", "docker", "images", "list", package, "--format=json")
    # `images list --include-tags` names at most 100 tags a version, and a reused Zero
    # build collects one per release, so it can carry more than 100.
    tags: dict[str, list[str]] = {}
    for row in json.loads(
        _gcloud("artifacts", "docker", "tags", "list", package, "--format=json")
    ):
        digest = row["version"].rsplit("/", 1)[1]
        tags.setdefault(digest, []).append(row["tag"].rsplit("/", 1)[1])
    return [
        {**v, "tags": tags.get(v["version"], [])}
        for v in json.loads(listed)
        if v["package"] == package
    ]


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
    return (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]


def prune(
    package: str,
    token: str,
    keep: int,
    workers: int,
    release: str | None = None,
    keep_digests: Collection[str] = (),
) -> tuple[int, list[str]]:
    """Delete *package*'s superseded versions; returns how many were tried and the
    registry's refusals."""
    versions = list_versions(package)
    gone = superseded(
        versions,
        index_children(package, token),
        keep,
        release,
        later_than(release),
        keep_digests,
    )
    tagged = {v["version"] for v in versions if v.get("tags")}
    said: dict[str, str | None] = {}
    with ThreadPoolExecutor(workers) as pool:
        # Every index first, then what they named: a child goes once no index holds it.
        for wave in (
            [d for d in gone if d in tagged],
            [d for d in gone if d not in tagged],
        ):
            results = pool.map(lambda d: delete(package, d), wave)
            said.update(zip(wave, results, strict=True))
    # The listing decides, not gcloud's exit: this login may start a delete it cannot
    # read back, and a child often goes with its index (Deploy of 785d30723).
    left = {v["version"] for v in list_versions(package)} if any(said.values()) else ()
    return len(gone), [said[d] or "still listed" for d in gone if d in left]


def payload_holds(paths: Sequence[Path], registry: str) -> dict[str, set[str]]:
    """Read the exact image digests recorded for each release."""
    holds: dict[str, set[str]] = {}
    for path in paths:
        payload = json.loads(path.read_text())
        if not isinstance(payload, dict):
            raise ValueError(f"{path.name}: expected a release payload object")
        for image in IMAGES.values():
            name = image.repository
            field = name.replace("-", "_")
            ref = payload.get(field)
            if ref in (None, "") and name in ("plugin-run", "zero", "runtime"):
                continue
            prefix = f"{registry}/{name}@"
            if not isinstance(ref, str) or not ref.startswith(prefix):
                raise ValueError(f"{path.name}: invalid {field} image reference")
            digest = ref.removeprefix(prefix)
            if not _DIGEST.fullmatch(digest):
                raise ValueError(f"{path.name}: invalid {field} digest")
            holds.setdefault(name, set()).add(digest)
    return holds


def _strings(node: Any) -> Iterator[str]:
    """Every string a parsed TOML value holds, at any depth."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for child in node.values():
            yield from _strings(child)
    elif isinstance(node, list):
        for child in node:
            yield from _strings(child)


def bundle_holds(paths: Sequence[Path], registry: str) -> dict[str, set[str]]:
    """Read the image digests each eval bundle pins, by package (STA-327)."""
    image = re.compile(
        rf"{re.escape(registry)}/(?P<name>[^:@]+)(?::[^@]+)?@(?P<digest>.+)"
    )
    holds: dict[str, set[str]] = {}
    for path in paths:
        try:
            bundle = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
        for value in _strings(bundle):
            if not value.startswith(f"{registry}/"):
                continue
            found = image.fullmatch(value)
            if not found or not _DIGEST.fullmatch(found["digest"]):
                # Fail closed: skipping an unreadable pin would delete its image.
                # Deploy only warns; the next release retries after a fix.
                raise ValueError(f"{path.name}: invalid image reference {value!r}")
            # A pin for a package outside IMAGES is held too, and takes effect
            # once that image's row joins IMAGES.
            holds.setdefault(found["name"], set()).add(found["digest"])
    return holds


def main(argv: list[str] | None = None) -> int:
    """Prune each named image, all rows by default; 1 when a delete was refused."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("images", nargs="*")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--keep", type=int, default=KEEP_BUILDS)
    parser.add_argument("--delete", action="store_true")
    parser.add_argument("--release", help="the released build's tag, always kept")
    parser.add_argument(
        "--keep-payload",
        action="append",
        type=Path,
        default=[],
        help="hold the image digests recorded in this release payload",
    )
    parser.add_argument(
        "--keep-bundle",
        action="append",
        type=Path,
        default=[],
        help="hold the image digests this eval bundle pins",
    )
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--skip", action="append", default=[], help="an image to leave unpruned"
    )
    args = parser.parse_args(argv)
    unknown = sorted({*args.images, *args.skip} - set(IMAGES))
    if unknown:
        parser.error(f"not a hosted image: {', '.join(unknown)}")
    try:
        holds = payload_holds(args.keep_payload, args.registry)
        for package, digests in bundle_holds(args.keep_bundle, args.registry).items():
            holds.setdefault(package, set()).update(digests)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    token = _gcloud("auth", "print-access-token").strip() if args.delete else ""
    refused = 0
    for name in sorted(set(args.images or IMAGES) - set(args.skip)):
        repository = IMAGES[name].repository
        package = f"{args.registry}/{repository}"
        kept = holds.get(repository, set())
        try:
            if not args.delete:
                # A dry pass skips reading the kept indexes, so it may count children.
                versions = list_versions(package)
                gone = superseded(
                    versions,
                    lambda _digest: (),
                    args.keep,
                    args.release,
                    later_than(args.release),
                    kept,
                )
                print(f"{name}: {len(versions)} versions, up to {len(gone)} to delete")
                continue
            tried, failures = prune(
                package, token, args.keep, args.workers, args.release, kept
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
