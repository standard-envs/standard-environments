"""Build and push the hosted VM's images from a clean checkout, pinned by digest.

One row per image in `IMAGES`. `control-plane` stages the API, worker and
orchestrator wheels plus their locked requirements (harbor from its pinned
fork, as the batch runner does); `web` stages the Next app from `git archive`;
`plugin-run` stages the pinned Node installer and builds on the same version's
control-plane image;
`zero` stages the Zero replica service (the Zero VM pulls it).
Prints the pushed `<repository>@sha256:...` reference for `compose.yaml`.

    uv run python scripts/build_hosted_image.py control-plane
    uv run python scripts/build_hosted_image.py web --print
    uv run python scripts/build_hosted_image.py web --image-version sha-abc1234 --json
"""

# Review note: this docstring is the CLI's `--help` text; `content_version` and
# okf/runbooks/main-vm.md describe Zero's content tag and its reuse.
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import httpx
from build_batch_runner_image import (
    DirtyCheckout,
    _refuse_if_dirty,
    digest_from_metadata,
    harbor_fork_pin,
    stage_harbor_wheels,
)

from ge_core.baked_clis import baked_rows, render_rows
from ge_core.run_plugins import MANIFEST_NAME
from ge_core.runner_code import build_wheels, workspace_members, write_manifest
from ge_core.runner_contract import runner_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
#: The services the control-plane image runs; their workspace members come along.
CONTROL_PLANE_PACKAGES = ("ge-api", "ge-worker", "ge-orchestrator")
_EXPORT = ("export", "--frozen", "--no-hashes", "--no-dev", "--no-header")


def _archive(context: Path, *paths: str) -> None:
    """Extract `paths` at HEAD into `context`, so untracked files never ship."""
    blob = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", "HEAD", *paths],
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        archive.extractall(context, filter="data")


def control_plane_export(*extra: str) -> str:
    packages = [arg for name in CONTROL_PLANE_PACKAGES for arg in ("--package", name)]
    return subprocess.run(
        ["uv", *_EXPORT, *packages, *extra],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _stage_control_plane(context: Path) -> None:
    stage = context / "stage"
    stage.mkdir()
    stage_harbor_wheels(harbor_fork_pin(), stage)
    for member in workspace_members(control_plane_export()):
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
            cwd=REPO_ROOT / member,
            check=True,
        )
    (stage / "requirements.txt").write_text(
        control_plane_export(
            "--no-emit-workspace",
            "--no-emit-package",
            "harbor",
            "--no-emit-package",
            "harbor-rewardkit",
        )
    )
    _stage_app(context)
    _stage_runner_code(context)
    _stage_clis(context)


