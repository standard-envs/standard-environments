#!/usr/bin/env python3
"""Partition pytest files deterministically without splitting shared file fixtures."""

import argparse
from pathlib import Path


def shard_paths(roots: list[str], index: int, count: int) -> list[str]:
    if not 0 <= index < count:
        raise ValueError("shard index must be between zero and count minus one")
    files = sorted(
        {
            str(path)
            for root in roots
            for pattern in ("test_*.py", "*_test.py")
            for path in Path(root).rglob(pattern)
            if path.is_file()
        }
    )
    selected = files[index::count]
    if not selected:
        raise ValueError("test shard selected no files")
    return selected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("roots", nargs="+")
    args = parser.parse_args()
    print("\n".join(shard_paths(args.roots, args.index, args.count)))


if __name__ == "__main__":
    main()
