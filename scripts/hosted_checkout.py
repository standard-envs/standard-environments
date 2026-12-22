"""Clone and verify the optional private hosted checkout under `.hosted/`."""

from __future__ import annotations

import argparse
import functools
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DIRECTORY = ".hosted"
DEFAULT_REPOSITORY = "https://github.com/standard-envs/standard-environments-cloud.git"

CommandRunner = Callable[[Sequence[str], Path | None], subprocess.CompletedProcess[str]]


class HostedCheckoutError(RuntimeError):
    """Raised when the hosted checkout or its Git boundary cannot be verified."""


@dataclass(frozen=True)
class HostedRoots:
    """The public and hosted Git roots of one checkout."""

    public_root: Path
    hosted_root: Path


def _repo_root() -> Path:
    """Return the root directory of the public checkout."""
    return Path(__file__).resolve().parents[1]


def default_hosted_dir(repo_root: Path | None = None) -> Path:
    """Return the default `.hosted/` directory inside the public checkout."""
    root = repo_root if repo_root is not None else _repo_root()
    return root.expanduser().resolve() / DEFAULT_DIRECTORY


def _unresolved_absolute(path: Path) -> Path:
    """Return an absolute path without following a final symlink."""
    expanded = path.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    return Path(os.path.normpath(str(expanded)))


@functools.cache
def _git_local_env_vars() -> frozenset[str]:
    """Return repository-local Git environment variable names to clear."""
    result = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise HostedCheckoutError(f"git rev-parse --local-env-vars failed: {detail}")
    return frozenset(
        line.strip() for line in result.stdout.splitlines() if line.strip()
    )


