"""Build and push the hosted VM's images from a clean checkout, pinned by digest.

One row per image in `IMAGES`. `runtime` stages ge-core's execution wheels,
Harbor wheels (from its pinned fork, as the batch runner does) and locked
requirements; `control-plane` stages the API, worker and orchestrator wheels plus
their locked requirements and app, and a paired build's team-harness wheel;
`web` stages the Next app from `git archive`; `plugin-run` stages the pinned Node
and Bun installers and builds on the same version's runtime image; `zero` stages
the Zero replica service (the Zero VM pulls it).
Prints the pushed `<repository>@sha256:...` reference for `compose.yaml`.

    uv run python scripts/build_hosted_image.py control-plane
    uv run python scripts/build_hosted_image.py web --print
    uv run python scripts/build_hosted_image.py web --image-version sha-abc1234 --json
"""

# Review note: this docstring is the CLI's `--help` text; `content_version` and
# okf/runbooks/main-vm.md describe the content tags and their reuse.
from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from build_batch_runner_image import (
    DirtyCheckout,
    _refuse_if_dirty,
    digest_from_metadata,
    harbor_fork_pin,
    stage_harbor_wheels,
)
from hosted_image_plugins import plugin_paths
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version
from zero_runtime_inputs import normalize_zero_input

from ge_core.baked_clis import baked_rows, render_rows
from ge_core.runner_code import (
    build_wheels,
    execution_members,
    export_requirements,
    workspace_members,
    write_manifest,
)
from ge_core.runner_contract import runner_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
_APT_PROGRAM = Path("scripts/hosted_image_apt.sh")
# Reruns a build a network blip failed (STA-198); cached layers make that cheap. A
# terminal run skips it, since the helper's pipe takes buildx's live progress away.
RETRY_NETWORK = REPO_ROOT / "scripts" / "retry_network.sh"
_RUNNER_METADATA = Path("runner-code/runner-contract.json")
#: The services the control-plane image runs; their workspace members come along.
CONTROL_PLANE_PACKAGES = ("ge-api", "ge-worker", "ge-orchestrator")
_EXPORT = ("export", "--frozen", "--no-dev", "--no-header")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HOSTED_WEB_CORE_HELPERS = (
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
    "images/web/reuse-port.cjs",
    "images/web/register.mjs",
)
_HOSTED_ZERO_CORE_HELPERS = (
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
)
_HOSTED_BAKE_SCRIPTS = (
    "scripts/bake_sandbox_base.py",
    "scripts/sandbox_bake_inputs.py",
    "scripts/sandbox_bake_job.py",
)
#: Exact __main__ tails replaced in hosted control-plane wheels; main() stays intact.
_HOSTED_LAUNCHERS: dict[str, tuple[str, str, str]] = {
    "ge_api/serve.py": (
        "ge_api-",
        'if __name__ == "__main__":\n    main()',
        'if __name__ == "__main__":\n'
        "    from ge_hosted.serve import main as _hosted_main\n\n"
        "    _hosted_main()",
    ),
    "ge_api/cli.py": (
        "ge_api-",
        'if __name__ == "__main__":  # pragma: no cover\n    raise SystemExit(main())',
        'if __name__ == "__main__":  # pragma: no cover\n'
        "    from ge_hosted.cli import main as _hosted_main\n\n"
        "    raise SystemExit(_hosted_main())",
    ),
    "ge_worker/main.py": (
        "ge_worker-",
        'if __name__ == "__main__":\n    main()',
        'if __name__ == "__main__":\n'
        "    from ge_hosted.worker import main as _hosted_main\n\n"
        "    _hosted_main()",
    ),
    "ge_worker/billing_job.py": (
        "ge_worker-",
        'if __name__ == "__main__":\n    main()',
        'if __name__ == "__main__":\n'
        "    from ge_hosted.billing_job import main as _hosted_main\n\n"
        "    _hosted_main()",
    ),
}


@dataclass(frozen=True)
class HostedPair:
    """Verified private hosted checkout, commit SHA and profile for a combined build."""

    root: Path
    sha: str
    profile: str
    allow_dirty: bool = False


def _clean_git_env() -> dict[str, str]:
    """Return os.environ stripped of repo-local Git variables for cross-repo calls."""
    local_vars = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    blocked = set(local_vars)
    return {k: v for k, v in os.environ.items() if k not in blocked}


def resolve_hosted_pair(
    hosted_dir: Path | None,
    hosted_sha: str | None,
    hosted_profile: str | None,
    *,
    allow_dirty: bool,
) -> HostedPair | None:
    """Verify the private checkout and commit when --hosted-dir is provided."""
    if hosted_dir is None:
        return None
    root = hosted_dir.resolve()
    env = _clean_git_env()
    if not allow_dirty:
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
        if status:
            raise DirtyCheckout(f"hosted checkout {root} has uncommitted changes")
    if hosted_sha is not None:
        if not _HEX40.fullmatch(hosted_sha):
            raise SystemExit(f"invalid --hosted-sha: {hosted_sha!r}")
        resolved = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "rev-parse",
                "--verify",
                f"{hosted_sha}^{{commit}}",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
        if resolved != hosted_sha:
            raise SystemExit(f"--hosted-sha {hosted_sha} not found in {root}")
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
        if not allow_dirty and head != resolved:
            raise SystemExit(
                f"hosted checkout {root} is at {head}, expected --hosted-sha {resolved}"
            )
        sha = resolved
    else:
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
    return HostedPair(
        root=root,
        sha=sha,
        profile=hosted_profile or "production",
        allow_dirty=allow_dirty,
    )


def _hosted_script_env(hosted: HostedPair) -> dict[str, str]:
    """Return a clean environment with the private repo root first on PYTHONPATH."""
    env = _clean_git_env()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{hosted.root}{os.pathsep}{existing}" if existing else str(hosted.root)
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_hosted_script(
    hosted: HostedPair, script: str, out: Path, core_sha: str, *extra: str
) -> None:
    """Have the private checkout's *script* write into *out* for this exact pair, or
    from its working tree when the build is a dirty one."""
    subprocess.run(
        [
            sys.executable,
            str(hosted.root / "scripts" / script),
            str(out),
            *extra,
            "--core-dir",
            str(REPO_ROOT),
            "--core-sha",
            core_sha,
            *(["--live"] if hosted.allow_dirty else ["--private-commit", hosted.sha]),
        ],
        check=True,
        cwd=hosted.root,
        env=_hosted_script_env(hosted),
    )


def _archive_from(repo: Path, commit: str, context: Path, *paths: str) -> None:
    """Extract `paths` at `commit` from `repo` into `context`."""
    blob = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit, *paths],
        check=True,
        capture_output=True,
        env=_clean_git_env(),
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        archive.extractall(context, filter="data")


