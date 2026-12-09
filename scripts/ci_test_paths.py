#!/usr/bin/env python3
"""Partition pytest files by test count, deterministically, keeping each file whole."""

import argparse
import re
from pathlib import Path

_TEST_DEF = re.compile(r"^\s*(?:async )?def test_", re.MULTILINE)


def _weight(path: Path) -> int:
    return len(_TEST_DEF.findall(path.read_text(errors="replace")))


def collected_weights(listing: str) -> dict[str, int]:
    """Count parametrized and class cases from `pytest --collect-only -q <test-path>`;
    a source scan cannot see these counts."""
    weights: dict[str, int] = {}
    for line in listing.splitlines():
        name, separator, _ = line.partition("::")
        if separator and name.endswith(".py"):
            weights[name] = weights.get(name, 0) + 1
    return weights


def shard_paths(
    roots: list[str], index: int, count: int, *, weights: dict[str, int] | None = None
) -> list[str]:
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
    known = weights or {}
    weights = {name: known.get(name, _weight(Path(name))) for name in files}
    # Heaviest file first onto the lightest shard; a new file never reshuffles
    # the others the way a positional split does.
    loads = [0] * count
    shards: list[list[str]] = [[] for _ in range(count)]
    for name in sorted(files, key=lambda name: (-weights[name], name)):
        lightest = min(range(count), key=lambda shard: (loads[shard], shard))
        loads[lightest] += weights[name]
        shards[lightest].append(name)
    selected = sorted(shards[index])
    if not selected:
        raise ValueError("test shard selected no files")
    return selected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument(
        "--collected",
        type=Path,
        help="a `pytest --collect-only -q <test-path>` listing",
    )
    parser.add_argument("roots", nargs="+")
    args = parser.parse_args()
    weights = collected_weights(args.collected.read_text()) if args.collected else None
    print("\n".join(shard_paths(args.roots, args.index, args.count, weights=weights)))


if __name__ == "__main__":
    main()
