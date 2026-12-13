"""Check sequential team receives inside the hub's bare repository."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _git(*args: bytes) -> bytes:
    """Inspect Git objects in the receive process's quarantine."""
    return subprocess.check_output([b"git", *args])


def _check_update(update: bytes, prefixes: tuple[bytes, ...]) -> None:
    """Require main and inspect the published tree and incoming commit histories."""
    old, new, ref = update.split()
    if ref != b"refs/heads/main":
        raise ValueError("role-relay accepts pushes to main only")
    if not prefixes:
        raise ValueError("this role has no writable folders")
    diff_options = (b"--name-only", b"--no-renames", b"-z")
    changes = _git(b"diff", *diff_options, old, new, b"--")
    _check_paths(changes, prefixes)
    for commit in _git(b"rev-list", old + b".." + new).splitlines():
        changes = _git(
            b"diff-tree",
            b"--root",
            b"-m",
            b"-r",
            b"--no-commit-id",
            *diff_options,
            commit,
            b"--",
        )
        _check_paths(changes, prefixes)


def _check_paths(paths: bytes, prefixes: tuple[bytes, ...]) -> None:
    """Accept only paths under the authenticated role's assigned directories."""
    if any(path and not path.startswith(prefixes) for path in paths.split(b"\0")):
        raise ValueError("push changes a path outside this role's writable folders")


def main(policy_path: Path, upstream_hook: Path) -> int:
    """Run upstream receive checks, followed by GE's default-deny role policy."""
    payload = sys.stdin.buffer.read()
    upstream = subprocess.run([upstream_hook], input=payload, check=False)
    if upstream.returncode:
        return upstream.returncode
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        role = os.environ.get("REMOTE_USER", "")
        prefixes = tuple(prefix.encode() for prefix in policy[role])
        for line in payload.splitlines():
            _check_update(line, prefixes)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"role-relay: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
