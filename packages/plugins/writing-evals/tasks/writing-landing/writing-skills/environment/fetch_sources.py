"""Fetch only hash-locked upstream files while building a task image."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
from urllib.request import urlopen


def fetch(lock_path: Path, destination: Path) -> None:
    """Download selected immutable source files and reject mismatched bytes."""
    for source in json.loads(lock_path.read_text())["sources"]:
        owner_repo = source["repository"].removeprefix("https://github.com/")
        files = {**source["files"], **source.get("notices", {})}
        for name, expected in files.items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Unsafe source path: {name}")
            url = f"https://raw.githubusercontent.com/{owner_repo}/{source['commit']}/{name}"
            with urlopen(url, timeout=60) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError(f"Source digest mismatch: {source['id']}/{name}")
            target = destination / source["id"] / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def main() -> None:
    """Read build arguments and fetch the selected source set."""
    parser = argparse.ArgumentParser()
    parser.add_argument("lock", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    fetch(args.lock, args.destination)


if __name__ == "__main__":
    main()