async def _resolve_baked_clis(transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Each listing CLI's newest release as installer rows, read from npm and GitHub
    as the hourly release sync reads them (`ge_core.baked_clis`)."""
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=True, transport=transport
    ) as http:
        return render_rows(await baked_rows(http))


def _baked_clis_toml() -> str:
    """The baked rows for this build, resolved now."""
    return asyncio.run(_resolve_baked_clis())


def _stage_clis(context: Path) -> None:
    """The stdlib installer, its rows and the baked rows; the CLI layer is reused until
    `baked_clis.toml` changes, so a CLI release reaches the next image build."""
    _archive(
        context / "clis",
        "packages/ge-core/src/ge_core/pinned_clis.py",
        "packages/ge-core/src/ge_core/pinned_clis.toml",
    )
    (context / "clis" / "baked_clis.toml").write_text(_baked_clis_toml())


def _is_external(manifest: PurePosixPath) -> bool:
    """Whether the manifest at HEAD is an external plugin's: the app only shows its
    card, so the image needs none of its `src/` (and it may have none)."""
    text = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{manifest}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return bool(tomllib.loads(text).get("external"))


def _plugin_paths() -> list[str]:
    """Each plugin's manifest at HEAD, with `src/` for one the app runs, all the loader
    reads; its tests and evals, and folders with no manifest, stay out of the image."""
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", "HEAD"]
        + ["packages/plugins"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    manifests = [
        PurePosixPath(path)
        for path in listed
        if PurePosixPath(path).name == MANIFEST_NAME
        and len(PurePosixPath(path).parts) == 4
    ]
    return [
        str(path)
        for item in manifests
        for path in ((item,) if _is_external(item) else (item, item.parent / "src"))
    ]


def _stage_app(context: Path) -> None:
    """WORKDIR: the committed smoke ledger, `packages/plugins` (plugins the worker
    publishes and runs) and the migrations naming the schema head it expects."""
    app = context / "app"
    app.mkdir()
    _archive(
        app,
        "scripts/temporal-dev.sh",
        "services/api/scripts",
        "services/api/migrations",
        "okf/research/gateway-smokes.json",
        *_plugin_paths(),
    )


def _stage_runner_code(context: Path) -> None:
    """The wheels batch VMs install, built from this commit: an image has
    no checkout for the worker to build them from."""
    contract = runner_contract_digest()
    if contract is None:
        raise ValueError("runner contract is unavailable")
    out = context / "runner-code"
    out.mkdir()
    write_manifest(build_wheels(REPO_ROOT, out), out)
    source = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (out / "runner-contract.json").write_text(
        json.dumps(
            {
                "contract": contract,
                "source_commit": source,
            }
        )
        + "\n"
    )


def _stage_web(context: Path) -> None:
    """The Next app, shared display sources and JSON, and pinned Node installer."""
    _archive(
        context,
        "web",
        "services/zero/src",
        "packages/ge-core/src/ge_core/sensitive-key-policy.json",
        "packages/plugins/run-analysis/tests/fixtures",
        ".nvmrc",
        "images/web/fetch_node.py",
        "images/web/node-releases.json",
        "images/web/reuse-port.cjs",
    )


#: Zero's manifest, lockfile, sources and pinned Node installer. The stage archives
#: these paths at HEAD and the tag hashes them there, so the tag covers every file.
_ZERO_INPUTS = (
    "services/zero/package.json",
    "services/zero/package-lock.json",
    "services/zero/src",
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
)


def _stage_zero(context: Path) -> None:
    """Stage Zero's manifest, lockfile, sources and the pinned Node installer where
    its Dockerfile copies them."""
    _archive(context, *_ZERO_INPUTS)


def _stage_plugin_run(context: Path) -> None:
    """Stage the pinned Node installer, so a Batch-lane role gets `.nvmrc`'s release for
    the pre-push gate as the web image does, and the gate's Postgres starter."""
    _archive(
        context,
        ".nvmrc",
        "images/web/fetch_node.py",
        "images/web/node-releases.json",
        "images/plugin-run/start-test-postgres.sh",
    )


@dataclass(frozen=True)
class HostedImage:
    """One image: its repository, Dockerfile, staging step and, when it builds on
    another row's image of the same version, that row's repository."""

    repository: str
    dockerfile: Path
    stage: Callable[[Path], None]
    base: str | None = None
    build_args: tuple[str, ...] = ()
    #: The HEAD paths an image is built from, set only when its content does not
    #: depend on the commit; its tag is then a hash of these files, not the commit.
    inputs: tuple[str, ...] = ()


IMAGES: dict[str, HostedImage] = {
    "control-plane": HostedImage(
        "control-plane",
        REPO_ROOT / "images" / "control-plane" / "Dockerfile",
        _stage_control_plane,
    ),
    "web": HostedImage(
        "web",
        REPO_ROOT / "images" / "web" / "Dockerfile",
        _stage_web,
        build_args=("NEXT_PUBLIC_GE_ZERO_URL",),
    ),
    "zero": HostedImage(
        "zero",
        REPO_ROOT / "services" / "zero" / "Dockerfile",
        _stage_zero,
        inputs=_ZERO_INPUTS,
    ),
    "plugin-run": HostedImage(
        "plugin-run",
        REPO_ROOT / "images" / "plugin-run" / "Dockerfile",
        _stage_plugin_run,
        base="control-plane",
    ),
}


def base_tag(image: HostedImage, tag: str) -> str | None:
    """The base row's tag in *tag*'s registry and version, or None without a base."""
    if image.base is None:
        return None
    repository, version = tag.rsplit(":", 1)
    return f"{repository.rsplit('/', 1)[0]}/{image.base}:{version}"


def final_stage(dockerfile: Path) -> tuple[str, list[str]]:
    """The last stage's base image and the packages its `RUN apk fetch` steps install,
    read from the Dockerfile itself so the tag covers any package a step adds."""
    stage = ("\n" + dockerfile.read_text()).rsplit("\nFROM ", 1)[1].splitlines()
    base = next(word for word in stage[0].split() if not word.startswith("--"))
    fetched = [
        word
        for line in stage
        if line.startswith("RUN apk fetch ")
        for word in line.partition(">")[0].split()[3:]
        if not word.startswith("-")
    ]
    return base, fetched


def alpine_package_digest(image: str, package: str) -> str:
    """SHA-256 of the *package* file Alpine's index serves *image* now, fetched with
    the image's own apk, which installs nothing and reads the build's repositories."""
    # Review note (PR 2081): *image* comes from this checkout's Dockerfile and REPO_ROOT
    # is the script's own checkout, so previewing an untrusted checkout already runs its
    # Python on the host, and building it runs each `RUN` step as root.
    found = subprocess.run(
        ["docker", "run", "--rm", "--platform", "linux/amd64", "--user", "root"]
        + ["--entrypoint", "apk", image, "--no-cache", "fetch", "--stdout", package],
        capture_output=True,
    )
    if found.returncode != 0 or not found.stdout:
        said = found.stderr.decode(errors="replace").strip()
        raise SystemExit(f"fetching {package} from {image}'s index failed: {said}")
    return hashlib.sha256(found.stdout).hexdigest()


def digest_arg(package: str) -> str:
    """The build arg carrying the SHA-256 of the *package* file the tag hashed, which
    the Dockerfile's `apk fetch` step for it checks before installing the file."""
    return "GE_APK_SHA256_" + re.sub(r"\W", "_", package).upper()


def offered_files(image: HostedImage) -> dict[str, str]:
    """The SHA-256 of each file *image*'s last-stage `apk fetch` steps install, as
    Alpine's index serves it to that stage's base now."""
    base, packages = final_stage(image.dockerfile)
    return {package: alpine_package_digest(base, package) for package in packages}


def content_version(image: HostedImage, offered: Mapping[str, str]) -> str:
    """`content-` and a SHA-256 of what its build reads: inputs at HEAD, the checked-out
    Dockerfile and ignore file, and the *offered* files `apk fetch` steps install."""
    # `_archive` stages the inputs from HEAD, while buildx reads the Dockerfile and its
    # ignore file from the checkout, so an uncommitted edit to either names a new image.
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "HEAD", "--", *image.inputs],
        check=True,
        capture_output=True,
    ).stdout
    dockerfile = image.dockerfile
    ignore = dockerfile.with_name(f"{dockerfile.name}.dockerignore")
    read = [path for path in (dockerfile, ignore) if path.exists()]
    blobs = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "hash-object", "--", *map(str, read)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    checked_out = "".join(
        f"{blob}\t{path.relative_to(REPO_ROOT).as_posix()}\n"
        for blob, path in zip(blobs, read, strict=True)
    )
    fetched = "".join(f"{p} {sha}\n" for p, sha in offered.items())
    digest = hashlib.sha256(listed + (checked_out + fetched).encode())
    return "content-" + digest.hexdigest()