def _run_cmd(
    argv: Sequence[str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command without repository-local Git variables."""
    local = _git_local_env_vars()
    env = {key: value for key, value in os.environ.items() if key not in local}
    return subprocess.run(
        list(argv),
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def _require_ok(
    runner: CommandRunner, argv: Sequence[str], *, cwd: Path | None = None
) -> str:
    """Run a command and raise HostedCheckoutError when it fails."""
    result = runner(argv, cwd)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise HostedCheckoutError(f"{' '.join(argv)} failed: {detail}")
    return result.stdout.strip()


def _git_root(path: Path, *, runner: CommandRunner, label: str) -> Path:
    """Return the top-level Git root that owns *path*."""
    output = _require_ok(runner, ["git", "rev-parse", "--show-toplevel"], cwd=path)
    if not output:
        raise HostedCheckoutError(f"{label} has no Git root")
    return Path(output).resolve()


def _public_root(repo_root: Path, *, runner: CommandRunner) -> Path:
    """Return *repo_root* after confirming it is its own Git root."""
    outer = _git_root(repo_root, runner=runner, label="public checkout")
    expected = repo_root.resolve()
    if outer != expected:
        raise HostedCheckoutError(f"public checkout root {outer} is not {expected}")
    return outer


def _relative_hosted_path(public_root: Path, hosted_dir: Path) -> Path:
    """Return the hosted path relative to the public root, refusing outside paths."""
    try:
        relative = hosted_dir.resolve().relative_to(public_root)
    except ValueError as exc:
        raise HostedCheckoutError(
            f"hosted checkout {hosted_dir} is not inside {public_root}"
        ) from exc
    if relative == Path("."):
        raise HostedCheckoutError("hosted checkout cannot be the public checkout root")
    return relative


def _check_ignored(public_root: Path, relative: Path, *, runner: CommandRunner) -> None:
    """Raise unless the outer checkout ignores the hosted directory."""
    result = runner(
        ["git", "check-ignore", "-q", f"{relative.as_posix().rstrip('/')}/"],
        public_root,
    )
    if result.returncode != 0:
        raise HostedCheckoutError(
            f"{relative.as_posix()} is not ignored by the public checkout"
        )


def verify_hosted_checkout(
    repo_root: Path,
    hosted_dir: Path,
    *,
    runner: CommandRunner = _run_cmd,
) -> HostedRoots:
    """Verify the hosted directory is ignored, untracked and its own Git root."""
    outer = _public_root(repo_root, runner=runner)
    if hosted_dir.is_symlink():
        raise HostedCheckoutError(f"hosted checkout cannot be a symlink: {hosted_dir}")
    if not hosted_dir.is_dir():
        raise HostedCheckoutError(
            f"hosted checkout is missing or not a directory: {hosted_dir}"
        )
    relative = _relative_hosted_path(outer, hosted_dir)
    _check_ignored(outer, relative, runner=runner)
    tracked = _require_ok(
        runner, ["git", "ls-files", "--", relative.as_posix()], cwd=outer
    )
    if tracked:
        raise HostedCheckoutError(
            f"public checkout tracks files under {relative.as_posix()}"
        )
    inner = _git_root(hosted_dir, runner=runner, label="hosted checkout")
    expected = hosted_dir.resolve()
    if inner != expected:
        raise HostedCheckoutError(
            f"hosted checkout root {inner} is not its own Git root {expected}"
        )
    return HostedRoots(public_root=outer, hosted_root=inner)


def checkout_hosted(
    repo_root: Path,
    hosted_dir: Path,
    repository: str = DEFAULT_REPOSITORY,
    *,
    runner: CommandRunner = _run_cmd,
) -> HostedRoots:
    """Clone the private repository into `.hosted/` without clobbering work."""
    outer = _public_root(repo_root, runner=runner)
    if not repository.strip():
        raise HostedCheckoutError("hosted repository must be non-empty")
    if hosted_dir.is_symlink():
        raise HostedCheckoutError(f"hosted checkout cannot be a symlink: {hosted_dir}")
    if hosted_dir.exists() and not hosted_dir.is_dir():
        raise HostedCheckoutError(f"hosted checkout is not a directory: {hosted_dir}")
    if hosted_dir.exists() and any(hosted_dir.iterdir()):
        if not (hosted_dir / ".git").exists():
            raise HostedCheckoutError(
                f"{hosted_dir} is non-empty and not a Git checkout"
            )
        origin_result = runner(
            ["git", "config", "--local", "--get", "remote.origin.url"], hosted_dir
        )
        origin = origin_result.stdout.strip()
        if origin_result.returncode != 0 or not origin:
            detail = (origin_result.stderr or origin_result.stdout).strip()
            raise HostedCheckoutError(f"hosted checkout has no origin remote: {detail}")
        expected = _repository_key(repository)
        actual = _repository_key(origin)
        if actual != expected:
            raise HostedCheckoutError(
                f"hosted checkout origin {actual} does not match {expected}"
            )
        return verify_hosted_checkout(repo_root, hosted_dir, runner=runner)
    relative = _relative_hosted_path(outer, hosted_dir)
    _check_ignored(outer, relative, runner=runner)
    _require_ok(
        runner,
        ["git", "clone", "--", repository, str(hosted_dir)],
        cwd=outer,
    )
    return verify_hosted_checkout(repo_root, hosted_dir, runner=runner)


def _resolve_repository(repository: str) -> str:
    """Resolve a relative local repository path against the caller's directory."""
    candidate = Path(repository).expanduser()
    if "://" in repository:
        return repository
    if candidate.is_absolute():
        return str(candidate)
    host, separator, _path = repository.partition(":")
    if separator and "/" not in host:
        return repository
    return str(candidate.resolve())


def _repository_key(repository: str) -> str:
    """Return a comparable identity for a local path or remote repository address."""
    resolved = _resolve_repository(repository)
    if resolved.startswith("file://"):
        resolved = resolved.removeprefix("file://")
    candidate = Path(resolved)
    if candidate.is_absolute():
        return str(candidate.resolve())
    if "://" in resolved:
        _scheme, _separator, rest = resolved.partition("://")
        user_host, _slash, path = rest.partition("/")
        host = user_host.rsplit("@", 1)[-1].lower()
        return f"{host}/{path.rstrip('/').removesuffix('.git')}"
    host, separator, path = resolved.partition(":")
    if separator and "/" not in host:
        host = host.rsplit("@", 1)[-1].lower()
        return f"{host}/{path.rstrip('/').removesuffix('.git')}"
    return str(candidate.resolve())


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for checkout and verify."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hosted-dir",
        type=Path,
        default=None,
        help="Target hosted checkout directory (default: <repo>/.hosted)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    checkout_cmd = subparsers.add_parser(
        "checkout", help="Clone the private repository into .hosted/ when absent."
    )
    checkout_cmd.add_argument(
        "--repository",
        default=DEFAULT_REPOSITORY,
        help="Private repository URL or local path to clone.",
    )
    subparsers.add_parser(
        "verify",
        help="Verify .hosted/ is ignored, untracked and its own Git root.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run checkout or verify and report both Git roots."""
    args = _build_parser().parse_args(argv)
    repo_root = _repo_root()
    hosted_dir = (
        _unresolved_absolute(args.hosted_dir)
        if args.hosted_dir is not None
        else default_hosted_dir(repo_root)
    )
    try:
        if args.command == "checkout":
            roots = checkout_hosted(
                repo_root, hosted_dir, _resolve_repository(args.repository)
            )
            print(
                f"Checked out hosted repository at {roots.hosted_root} "
                f"(public root {roots.public_root})"
            )
        else:
            roots = verify_hosted_checkout(repo_root, hosted_dir)
            print(
                f"Verified public root {roots.public_root} and hosted root "
                f"{roots.hosted_root}"
            )
    except HostedCheckoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