def _record_hash(data: bytes) -> str:
    """Return a PEP 427 RECORD sha256 digest string for *data*."""
    encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
    return f"sha256={encoded.decode('ascii')}"


def _patch_hosted_wheels(stage: Path) -> None:
    """Rewrite the four hosted __main__ tails in staged wheels and update RECORD."""
    by_prefix: dict[str, dict[str, tuple[str, str]]] = {}
    for member, (prefix, expected, replacement) in _HOSTED_LAUNCHERS.items():
        by_prefix.setdefault(prefix, {})[member] = (expected, replacement)

    for prefix, targets in by_prefix.items():
        matches = sorted(stage.glob(f"{prefix}*.whl"))
        if len(matches) != 1:
            raise ValueError(f"expected one {prefix}*.whl in {stage}, found {matches}")
        wheel_path = matches[0]
        patched_members: dict[str, bytes] = {}
        tmp_wheel = wheel_path.with_suffix(".whl.tmp")
        with zipfile.ZipFile(wheel_path, "r") as src:
            names = set(src.namelist())
            missing = sorted(set(targets) - names)
            if missing:
                raise ValueError(
                    f"{wheel_path.name} missing launcher targets: {missing}"
                )
            record_names = [
                n for n in src.namelist() if n.endswith(".dist-info/RECORD")
            ]
            if len(record_names) != 1:
                raise ValueError(f"{wheel_path.name} missing dist-info/RECORD")
            record_name = record_names[0]
            with zipfile.ZipFile(
                tmp_wheel, "w", compression=zipfile.ZIP_DEFLATED
            ) as dst:
                for info in src.infolist():
                    raw = src.read(info.filename)
                    if info.filename == record_name:
                        continue
                    if info.filename in targets:
                        expected, replacement = targets[info.filename]
                        text = raw.decode("utf-8")
                        stripped = text.rstrip("\n")
                        if not stripped.endswith(expected):
                            raise ValueError(
                                f"{info.filename}: unexpected __main__ tail; "
                                "update _HOSTED_LAUNCHERS"
                            )
                        updated = stripped[: -len(expected)] + replacement + "\n"
                        raw = updated.encode("utf-8")
                        patched_members[info.filename] = raw
                    dst.writestr(info, raw)
                record_info = src.getinfo(record_name)
                rows = list(
                    csv.reader(src.read(record_name).decode("utf-8").splitlines())
                )
                new_rows: list[list[str]] = []
                for row in rows:
                    if row and row[0] in patched_members:
                        data = patched_members[row[0]]
                        new_rows.append([row[0], _record_hash(data), str(len(data))])
                    else:
                        new_rows.append(row)
                buf = io.StringIO()
                csv.writer(buf, lineterminator="\n").writerows(new_rows)
                dst.writestr(record_info, buf.getvalue().encode("utf-8"))
        tmp_wheel.replace(wheel_path)


def staged_alembic_head(migrations_dir: Path) -> str:
    """Return sorted effective Alembic heads from the assembled HEAD file."""
    head_file = migrations_dir / "HEAD"
    heads = sorted(
        line.strip()
        for line in head_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    if not heads:
        raise ValueError(f"no Alembic heads found in {head_file}")
    return ",".join(heads)


def _directory_digest(root: Path) -> str:
    """Hash every path, mode, symlink target and file byte under *root*."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        value = ""
        if path.is_symlink():
            value = os.readlink(path)
        elif path.is_file():
            with path.open("rb") as contents:
                value = hashlib.file_digest(contents, "sha256").hexdigest()
        digest.update(
            json.dumps((relative.as_posix(), path.lstat().st_mode, value)).encode()
        )
    return digest.hexdigest()


def _staged_inputs(context: Path, image: HostedImage) -> bytes:
    """Hash staged `image.inputs` under `context`, normalizing regular files."""
    use_norm = bool(image.normalize_input and image.normalized_inputs)
    prefixes = tuple(image.normalized_inputs)
    out: list[bytes] = []
    seen: set[str] = set()
    for rel in image.inputs:
        base = context / rel
        if not base.exists() and not base.is_symlink():
            continue
        paths = (
            [base] if base.is_symlink() or base.is_file() else sorted(base.rglob("*"))
        )
        for path in paths:
            if path.is_dir() and not path.is_symlink():
                continue
            rel_posix = path.relative_to(context).as_posix()
            if rel_posix in seen:
                continue
            seen.add(rel_posix)
            if path.is_symlink():
                target = os.readlink(path).encode("utf-8", errors="surrogateescape")
                digest = b"sym-" + hashlib.sha256(target).hexdigest().encode("ascii")
                mode = b"120000"
            else:
                raw = path.read_bytes()
                mode = b"100755" if os.access(path, os.X_OK) else b"100644"
                digest = hashlib.sha256(raw).hexdigest().encode("ascii")
                if use_norm and rel_posix.startswith(prefixes):
                    assert image.normalize_input is not None
                    normalized = image.normalize_input(rel_posix, raw)
                    if normalized is not None:
                        digest = b"norm-" + hashlib.sha256(
                            normalized
                        ).hexdigest().encode("ascii")
            out.append(
                mode + b" blob " + digest + b"\t" + rel_posix.encode("utf-8") + b"\0"
            )
    out.sort(key=lambda entry: entry.split(b"\t", 1)[1])
    return b"".join(out)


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
    """Export the control-plane's frozen requirements with their artifact hashes."""
    packages = [arg for name in CONTROL_PLANE_PACKAGES for arg in ("--package", name)]
    return subprocess.run(
        ["uv", *_EXPORT, *packages, *extra],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _runtime_ge_core_extras() -> tuple[str, ...]:
    """The ge-core extras services/api names in its dependency, sorted."""
    project = tomllib.loads(
        (REPO_ROOT / "services" / "api" / "pyproject.toml").read_text()
    )
    extras: set[str] = set()
    for raw in project["project"]["dependencies"]:
        requirement = Requirement(raw)
        if requirement.name == "ge-core":
            extras.update(requirement.extras)
    return tuple(sorted(extras))


def _stage_runtime(context: Path) -> None:
    """Stage the shared execution wheels, Harbor wheels and runtime requirements."""
    stage = context / "stage"
    stage.mkdir()
    stage_harbor_wheels(harbor_fork_pin(), stage)
    (stage / "requirements.txt").write_text(
        export_requirements(REPO_ROOT, extras=_runtime_ge_core_extras())
    )
    _stage_runner_code(context)


def _stage_control_plane(
    context: Path,
    *,
    source_commit: str | None = None,
    hosted: HostedPair | None = None,
) -> None:
    """Stage application wheels, requirements, app, contract metadata and CLIs;
    the shared runtime supplies execution and Harbor wheels."""
    stage = context / "stage"
    stage.mkdir()
    execution = set(execution_members(REPO_ROOT))
    for member in workspace_members(control_plane_export("--no-hashes")):
        if member in execution:
            continue
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
            cwd=REPO_ROOT / member,
            check=True,
        )
    if hosted is not None:
        _patch_hosted_wheels(stage)
    (stage / "requirements.txt").write_text(
        control_plane_export(
            "--no-emit-workspace",
            "--no-emit-package",
            "harbor",
            "--no-emit-package",
            "harbor-rewardkit",
        )
    )
    if hosted is None:
        _stage_app(context)
    else:
        _stage_app(context, source_commit=source_commit, hosted=hosted)
    # The Dockerfile copies team/, so an unpaired build stages it empty. Review finding
    # shown invalid: the private script's exit code says whether the wheel is there, and
    # Code rule 14 adds no second check here.
    team = context / "team"
    team.mkdir()
    if hosted is not None:
        _run_hosted_script(
            hosted, "stage_team_harness.py", team, _core_sha(source_commit)
        )
    _stage_runner_contract(context)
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


def _core_sha(source_commit: str | None) -> str:
    """The public commit a paired build names to the private scripts."""
    return (
        source_commit
        or subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )


def _stage_app(
    context: Path,
    *,
    source_commit: str | None = None,
    hosted: HostedPair | None = None,
) -> None:
    """WORKDIR: smoke ledger, plugins, migrations, and (when paired) hosted code."""
    app = context / "app"
    app.mkdir()
    if hosted is None:
        _archive(
            app,
            "scripts/temporal-dev.sh",
            "services/api/scripts",
            "services/api/migrations",
            "okf/research/gateway-smokes.json",
            "sandbox_image/shell.digest",
            *plugin_paths(),
        )
        return
    _archive(
        app,
        "scripts/temporal-dev.sh",
        "services/api/scripts",
        "services/api/alembic.ini",
        "okf/research/gateway-smokes.json",
        "sandbox_image/shell.digest",
        *plugin_paths(),
    )
    if hosted.allow_dirty:
        shutil.copytree(
            hosted.root / "ge_hosted",
            app / "ge_hosted",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for path in _HOSTED_BAKE_SCRIPTS:
            source = hosted.root / path
            if source.is_file():
                (app / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, app / path)
    else:
        _archive_from(hosted.root, hosted.sha, app, "ge_hosted")
        available = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(hosted.root),
                    "ls-tree",
                    "-r",
                    "--name-only",
                    "-z",
                    hosted.sha,
                    "--",
                    *_HOSTED_BAKE_SCRIPTS,
                ],
                check=True,
                capture_output=True,
                env=_clean_git_env(),
            )
            .stdout.decode()
            .split("\0")
        )
        paths = [path for path in _HOSTED_BAKE_SCRIPTS if path in available]
        if paths:
            _archive_from(hosted.root, hosted.sha, app, *paths)
    # Review finding shown invalid: running this script unsandboxed adds no trust,
    # because private main's writers can all write public main, whose scripts run
    # here the same way, and this step's environment carries only the read-only
    # workflow token.
    _run_hosted_script(
        hosted,
        "assemble_migrations.py",
        app,
        _core_sha(source_commit),
        "--repo-root",
        str(hosted.root),
    )