def build_command(
    image: HostedImage,
    tag: str,
    source_commit: str,
    context: Path,
    *,
    push: bool,
    build_environment: Mapping[str, str] | None = None,
    release: str | None = None,
    offered: Mapping[str, str] | None = None,
) -> list[str]:
    """The buildx command for *image* at *tag*, and at *release* when given, pushing
    or loading it; each *offered* SHA-256 goes to the `apk fetch` step it names."""
    # A content-named image gets its version as the build arg instead of the commit,
    # so the layers after the ARG rerun when a new Alpine bundle changes the version.
    if image.inputs:
        version = f"GE_CONTENT_VERSION={tag.rsplit(':', 1)[1]}"
        # Each `apk fetch` step refuses a build without its file's SHA-256, so a command
        # lacking one is refused here rather than inside buildx.
        missing = set(final_stage(image.dockerfile)[1]) - set(offered or {})
        if missing:
            raise ValueError(f"no SHA-256 for {', '.join(sorted(missing))}")
    else:
        version = f"GE_SOURCE_COMMIT={source_commit}"
    command = [
        "docker",
        "buildx",
        "build",
        "--platform",
        "linux/amd64",
        "--tag",
        tag,
        *(["--tag", release] if release else []),
        "--file",
        str(image.dockerfile),
        "--build-arg",
        version,
    ]
    base = base_tag(image, tag)
    if base is not None:
        command += ["--build-arg", f"BASE={base}"]
    for package, sha in (offered or {}).items():
        command += ["--build-arg", f"{digest_arg(package)}={sha}"]
    environment = os.environ if build_environment is None else build_environment
    for name in image.build_args:
        if value := environment.get(name):
            command += ["--build-arg", f"{name}={value}"]
    if push:
        command += ["--metadata-file", str(context / "metadata.json"), "--push"]
    else:
        command.append("--load")
    return [*command, str(context)]


