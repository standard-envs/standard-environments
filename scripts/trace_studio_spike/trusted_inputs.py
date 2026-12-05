"""Validate selected startup inputs without loading application dependencies."""

from __future__ import annotations

import argparse
import json
import stat
from pathlib import Path


def _trusted_path(path: Path, writable_root: Path, *, package: bool = False) -> Path:
    """Resolve trusted startup inputs outside every PTY-writable run directory."""
    try:
        canonical = path.resolve(strict=True)
    except OSError as error:
        raise ValueError("Choose an installed trusted startup input.") from error
    if canonical.is_relative_to(writable_root):
        raise ValueError(
            "Trusted startup inputs must stay outside the writable run tree."
        )
    if package:
        source = canonical / "trace_to_skill"
        if not source.is_dir():
            raise ValueError(
                "Choose a root containing the installed trace_to_skill package."
            )
        if source.is_symlink():
            raise ValueError("The installed TTS package must not contain a symlink.")
        for entry in source.rglob("*"):
            metadata = entry.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError(
                    "The installed TTS package must not contain a symlink."
                )
            # Directory link counts include child directories; only regular files
            # must have a single name before the sandbox's file-link deny applies.
            if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
                raise ValueError(
                    "Installed TTS package files must have one filesystem link."
                )
    elif not canonical.is_file():
        raise ValueError("Choose an installed regular asset file.")
    elif canonical.stat().st_nlink != 1:
        raise ValueError("Installed asset files must have one filesystem link.")
    return canonical


def _sandbox_metadata(paths: tuple[Path, ...]) -> str:
    """Encode literal ancestor metadata rules without expanding file-content reads."""
    parents = sorted({str(parent) for path in paths for parent in path.parents})
    literals = " ".join(
        "(literal " + json.dumps(parent, ensure_ascii=False) + ")" for parent in parents
    )
    return f"(allow file-read-metadata {literals})"


def _sandbox_profile(policy: Path, paths: tuple[Path, ...]) -> str:
    """Append selected ancestor metadata to the trusted sandbox policy."""
    return f"{policy.read_text()}\n{_sandbox_metadata(paths)}"


def _main(argv: list[str] | None = None) -> None:
    """Print a canonical input path or the composed sandbox profile."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    path = commands.add_parser("path")
    path.add_argument("source", type=Path)
    path.add_argument("writable_root", type=Path)
    path.add_argument("kind", choices=("tts", "asset"))
    profile = commands.add_parser("profile")
    profile.add_argument("policy", type=Path)
    profile.add_argument("paths", type=Path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "path":
        print(
            _trusted_path(args.source, args.writable_root, package=args.kind == "tts")
        )
    else:
        print(_sandbox_profile(args.policy, tuple(args.paths)))


if __name__ == "__main__":
    _main()
