"""Run hosted pair checks for private and public pre-push hooks."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ZERO_SHA = "0" * 40
#: Core source roots placed on MYPYPATH when type-checking the private repo.
_CORE_MYPY_ROOTS: tuple[str, ...] = (
    "packages/ge-cli-core/src",
    "packages/ge-cloud-run-identity/src",
    "packages/ge-core/src",
    "services/api/src",
    "services/worker/src",
)
#: Public paths that can affect the private hosted layer (stated once).
HOSTED_COUPLED_PREFIXES: tuple[str, ...] = (
    "packages/ge-core/",
    "packages/ge-cli-core/",
    "packages/ge-cloud-run-identity/",
    "services/api/",
    "services/worker/",
    "services/zero/",
    "web/",
    "scripts/build_hosted_image.py",
    "scripts/hosted_image_plugins.py",
    "scripts/test_hosted_pair.py",
    "images/control-plane/Dockerfile",
    "images/web/Dockerfile",
    "pyproject.toml",
    "uv.lock",
)


def _clean_git_env() -> dict[str, str]:
    """Return os.environ stripped of repo-local Git variables."""
    local_vars = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    blocked = set(local_vars)
    return {k: v for k, v in os.environ.items() if k not in blocked}


def is_hosted_coupled(path: str) -> bool:
    """Return whether public *path* matches HOSTED_COUPLED_PREFIXES."""
    return any(
        path == prefix or (prefix.endswith("/") and path.startswith(prefix))
        for prefix in HOSTED_COUPLED_PREFIXES
    )


def _read_path_groups(paths_file: Path) -> list[tuple[str | None, list[str]]]:
    """Read (sha, paths) groups from run_touched_tests JSON v2 or plain lines."""
    raw = paths_file.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        return [(None, lines)] if lines else []
    if isinstance(payload, dict) and isinstance(payload.get("groups"), list):
        groups: list[tuple[str | None, list[str]]] = []
        for group in payload["groups"]:
            if not isinstance(group, dict) or not isinstance(group.get("paths"), list):
                continue
            sha = group.get("sha") if isinstance(group.get("sha"), str) else None
            paths = [p for p in group["paths"] if isinstance(p, str)]
            if paths:
                groups.append((sha, paths))
        return groups
    return []


def _run_private_suite(
    check_dir: Path,
    hosted_dir: Path,
    core_dir: Path,
    *,
    core_uv_env: dict[str, str] | None = None,
) -> int:
    """Check the private tree against *core_dir*, with web lint when provided."""
    env = _clean_git_env()
    env["SE_CORE_DIR"] = str(core_dir)
    ruff_env = {k: v for k, v in env.items() if k != "UV_PROJECT_ENVIRONMENT"}
    core_env = {**env, **(core_uv_env or {})}
    mypy_env = {
        **core_env,
        "MYPYPATH": ":".join(str(core_dir / rel) for rel in _CORE_MYPY_ROOTS),
    }
    commands: tuple[tuple[list[str], dict[str, str]], ...] = (
        (["uv", "run", "--project", str(hosted_dir), "ruff", "check", "."], ruff_env),
        (["uv", "run", "--project", str(core_dir), "--frozen", "mypy"], mypy_env),
        (["uv", "run", "--project", str(core_dir), "--frozen", "pytest"], core_env),
    )
    lint_script = check_dir / "scripts/lint_hosted_web.py"
    if lint_script.is_file():
        commands += (([sys.executable, str(lint_script)], core_env),)
    for cmd, cmd_env in commands:
        result = subprocess.run(cmd, cwd=check_dir, env=cmd_env, check=False)
        if result.returncode != 0:
            return result.returncode
    return 0


def _run_private_side(hosted_dir: Path, core_dir: Path) -> int:
    """Verify every unique non-deletion commit pushed from the private repository."""
    env = _clean_git_env()
    seen: list[str] = []
    for line in sys.stdin:
        parts = line.split()
        if len(parts) < 2:
            continue
        local_sha = parts[1]
        if local_sha == ZERO_SHA or local_sha in seen:
            continue
        seen.append(local_sha)
    if not seen:
        return 0

    head_proc = subprocess.run(
        ["git", "-C", str(hosted_dir), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
    is_dirty = bool(
        subprocess.run(
            ["git", "-C", str(hosted_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout.strip()
    )

    for sha in seen:
        if sha == head_sha and not is_dirty:
            status = _run_private_suite(hosted_dir, hosted_dir, core_dir)
        else:
            with tempfile.TemporaryDirectory(prefix="se-prepush-snap-") as tmp:
                snap = Path(tmp)
                blob = subprocess.run(
                    ["git", "-C", str(hosted_dir), "archive", "--format=tar", sha],
                    check=True,
                    capture_output=True,
                    env=env,
                ).stdout
                with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
                    archive.extractall(snap, filter="data")
                status = _run_private_suite(snap, hosted_dir, core_dir)
        if status != 0:
            return status
    return 0


def _run_public_side(hosted_dir: Path, core_dir: Path, paths_file: Path | None) -> int:
    """Run the private suite for each pushed public group touching coupled paths."""
    if not (hosted_dir / ".git").exists():
        print("test_hosted_pair: .hosted/ not present; skipping hosted pair checks")
        return 0
    groups = _read_path_groups(paths_file) if paths_file is not None else []
    coupled = [
        (sha, paths)
        for sha, paths in groups
        if any(is_hosted_coupled(path) for path in paths)
    ]
    if not coupled:
        print(
            "test_hosted_pair: no hosted-coupled public path changed; "
            "skipping hosted pair checks"
        )
        return 0
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    for sha, _paths in coupled:
        if sha is None:
            status = _run_private_suite(hosted_dir, hosted_dir, core_dir)
        else:
            from run_touched_tests import (
                _pushed_tree,
                _working_directory,
                bound_environment,
            )

            with _working_directory(core_dir), _pushed_tree(sha) as tree:
                status = _run_private_suite(
                    hosted_dir,
                    hosted_dir,
                    tree,
                    core_uv_env=bound_environment(tree),
                )
        if status != 0:
            return status
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entrypoint shared by the private and public pre-push hooks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--side",
        choices=("private", "public"),
        default="private",
        help="Which repository's pre-push hook invoked this runner.",
    )
    parser.add_argument(
        "--core-dir",
        type=Path,
        default=None,
        help="Public repository checkout (defaults to SE_CORE_DIR or script root).",
    )
    parser.add_argument(
        "--hosted-dir",
        type=Path,
        default=None,
        help="Private checkout (defaults to SE_HOSTED_DIR or <core>/.hosted).",
    )
    parser.add_argument(
        "--paths-file",
        type=Path,
        default=None,
        help="Changed public paths manifest from scripts/run_touched_tests.py.",
    )
    parser.add_argument(
        "git_args", nargs="*", help="Forwarded pre-push hook arguments."
    )
    args = parser.parse_args(argv)

    core_raw = args.core_dir or os.environ.get("SE_CORE_DIR")
    core_dir = (
        Path(core_raw).resolve() if core_raw else Path(__file__).resolve().parents[1]
    )
    hosted_raw = args.hosted_dir or os.environ.get("SE_HOSTED_DIR")
    hosted_dir = (
        Path(hosted_raw).resolve() if hosted_raw else (core_dir / ".hosted").resolve()
    )
    if args.side == "public":
        return _run_public_side(hosted_dir, core_dir, args.paths_file)
    return _run_private_side(hosted_dir, core_dir)


if __name__ == "__main__":
    raise SystemExit(main())