def pushed_reference(tag: str) -> str | None:
    """The digest reference a pushed tag already names, or None when it is absent;
    any other registry failure stops the build rather than overwrite the tag."""
    inspected = subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            tag,
            "--format",
            "{{json .Manifest}}",
        ],
        capture_output=True,
        text=True,
    )
    if inspected.returncode != 0:
        if "not found" in inspected.stderr:
            return None
        raise SystemExit(f"inspecting {tag} failed: {inspected.stderr.strip()}")
    return f"{tag.rsplit(':', 1)[0]}@{json.loads(inspected.stdout)['digest']}"


def add_tag(ref: str, tag: str) -> None:
    """Add *tag* to the pushed digest *ref*, leaving the digest unchanged. A refusal
    exits, since the prune's release hold finds a release's image only by this tag."""
    added = subprocess.run(
        ["gcloud", "artifacts", "docker", "tags", "add", ref, tag, "--quiet"],
        capture_output=True,
        text=True,
    )
    if added.returncode != 0:
        raise SystemExit(f"tagging {ref} as {tag} failed: {added.stderr.strip()}")


def local_image_id(tag: str) -> str | None:
    """The local image ID *tag* names, or None when the local store has no such tag."""
    found = subprocess.run(
        ["docker", "image", "inspect", tag, "--format", "{{.Id}}"],
        capture_output=True,
        text=True,
    )
    return (found.stdout.strip() or None) if found.returncode == 0 else None