def _runner_contract() -> str:
    """The runner contract digest, refused when the lock export cannot name it."""
    contract = runner_contract_digest()
    if contract is None:
        raise ValueError("runner contract is unavailable")
    return contract


def _write_runner_contract(context: Path, contract: str) -> None:
    """Write the runner contract metadata that the staged context hashes."""
    out = context / "runner-code"
    out.mkdir(exist_ok=True)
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


def _stage_runner_contract(context: Path) -> None:
    """Write only the contract metadata; the shared runtime carries the wheels."""
    _write_runner_contract(context, _runner_contract())


def _stage_runner_code(context: Path) -> None:
    """The wheels batch VMs install, built from this commit: an image has
    no checkout for the worker to build them from."""
    contract = _runner_contract()
    out = context / "runner-code"
    out.mkdir()
    write_manifest(build_wheels(REPO_ROOT, out), out)
    _write_runner_contract(context, contract)


def _run_assemble_web_zero(
    context: Path, source_commit: str, hosted: HostedPair
) -> None:
    """Invoke the private checkout's assemble_web_zero.py into *context*."""
    _run_hosted_script(
        hosted,
        "assemble_web_zero.py",
        context,
        source_commit,
        "--profile",
        hosted.profile,
    )


_WEB_DOCS_JSON_DIR = "services/api/src/ge_api/docs_seed"


def _web_docs_inputs() -> tuple[str, ...]:
    """Direct guide JSON files under docs_seed/, excluding docs_seed/media/."""
    listed = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "ls-tree",
            "--name-only",
            "HEAD",
            f"{_WEB_DOCS_JSON_DIR}/",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    return tuple(sorted(path for path in listed if path.endswith(".json")))


def _stage_web(
    context: Path,
    *,
    source_commit: str | None = None,
    hosted: HostedPair | None = None,
) -> None:
    """The Next app, shared display sources and JSON, and pinned Node installer."""
    if hosted is None:
        _archive(context, *_WEB_INPUTS, *_web_docs_inputs())
        return
    core_sha = (
        source_commit
        or subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    _run_assemble_web_zero(context, core_sha, hosted)
    _archive(context, *_HOSTED_WEB_CORE_HELPERS)


_WEB_INPUTS = (
    "web",
    "services/zero/src",
    "packages/ge-cli-core/src/ge_cli_core/sensitive-key-policy.json",
    "packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json",
    "packages/plugins/run-analysis/tests/fixtures",
    "services/api/src/ge_api/docs_seed.json",
    "services/api/src/ge_api/docs_public.json",
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
    "images/web/reuse-port.cjs",
    "images/web/register.mjs",
)

#: Zero's manifest, lockfile, sources and Node pin; runtime/comment-stripped tag only.
_ZERO_INPUTS = (
    "services/zero/package.json",
    "services/zero/package-lock.json",
    "services/zero/src",
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
)


def _git_blobs(blobs: list[str]) -> dict[str, bytes]:
    """Read `blobs` from git's object store in one batch call."""
    if not blobs:
        return {}
    batch_in = "\n".join(blobs).encode() + b"\n"
    raw = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "--batch"],
        input=batch_in,
        check=True,
        capture_output=True,
    ).stdout
    contents: dict[str, bytes] = {}
    pos = 0
    for expected in blobs:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].decode().split()
        if len(header) != 3 or header[2] == "missing":
            raise ValueError(f"missing git blob {expected}")
        size = int(header[2])
        start = nl + 1
        contents[expected] = raw[start : start + size]
        pos = start + size + 1
    return contents


