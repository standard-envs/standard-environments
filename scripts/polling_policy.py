#!/usr/bin/env python3
"""Report polling candidates, or refuse pushed commits that add unmarked ones."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.polling_guard.common import Site, runtime_source  # noqa: E402
from scripts.polling_guard.inventory import scan_sources  # noqa: E402
from scripts.polling_guard.javascript import ParserError  # noqa: E402

CATEGORIES = (
    "retry",
    "lease-expiry",
    "sampling",
    "event-batch",
    "recovery",
    "security",
    "blocking",
)
MARKER = re.compile(
    r"polling-allowed:[ \t]*(" + "|".join(CATEGORIES) + r")[ \t]+(\S+)[ \t]+\S"
)


def git(cwd: Path, *args: str) -> bytes:
    """Run one read-only git command and return its raw output."""
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True
    ).stdout


def blob(cwd: Path, revision: str, path: str) -> str | None:
    """Read a committed file, or None when the revision does not contain it."""
    result = subprocess.run(
        ["git", "cat-file", "blob", f"{revision}:{path}"],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    return result.stdout.decode("utf-8") if result.returncode == 0 else None


def tracked_sources(cwd: Path) -> dict[str, str]:
    """Read every indexed runtime file the scanners admit."""
    paths = git(cwd, "ls-files", "-z", "--cached").decode().split("\0")
    return {
        path: (cwd / path).read_text(encoding="utf-8")
        for path in sorted(paths)
        if path and runtime_source(path, root=cwd) and (cwd / path).is_file()
    }


def changed_pairs(cwd: Path, base: str, head: str) -> list[tuple[str | None, str]]:
    """Pair each head runtime path with its base path, following renames."""
    fields = git(cwd, "diff", "--name-status", "-z", "-M", base, head).decode()
    items = fields.split("\0")[:-1]
    pairs: list[tuple[str | None, str]] = []
    index = 0
    while index < len(items):
        status = items[index]
        if status.startswith(("R", "C")):
            old, new = items[index + 1], items[index + 2]
            index += 3
        else:
            old = new = items[index + 1]
            index += 2
        if status.startswith("D") or not runtime_source(new, root=cwd):
            continue
        fresh = status.startswith(("A", "C")) or not runtime_source(old, root=cwd)
        pairs.append((None if fresh else old, new))
    return pairs


def allowed_owners(source: str) -> set[str]:
    """Collect owners named by `polling-allowed: <category> <owner> <reason>`."""
    return {match[2] for match in MARKER.finditer(source)}


def owner_head(symbol: str) -> str:
    """Name an owner by its identity head; cron or probe text after `[` is detail."""
    return symbol.split("[", 1)[0]


def owner_counts(sites: Counter[Site], path: str) -> Counter[tuple[str, str]]:
    """Count one file's sites per owner identity head and kind."""
    counts: Counter[tuple[str, str]] = Counter()
    for site, count in sites.items():
        if site.path == path:
            counts[owner_head(site.symbol), site.kind] += count
    return counts


def printable(value: str) -> str:
    """Escape terminal controls in source-derived identity fields."""
    return json.dumps(value, ensure_ascii=True)[1:-1]


def check_diff(cwd: Path, base: str, head: str) -> list[str]:
    """List owners whose polling count rose in a kind that grew in its file."""
    pairs = changed_pairs(cwd, base, head)
    before_sources = {
        new: source
        for old, new in pairs
        if old is not None and (source := blob(cwd, base, old)) is not None
    }
    after_sources = {
        new: source for _, new in pairs if (source := blob(cwd, head, new)) is not None
    }
    before = scan_sources(before_sources)
    after = scan_sources(after_sources)
    errors = []
    for path in sorted(after_sources):
        old, new = owner_counts(before, path), owner_counts(after, path)
        grown = {
            kind
            for kind in {kind for _, kind in new}
            if sum(n for (_, k), n in new.items() if k == kind)
            > sum(n for (_, k), n in old.items() if k == kind)
        }
        allowed = allowed_owners(after_sources[path])
        for (head, kind), count in sorted(new.items()):
            if kind in grown and count > old[head, kind] and head not in allowed:
                errors.append(
                    f"  {printable(path)}: {printable(head)} [{printable(kind)}] "
                    f"{old[head, kind]} -> {count}"
                )
    return errors


def main() -> int:
    """Print the inventory or check one pushed range."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inventory", action="store_true", help="print every candidate")
    mode.add_argument("--check-diff", nargs=2, metavar=("BASE", "HEAD"))
    args = parser.parse_args()
    cwd = Path.cwd()
    try:
        if args.inventory:
            rows = [
                dict(path=site.path, symbol=site.symbol, kind=site.kind, count=count)
                for site, count in sorted(scan_sources(tracked_sources(cwd)).items())
            ]
            print(json.dumps(rows, indent=2))
            return 0
        errors = check_diff(cwd, *args.check_diff)
    except ParserError as error:
        print(f"polling check: {error}", file=sys.stderr)
        return 1
    if not errors:
        return 0
    print("polling check: new polling in pushed files (CLAUDE.md Code rules 10-11):")
    print("\n".join(errors))
    print(
        "Wait for an event instead, or mark an allowed wait in that file:\n"
        f"  polling-allowed: <{'|'.join(CATEGORIES)}> <owner> <reason>"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