def drop_older_local_copies(tag: str, displaced: str | None = None) -> None:
    """Untag the repository's other local copies once *tag* is pushed (the registry
    keeps every tag); a copy in use stays and a failed removal never fails a build."""
    repository = tag.rsplit(":", 1)[0]
    listed = subprocess.run(
        [
            "docker",
            "image",
            "ls",
            repository,
            "--format",
            "{{.Repository}}:{{.Tag}} {{.ID}}",
        ],
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        return
    # An untagged copy (pulled by digest) lists as `repo:<none>` and goes by its ID.
    rows = [
        parts for parts in map(str.split, listed.stdout.splitlines()) if len(parts) == 2
    ]
    older = [
        image_id if ref.endswith(":<none>") else ref
        for ref, image_id in rows
        if ref != tag
    ]
    # A same-tag rebuild leaves the image it displaced untagged, outside the listing.
    # Beast builds on buildx's `default` docker driver, whose --push also moves the
    # local tag (each pushed release left a local copy), so the tag names the new image.
    if displaced is not None and displaced != local_image_id(tag):
        older.append(displaced)
    if older:
        subprocess.run(
            ["docker", "image", "rm", *older], capture_output=True, text=True
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", choices=sorted(IMAGES))
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument(
        "--image-version",
        default=None,
        help="The tag's version, or a second tag on an image named by its content.",
    )
    parser.add_argument("--print", dest="print_only", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument(
        "--json", action="store_true", help="End with the pushed reference as JSON."
    )
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="Name the tag's pushed digest if it exists.",
    )
    args = parser.parse_args(argv)

    image = IMAGES[args.image]
    source_commit = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    repository = f"{args.registry}/{image.repository}"
    # The release's own tag goes on an image named by its content, so the prune's
    # `sha-` holds keep the build a release reuses.
    release = (
        f"{repository}:{args.image_version}"
        if image.inputs and args.image_version
        else None
    )
    # Refusing first keeps a dirty build from reading the registry or Alpine's index.
    if not args.print_only:
        try:
            _refuse_if_dirty(allow_dirty=args.allow_dirty)
        except DirtyCheckout as exc:
            raise SystemExit(str(exc)) from exc
    # Once Build images has put that tag on, Deploy reuses it as it does a commit-named
    # image, so it reads no Alpine index and writes no tag.
    held: str | None = None
    if release and args.reuse and not args.print_only:
        held = pushed_reference(release)
    offered: dict[str, str] = {}
    if release and held is not None:
        tag = release
    elif image.inputs:
        offered = offered_files(image)
        tag = f"{repository}:{content_version(image, offered)}"
    else:
        tag = f"{repository}:{args.image_version or source_commit[:12]}"
    if args.print_only:
        print(json.dumps({"tag": tag, "dockerfile": str(image.dockerfile)}, indent=2))
        return 0

    pushed = held or (pushed_reference(tag) if args.reuse else None)
    if pushed is not None:
        if release is not None and held is None:
            add_tag(pushed, release)
        print(f"reused {pushed}")
        _print_record(args, tag, pushed, source_commit)
        return 0

    with tempfile.TemporaryDirectory(prefix=f"{image.repository}-ctx-") as tmp:
        context = Path(tmp)
        image.stage(context)
        push = not args.no_push

        def build(tag: str, offered: Mapping[str, str]) -> int:
            """Print and run the buildx command for *tag*; buildx's exit status."""
            command = build_command(
                image,
                tag,
                source_commit,
                context,
                push=push,
                release=release,
                offered=offered,
            )
            print(shlex.join(command), flush=True)
            return subprocess.call(command)

        displaced = local_image_id(tag) if push else None
        status = build(tag, offered)
        # The Dockerfile refuses a file Alpine replaced after the tag was named, so one
        # more build installs the new file under its own tag; any other failure stands.
        # Review note (PR 2111): this is one rebuild for one observed change, not a cap
        # on a retry loop (Code rule 12); a loop would re-read Alpine's index until it
        # settled, which is the polling Code rule 10 forbids.
        if status != 0 and offered and (again := offered_files(image)) != offered:
            tag = f"{repository}:{content_version(image, again)}"
            print(
                f"Alpine served new files during the build; building {tag}", flush=True
            )
            displaced = local_image_id(tag) if push else None
            status = build(tag, again)
        if status != 0:
            return status
        if not push:
            print(f"loaded {tag}")
            return 0
        pushed = digest_from_metadata(context / "metadata.json", tag)
        if pushed is None:
            raise SystemExit(f"pushed {tag} but buildx reported no digest")
        print(f"pushed {pushed}")
        drop_older_local_copies(tag, displaced)
        _print_record(args, tag, pushed, source_commit)
    return 0


def _print_record(args: argparse.Namespace, tag: str, ref: str, commit: str) -> None:
    if args.json:
        # The Deploy workflow reads this line into the release payload (KTD9).
        print(
            json.dumps({"image": args.image, "tag": tag, "ref": ref, "commit": commit})
        )


if __name__ == "__main__":
    sys.exit(main())