def _stage_zero(
    context: Path,
    *,
    source_commit: str | None = None,
    hosted: HostedPair | None = None,
) -> None:
    """Stage Zero's manifest, lockfile, sources and the pinned Node installer where
    its Dockerfile copies them."""
    if hosted is None:
        _archive(context, *_ZERO_INPUTS)
        return
    core_sha = (
        source_commit
        or subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    _run_assemble_web_zero(context, core_sha, hosted)
    _archive(context, *_HOSTED_ZERO_CORE_HELPERS)


def _plugin_pnpm_manifest() -> bytes:
    """Return the plugin stage's pnpm locator from the committed web manifest."""
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", "HEAD:web/package.json"],
        check=True,
        capture_output=True,
    )
    manifest = json.loads(result.stdout)
    locator = manifest.get("packageManager") if isinstance(manifest, dict) else None
    if not isinstance(locator, str):
        raise ValueError("web/package.json has no packageManager locator")
    return json.dumps({"packageManager": locator}).encode()


def _stage_plugin_run(context: Path) -> None:
    """Stage image pins, plugin definitions and the gate's Postgres starter."""
    _archive(context, *_PLUGIN_INPUTS, *plugin_paths())
    (context / "pnpm-package.json").write_bytes(_plugin_pnpm_manifest())


_PLUGIN_INPUTS = (
    ".nvmrc",
    ".bun-version",
    ".python-version",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
    "images/web/fetch_bun.py",
    "images/web/bun-releases.json",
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
    #: Direct Git archive inputs. Control-plane fingerprints its generated context.
    inputs: tuple[str, ...] = ()
    apt_packages: tuple[str, ...] = ()
    package_manager_manifest: Callable[[], bytes] | None = None
    normalized_inputs: tuple[str, ...] = ()
    normalize_input: Callable[[str, bytes], bytes | None] | None = None
    extra_inputs: Callable[[], tuple[str, ...]] | None = None
    combined: bool = False


IMAGES: dict[str, HostedImage] = {
    "runtime": HostedImage(
        "runtime",
        REPO_ROOT / "images" / "runtime" / "Dockerfile",
        _stage_runtime,
        apt_packages=("ca-certificates", "curl", "openssh-client"),
    ),
    "control-plane": HostedImage(
        "control-plane",
        REPO_ROOT / "images" / "control-plane" / "Dockerfile",
        _stage_control_plane,
        base="runtime",
        combined=True,
    ),
    "web": HostedImage(
        "web",
        REPO_ROOT / "images" / "web" / "Dockerfile",
        _stage_web,
        build_args=("NEXT_PUBLIC_GE_ZERO_URL",),
        inputs=_WEB_INPUTS,
        apt_packages=("ca-certificates",),
        extra_inputs=_web_docs_inputs,
        combined=True,
    ),
    "zero": HostedImage(
        "zero",
        REPO_ROOT / "services" / "zero" / "Dockerfile",
        _stage_zero,
        inputs=_ZERO_INPUTS,
        normalized_inputs=("services/zero/package.json", "services/zero/src/"),
        normalize_input=normalize_zero_input,
        combined=True,
    ),
    "plugin-run": HostedImage(
        "plugin-run",
        REPO_ROOT / "images" / "plugin-run" / "Dockerfile",
        _stage_plugin_run,
        base="runtime",
        inputs=_PLUGIN_INPUTS,
        apt_packages=("git", "jq", "make", "postgresql", "postgresql-contrib"),
        package_manager_manifest=_plugin_pnpm_manifest,
        extra_inputs=lambda: tuple(plugin_paths()),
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


def _listed_inputs(image: HostedImage) -> bytes:
    """Return canonical tree entries for `image.inputs`, normalizing selected paths."""
    paths = (
        *image.inputs,
        *(image.extra_inputs() if image.extra_inputs is not None else ()),
    )
    if not paths:
        return b""
    use_norm = bool(image.normalize_input and image.normalized_inputs)
    ls_cmd = ["git", "-C", str(REPO_ROOT), "ls-tree", "-r"] + (
        ["-z"] if use_norm else []
    )
    raw_tree = subprocess.run(
        [*ls_cmd, "HEAD", "--", *paths], check=True, capture_output=True
    ).stdout
    if not use_norm:
        return raw_tree
    assert image.normalize_input is not None
    prefixes = tuple(prefix.encode("ascii") for prefix in image.normalized_inputs)
    entries: list[tuple[bytes, bytes, bytes, bytes, bool]] = []
    for record in raw_tree.split(b"\0"):
        if not record:
            continue
        meta, raw_path = record.split(b"\t", 1)
        mode, obj_type, blob = meta.split()
        # Normalize only regular-file blobs (never 120000 symlinks or 160000 gitlinks).
        should_norm = (
            mode.startswith(b"100")
            and obj_type == b"blob"
            and raw_path.startswith(prefixes)
        )
        entries.append((mode, obj_type, blob, raw_path, should_norm))
    contents = _git_blobs(
        sorted({b.decode("ascii") for _, _, b, _, norm in entries if norm})
    )
    out: list[bytes] = []
    for mode, obj_type, blob, raw_path, should_norm in entries:
        digest = blob
        if should_norm:
            path_key = raw_path.decode("utf-8", errors="surrogateescape")
            normalized = image.normalize_input(path_key, contents[blob.decode("ascii")])
            if normalized is not None:
                digest = b"norm-" + hashlib.sha256(normalized).hexdigest().encode(
                    "ascii"
                )
        out.append(mode + b" " + obj_type + b" " + digest + b"\t" + raw_path + b"\0")
    return b"".join(out)


def content_version(
    image: HostedImage,
    offered: Mapping[str, str],
    *,
    extra: Mapping[str, str] | None = None,
    listed_override: bytes | None = None,
) -> str:
    """Hash the archived and checked-out files, resolved packages, and build inputs."""
    # `_archive` stages the inputs from HEAD, while buildx reads the Dockerfile and its
    # ignore file from the checkout, so an uncommitted edit to either names a new image.
    listed = _listed_inputs(image) if listed_override is None else listed_override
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
    if image.package_manager_manifest:
        digest.update(image.package_manager_manifest())
    if extra:
        digest.update(json.dumps(dict(extra), sort_keys=True).encode())
    return "content-" + digest.hexdigest()


def apt_fingerprint(image: HostedImage, base: str | None, program: bytes) -> str:
    """Resolve the package plan against the same pinned amd64 base as the build."""
    if base is None:
        base, _ = final_stage(image.dockerfile)
        if base == "${BASE}":
            match = re.search(r"^ARG BASE=(\S+)$", image.dockerfile.read_text(), re.M)
            base = match[1] if match else ""
    if not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", base):
        raise ValueError("Debian base digest is unavailable")
    command = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--platform",
        "linux/amd64",
        "--user",
        "0",
        "--entrypoint",
        "/bin/sh",
        base,
        "-s",
        "--",
        "fingerprint",
        *image.apt_packages,
    ]
    result = subprocess.run(command, input=program, capture_output=True, check=True)
    digest = result.stdout.decode().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Debian package fingerprint is unavailable")
    return digest


def control_plane_context(context: Path, source: str) -> tuple[str, str]:
    """Hash the staged files and the runner contract, excluding its source SHA."""
    metadata = json.loads((context / _RUNNER_METADATA).read_text())
    if not isinstance(metadata, dict):
        raise ValueError("invalid staged runner provenance")
    contract = metadata.get("contract")
    if (
        not isinstance(contract, str)
        or not contract
        or metadata.get("source_commit") != source
    ):
        raise ValueError("staged runner provenance is unavailable")
    digest = hashlib.sha256()
    for path in sorted(context.rglob("*")):
        relative = path.relative_to(context)
        value = ""
        if relative == _RUNNER_METADATA:
            value = json.dumps(
                {key: val for key, val in metadata.items() if key != "source_commit"},
                sort_keys=True,
            )
        elif path.is_symlink():
            value = os.readlink(path)
        elif path.is_file():
            with path.open("rb") as contents:
                value = hashlib.file_digest(contents, "sha256").hexdigest()
        digest.update(
            json.dumps((relative.as_posix(), path.lstat().st_mode, value)).encode()
        )
    return digest.hexdigest(), contract


def trusted_runner_source(source: str, head: str) -> bool:
    """Require that the recorded runner source is the release or its ancestor."""
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", source, head],
            cwd=REPO_ROOT,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _matched_record_row(
    path: Path,
    repository: str,
    tag: str,
    head: str,
    runner_contract: str | None,
    *,
    hosted: HostedPair | None = None,
    alembic_head: str | None = None,
) -> dict[str, Any] | None:
    """Return the single verified Build record row matching *tag*, or None."""
    try:
        rows = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    matches = [row for row in rows if isinstance(row, dict) and row.get("tag") == tag]
    if len(matches) != 1:
        return None
    row = matches[0]
    ref, source = row.get("ref"), row.get("build_source")
    prefix = f"{repository}@sha256:"
    if (
        not isinstance(ref, str)
        or not ref.startswith(prefix)
        or not re.fullmatch(r"[0-9a-f]{64}", ref.removeprefix(prefix))
        or not isinstance(source, str)
        or not re.fullmatch(r"[0-9a-f]{40}", source)
    ):
        return None
    if runner_contract and (
        row.get("runner_contract") != runner_contract
        or not trusted_runner_source(source, head)
    ):
        return None
    if hosted is not None:
        priv_source = row.get("build_private_commit")
        if (
            row.get("hosted_profile") != hosted.profile
            or not isinstance(priv_source, str)
            or not _HEX40.fullmatch(priv_source)
        ):
            return None
        if alembic_head is not None and row.get("alembic_head") != alembic_head:
            return None
    elif row.get("hosted_profile") is not None:
        return None
    return row


def recorded_build(
    path: Path,
    repository: str,
    tag: str,
    head: str,
    runner_contract: str | None,
    *,
    hosted: HostedPair | None = None,
    alembic_head: str | None = None,
) -> tuple[str, str] | None:
    """Find the digest and original source for these inputs in the verified record."""
    row = _matched_record_row(
        path,
        repository,
        tag,
        head,
        runner_contract,
        hosted=hosted,
        alembic_head=alembic_head,
    )
    if row is None:
        return None
    return str(row["ref"]), str(row["build_source"])


def _stage_image(
    image: HostedImage,
    context: Path,
    source_commit: str,
    hosted: HostedPair | None,
) -> None:
    """Run *image*'s staging hook, forwarding paired metadata only when combined."""
    if hosted is None:
        image.stage(context)
        return
    if image.repository == "control-plane":
        _stage_control_plane(context, source_commit=source_commit, hosted=hosted)
    elif image.repository == "web":
        _stage_web(context, source_commit=source_commit, hosted=hosted)
    elif image.repository == "zero":
        _stage_zero(context, source_commit=source_commit, hosted=hosted)
    else:
        image.stage(context)


def prepare_debian_content(
    image: HostedImage,
    context: Path,
    source_commit: str,
    environment: Mapping[str, str],
    base_ref: str | None,
    apt_program: bytes,
    *,
    hosted: HostedPair | None = None,
) -> tuple[str | None, str | None, str | None, bool]:
    """Resolve the content version, package plan, runner contract and staged context."""
    apt_digest: str | None = None
    extra = {**environment}
    if hosted is not None:
        extra["hosted_profile"] = hosted.profile
    if image.apt_packages:
        try:
            apt_digest = apt_fingerprint(image, base_ref, apt_program)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(
                f"{image.repository}: unresolved inputs; building ({exc})",
                file=sys.stderr,
            )
            return None, None, None, False
        extra.update(
            {
                "apt": apt_digest,
                "apt_packages": " ".join(image.apt_packages),
                "apt_program": hashlib.sha256(apt_program).hexdigest(),
            }
        )
    if base_ref:
        extra["base"] = base_ref
    staged = (not image.inputs) or (hosted is not None)
    if staged:
        _stage_image(image, context, source_commit, hosted)
    runner_contract = None
    try:
        listed_override: bytes | None = None
        if staged and not image.inputs:
            extra["context"], runner_contract = control_plane_context(
                context, source_commit
            )
        elif staged:
            extra["context"] = _directory_digest(context)
            listed_override = b""
        version = content_version(
            image, {}, extra=extra, listed_override=listed_override
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            f"{image.repository}: missing fingerprint; building ({exc})",
            file=sys.stderr,
        )
        version = None
    return version, apt_digest, runner_contract, staged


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
    apt_digest: str | None = None,
    base_ref: str | None = None,
    hosted_profile: str | None = None,
) -> list[str]:
    """The buildx command for *image* at *tag*, and at *release* when given, pushing
    or loading it; each *offered* SHA-256 goes to the `apk fetch` step it names."""
    # Layers after the version ARG rerun when the content tag changes.
    if image.apt_packages or image.inputs or image.base:
        version = f"GE_CONTENT_VERSION={tag.rsplit(':', 1)[1]}"
    else:
        version = f"GE_SOURCE_COMMIT={source_commit}"
    if image.inputs and not image.apt_packages:
        # Each `apk fetch` step refuses a build without its file's SHA-256, so a command
        # lacking one is refused here rather than inside buildx.
        missing = set(final_stage(image.dockerfile)[1]) - set(offered or {})
        if missing:
            raise ValueError(f"no SHA-256 for {', '.join(sorted(missing))}")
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
    base = base_ref or base_tag(image, tag)
    if base is not None:
        command += ["--build-arg", f"BASE={base}"]
    for package, sha in (offered or {}).items():
        command += ["--build-arg", f"{digest_arg(package)}={sha}"]
    if image.apt_packages:
        command += ["--build-arg", "GE_APT_PACKAGES=" + " ".join(image.apt_packages)]
        if apt_digest:
            command += ["--build-arg", f"GE_APT_PLAN_SHA256={apt_digest}"]
    if hosted_profile and image.repository == "control-plane":
        command += ["--build-arg", f"GE_HOSTED_PROFILE={hosted_profile}"]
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


def _identity_exact_pins() -> dict[str, Version]:
    """Return exact == pins declared by packages/ge-cloud-run-identity."""
    pyproject = (
        REPO_ROOT / "packages" / "ge-cloud-run-identity" / "pyproject.toml"
    ).read_text(encoding="utf-8")
    deps = tomllib.loads(pyproject)["project"]["dependencies"]
    pins: dict[str, Version] = {}
    for raw in deps:
        req = Requirement(raw)
        for spec in req.specifier:
            if spec.operator == "==":
                pins[canonicalize_name(req.name)] = Version(spec.version)
    return pins


def _requirement_blocks(text: str) -> list[tuple[str, str, str]]:
    """Split a hashed uv export into (canonical_name, marker, block) entries."""
    blocks: list[list[str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("--hash="):
            if blocks:
                blocks[-1].append(raw)
            continue
        if line.startswith("-"):
            raise ValueError(f"unsupported requirement option: {line}")
        blocks.append([raw])
    parsed: list[tuple[str, str, str]] = []
    for lines in blocks:
        spec = lines[0].rstrip("\\").strip()
        req = Requirement(spec)
        marker = str(req.marker) if req.marker else ""
        parsed.append((canonicalize_name(req.name), marker, "\n".join(lines)))
    return parsed


def _pinned_version(block: str) -> Version:
    """Extract the exact == version from a requirement block."""
    req = Requirement(block.splitlines()[0].rstrip("\\").strip())
    for spec in req.specifier:
        if spec.operator == "==":
            return Version(spec.version)
    raise ValueError(f"requirement is not pinned with ==: {req}")


def merge_hashed_requirements(
    public_text: str,
    private_text: str,
    *,
    exact_pins: Mapping[str, Version] | None = None,
) -> str:
    """Merge two exports, unioning markers across them and enforcing pins."""
    pins = _identity_exact_pins() if exact_pins is None else exact_pins
    selected: dict[str, tuple[Requirement, Version, list[str]]] = {}
    for text in (public_text, private_text):
        seen: dict[str, Marker | None] = {}
        for name, _, block in _requirement_blocks(text):
            version = _pinned_version(block)
            if name in pins and version != pins[name]:
                raise ValueError(f"pin mismatch for {name}: {version} != {pins[name]}")
            lines = [ln.rstrip("\\").strip() for ln in block.splitlines()]
            req, hashes = Requirement(lines[0]), list(dict.fromkeys(lines[1:]))
            if name in seen and seen[name] != req.marker:
                m0, m1 = str(seen[name] or ""), str(req.marker or "")
                raise ValueError(f"conflicting markers for {name}: {m0!r} vs {m1!r}")
            already_seen, seen[name] = name in seen, req.marker
            if name not in selected:
                selected[name] = (req, version, hashes)
                continue
            prev_req, prev_version, prev_hashes = selected[name]
            pm, cm = prev_req.marker, req.marker
            if not already_seen and pm != cm:
                pm = None if None in (pm, cm) else Marker(f"({pm}) or ({cm})")
            extras = prev_req.extras | req.extras
            # Review finding, invalid: one caller/target (linux/amd64 CPython
            # gateway image) holds one version, and pip resolves deps without
            # --no-deps so conflicts fail before shipping; higher pin matches
            # main's existing rule.
            if version > prev_version:
                prev_req, prev_version, prev_hashes = req, version, hashes
            elif version == prev_version:
                prev_hashes = list(dict.fromkeys([*prev_hashes, *hashes]))
            prev_req.extras, prev_req.marker = extras, pm
            selected[name] = (prev_req, prev_version, prev_hashes)
    blocks = [
        " \\\n    ".join([str(r), *h]) for _, (r, _, h) in sorted(selected.items())
    ]
    return "\n".join(blocks) + "\n"


def _temp_context(prefix: str) -> tempfile.TemporaryDirectory[str]:
    """Create the single temporary build context directory removed on exit."""
    return tempfile.TemporaryDirectory(prefix=prefix)


def _sandbox_gateway_content_tag(repository: str, context: Path) -> str:
    """Hash the staged gateway context so unchanged app builds reuse its digest."""
    return f"{repository}:content-{_directory_digest(context)}"


def _build_sandbox_gateway(args: argparse.Namespace, source_commit: str) -> int:
    """Build and optionally push the standalone sandbox-gateway image."""
    if args.hosted_dir is None:
        raise SystemExit("--hosted-dir is required for sandbox-gateway")
    try:
        paired = resolve_hosted_pair(
            args.hosted_dir,
            args.hosted_sha,
            args.hosted_profile,
            allow_dirty=args.allow_dirty,
        )
    except DirtyCheckout as exc:
        raise SystemExit(str(exc)) from exc
    assert paired is not None
    repository = f"{args.registry.rstrip('/')}/sandbox-gateway"
    version = args.image_version or f"{source_commit[:12]}-{paired.sha[:12]}"
    release_tag = f"{repository}:{version}"
    dockerfile = paired.root / "ge_hosted" / "sandbox_gateway" / "Dockerfile"
    public_reqs = subprocess.run(
        [
            "uv",
            *_EXPORT,
            "--package",
            "ge-cloud-run-identity",
            "--no-emit-package",
            "ge-cloud-run-identity",
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    private_reqs = subprocess.run(
        ["uv", *_EXPORT, "--only-group", "gateway"],
        cwd=paired.root,
        check=True,
        capture_output=True,
        text=True,
        env=_clean_git_env(),
    ).stdout
    with _temp_context("sandbox-gateway-ctx-") as tmp:
        context = Path(tmp)
        stage = context / "stage"
        stage.mkdir()
        (stage / "requirements.txt").write_text(
            merge_hashed_requirements(public_reqs, private_reqs)
        )
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
            cwd=REPO_ROOT / "packages" / "ge-cloud-run-identity",
            check=True,
        )
        wheels = sorted(stage.glob("ge_cloud_run_identity-*.whl"))
        if len(wheels) != 1:
            raise SystemExit("expected one ge-cloud-run-identity wheel")
        if paired.allow_dirty:
            dst = context / "ge_hosted"
            dst.mkdir()
            shutil.copy2(paired.root / "ge_hosted" / "__init__.py", dst / "__init__.py")
            shutil.copytree(
                paired.root / "ge_hosted" / "sandbox_gateway",
                dst / "sandbox_gateway",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        else:
            _archive_from(
                paired.root,
                paired.sha,
                context,
                "ge_hosted/__init__.py",
                "ge_hosted/sandbox_gateway",
            )
        tag = _sandbox_gateway_content_tag(repository, context)
        if args.print_only:
            print(json.dumps({"tag": tag, "dockerfile": str(dockerfile)}, indent=2))
            return 0
        matched_row: dict[str, Any] | None = None
        if args.reuse and args.build_record is not None:
            matched_row = _matched_record_row(
                args.build_record, repository, tag, source_commit, None, hosted=paired
            )
        legacy = args.build_record is None
        if args.reuse and not args.no_push and (matched_row is not None or legacy):
            held = pushed_reference(tag)
            if held is not None and (
                legacy or (matched_row is not None and held == matched_row["ref"])
            ):
                if release_tag != tag:
                    add_tag(held, release_tag)
                print(f"reused {held}")
                _print_record(
                    args,
                    tag,
                    held,
                    source_commit,
                    build_source=(
                        str(matched_row["build_source"])
                        if matched_row is not None
                        else source_commit
                    ),
                    paired=paired,
                    build_private_commit=(
                        str(matched_row["build_private_commit"])
                        if matched_row is not None
                        else None
                    ),
                )
                return 0
        command = [
            "docker",
            "buildx",
            "build",
            "--platform",
            "linux/amd64",
            "--tag",
            tag,
            *(["--tag", release_tag] if release_tag != tag else []),
            "--file",
            str(dockerfile),
            "--build-arg",
            f"GE_CLOUD_RUN_IDENTITY_WHEEL={wheels[0].name}",
            "--build-arg",
            f"GE_SOURCE_COMMIT={paired.sha}",
        ]
        if not args.no_push:
            command += ["--metadata-file", str(context / "metadata.json"), "--push"]
        else:
            command.append("--load")
        command.append(str(context))
        print(shlex.join(command), flush=True)
        status = (
            subprocess.call(command)
            if sys.stderr.isatty()
            else subprocess.call([str(RETRY_NETWORK), "--stream", *command])
        )
        if status != 0:
            return status
        if args.no_push:
            print(f"loaded {tag}")
            return 0
        pushed = digest_from_metadata(context / "metadata.json", tag)
        if pushed is None:
            raise SystemExit(f"pushed {tag} but buildx reported no digest")
        print(f"pushed {pushed}")
        _print_record(args, tag, pushed, source_commit, paired=paired)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Build an image or retag a digest authorized for reuse."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", choices=[*sorted(IMAGES), "sandbox-gateway"])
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
    parser.add_argument(
        "--build-record", type=Path, help="verified previous Build record"
    )
    parser.add_argument("--base-ref", help="release base digest produced by this Build")
    parser.add_argument(
        "--hosted-dir",
        type=Path,
        default=None,
        help="Optional private hosted checkout for combined images.",
    )
    parser.add_argument(
        "--hosted-sha",
        default=None,
        help="Exact 40-hex commit SHA to stage from --hosted-dir.",
    )
    parser.add_argument(
        "--hosted-profile",
        default=None,
        help="Hosted feature profile (default: production when --hosted-dir is set).",
    )
    args = parser.parse_args(argv)

    if args.image == "sandbox-gateway":
        source_commit = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not args.print_only:
            try:
                _refuse_if_dirty(allow_dirty=args.allow_dirty)
            except DirtyCheckout as exc:
                raise SystemExit(str(exc)) from exc
        return _build_sandbox_gateway(args, source_commit)

    image = IMAGES[args.image]
    if args.base_ref is not None and not image.base:
        parser.error("--base-ref requires an image with a release base")
    source_commit = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    # Refusing first keeps a dirty build from reading the registry or package indexes.
    if not args.print_only:
        try:
            _refuse_if_dirty(allow_dirty=args.allow_dirty)
        except DirtyCheckout as exc:
            raise SystemExit(str(exc)) from exc
    paired: HostedPair | None = None
    if image.combined and args.hosted_dir is not None:
        try:
            paired = resolve_hosted_pair(
                args.hosted_dir,
                args.hosted_sha,
                args.hosted_profile,
                allow_dirty=args.allow_dirty,
            )
        except DirtyCheckout as exc:
            raise SystemExit(str(exc)) from exc
    repository = f"{args.registry}/{image.repository}"
    default_version = (
        f"{source_commit[:12]}-{paired.sha[:12]}"
        if paired is not None
        else source_commit[:12]
    )
    # PR 4420 finding 5024406562 was invalid. Paired Deploy uses digests
    # from the Build record Migrate selected and skips the SHA tag lookup.
    commit_tag = f"{repository}:{args.image_version or default_version}"
    public_commit_tag = f"{repository}:{args.image_version or source_commit[:12]}"
    uses_commit_tag = bool(
        args.image_version or image.apt_packages or image.base or paired is not None
    )
    # Review (Code 14) invalid: main's plugin-run already took this commit-tag fast
    # return; a moved base changes its content tag (extra["base"]) so a Build rerun
    # rebuilds derived images. Reuse is existing behavior, not a new deploy gate.
    # Paired builds (paired is set) never take this public-only shortcut.
    if (
        paired is None
        and args.build_record is None
        and uses_commit_tag
        and args.reuse
        and not args.print_only
        and (held := pushed_reference(commit_tag))
    ):
        print(f"reused {held}")
        _print_record(args, commit_tag, held, source_commit)
        return 0
    tag = commit_tag
    offered: dict[str, str] = {}
    if image.inputs and not image.apt_packages and paired is None:
        offered = offered_files(image)
        tag = f"{repository}:{content_version(image, offered)}"
    if args.print_only and paired is None:
        print(json.dumps({"tag": tag, "dockerfile": str(image.dockerfile)}, indent=2))
        return 0

    with _temp_context(f"{image.repository}-ctx-") as tmp:
        context = Path(tmp)
        push = not args.no_push
        apt_digest = None
        base_ref = args.base_ref
        runner_contract = None
        alembic_head: str | None = None
        staged = False
        zero_listed: bytes | None = None
        apt_program = (
            (REPO_ROOT / _APT_PROGRAM).read_bytes() if image.apt_packages else b""
        )
        environment = {name: os.environ.get(name, "") for name in image.build_args}
        if image.inputs and not image.apt_packages and paired is not None:
            offered = offered_files(image)
            _stage_image(image, context, source_commit, paired)
            staged = True
            zero_listed = _staged_inputs(context, image)
            tag = f"{repository}:" + content_version(
                image,
                offered,
                extra={"hosted_profile": paired.profile},
                listed_override=zero_listed,
            )
            if args.print_only:
                print(
                    json.dumps(
                        {"tag": tag, "dockerfile": str(image.dockerfile)}, indent=2
                    )
                )
                return 0
        elif args.print_only:
            print(
                json.dumps({"tag": tag, "dockerfile": str(image.dockerfile)}, indent=2)
            )
            return 0
        if (image.apt_packages or image.base) and push:
            if base_release := base_tag(image, public_commit_tag):
                if base_ref is not None:
                    expected_base = f"{base_release.rsplit(':', 1)[0]}@sha256:"
                    if not base_ref.startswith(expected_base) or not re.fullmatch(
                        r"[0-9a-f]{64}", base_ref.removeprefix(expected_base)
                    ):
                        raise SystemExit(f"invalid {image.base} build digest")
                elif args.build_record is None:
                    base_ref = pushed_reference(base_release)
                if base_ref is None:
                    raise SystemExit(f"{image.base} release digest is unavailable")
            if paired is None:
                version, apt_digest, runner_contract, staged = prepare_debian_content(
                    image, context, source_commit, environment, base_ref, apt_program
                )
            else:
                version, apt_digest, runner_contract, staged = prepare_debian_content(
                    image,
                    context,
                    source_commit,
                    environment,
                    base_ref,
                    apt_program,
                    hosted=paired,
                )
            if version:
                tag = f"{repository}:{version}"
        elif not push and base_ref is None and paired is not None and image.base:
            base_ref = base_tag(image, public_commit_tag)
        if paired is not None and image.repository == "control-plane":
            if not staged:
                _stage_image(image, context, source_commit, paired)
                staged = True
            # PR 4420 finding 5024406571 was invalid. Paired Deploy takes
            # alembic_head from this selected Build row, skipping public assembly.
            alembic_head = staged_alembic_head(
                context / "app" / "services" / "api" / "migrations"
            )

        release = commit_tag if tag != commit_tag and uses_commit_tag else None
        matched_row: dict[str, Any] | None = None
        if args.reuse and args.build_record is not None and tag != commit_tag:
            matched_row = _matched_record_row(
                args.build_record,
                repository,
                tag,
                source_commit,
                runner_contract,
                hosted=paired,
                alembic_head=alembic_head,
            )
        # Build checks an independent record. Zero's standalone reuse predates it.
        legacy = (
            args.build_record is None
            and not image.apt_packages
            and not image.base
            and (tag != commit_tag or not uses_commit_tag)
        )
        if args.reuse and (matched_row is not None or legacy):
            try:
                pushed = pushed_reference(tag)
            except (
                KeyError,
                OSError,
                ValueError,
                subprocess.SubprocessError,
                SystemExit,
            ) as exc:
                if legacy:
                    raise
                print(
                    f"{image.repository}: content lookup failed; building ({exc})",
                    file=sys.stderr,
                )
                pushed = None
                tag, release = commit_tag, None
            if pushed is not None and (
                legacy or (matched_row is not None and pushed == matched_row["ref"])
            ):
                if release:
                    add_tag(pushed, release)
                print(f"reused {pushed}")
                _print_record(
                    args,
                    tag,
                    pushed,
                    source_commit,
                    build_source=(
                        str(matched_row["build_source"])
                        if matched_row is not None
                        else source_commit
                    ),
                    runner_contract=runner_contract,
                    paired=paired,
                    build_private_commit=(
                        str(matched_row["build_private_commit"])
                        if matched_row is not None and paired is not None
                        else None
                    ),
                    alembic_head=alembic_head,
                )
                return 0

        if not staged:
            _stage_image(image, context, source_commit, paired)
        if image.apt_packages:
            apt_target = context / _APT_PROGRAM
            apt_target.parent.mkdir(parents=True, exist_ok=True)
            apt_target.write_bytes(apt_program)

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
                apt_digest=apt_digest,
                base_ref=base_ref,
                build_environment=environment,
                hosted_profile=paired.profile if paired is not None else None,
            )
            print(shlex.join(command), flush=True)
            if sys.stderr.isatty():
                return subprocess.call(command)
            return subprocess.call([str(RETRY_NETWORK), "--stream", *command])

        displaced = local_image_id(tag) if push else None
        status = build(tag, offered)
        # The Dockerfile refuses a file Alpine replaced after the tag was named, so one
        # more build installs the new file under its own tag; any other failure stands.
        # Review note (PR 2111): this is one rebuild for one observed change, not a cap
        # on a retry loop (Code rule 12); a loop would re-read Alpine's index until it
        # settled, which is the polling Code rule 10 forbids.
        if status != 0 and offered and (again := offered_files(image)) != offered:
            extra_zero = (
                {"hosted_profile": paired.profile} if paired is not None else None
            )
            tag = f"{repository}:" + content_version(
                image, again, extra=extra_zero, listed_override=zero_listed
            )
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
        _print_record(
            args,
            tag,
            pushed,
            source_commit,
            runner_contract=runner_contract,
            paired=paired,
            alembic_head=alembic_head,
        )
    return 0


def _print_record(
    args: argparse.Namespace,
    tag: str,
    ref: str,
    commit: str,
    *,
    build_source: str | None = None,
    runner_contract: str | None = None,
    paired: HostedPair | None = None,
    build_private_commit: str | None = None,
    alembic_head: str | None = None,
) -> None:
    """Print the release result and retain provenance in Build mode."""
    if args.json:
        # The Deploy workflow reads this line into the release payload (KTD9).
        row = {"image": args.image, "tag": tag, "ref": ref, "commit": commit}
        if args.build_record is not None:
            row["build_source"] = build_source or commit
            if runner_contract is not None:
                row["runner_contract"] = runner_contract
        if paired is not None:
            row["private_commit"] = paired.sha
            row["hosted_profile"] = paired.profile
            if args.build_record is not None:
                row["build_private_commit"] = build_private_commit or paired.sha
            if alembic_head is not None:
                row["alembic_head"] = alembic_head
        print(json.dumps(row))


if __name__ == "__main__":
    sys.exit(main())
