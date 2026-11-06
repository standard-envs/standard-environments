#!/usr/bin/env python3
"""Inspect and check the Python-only stage of the polling inventory."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tokenize
from collections import Counter
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.polling_guard.common import Site, runtime_source  # noqa: E402
from scripts.polling_guard.python import scan_python  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "scripts/polling_policy.json"
CATEGORIES = {
    "outstanding",
    "retry",
    "lease-expiry",
    "sampling",
    "event-batch",
    "recovery",
    "security",
    "blocking",
}


def scan_source(path: str, source: str) -> Counter[Site]:
    """Scan Python sites; other languages and embedded shell are not enabled yet."""
    if Path(path).suffix != ".py":
        raise ValueError("only Python source is in this inventory stage")
    return scan_python(path, source).sites


def tracked_sources(root: Path) -> list[str]:
    """List indexed runtime Python files without untracked scratch files."""
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached"], cwd=root, check=True, capture_output=True
    )
    return sorted(
        {
            path
            for path in result.stdout.decode().split("\0")
            if path
            and Path(path).suffix == ".py"
            and runtime_source(path, root=root)
            and (root / path).is_file()
        }
    )


def inventory(root: Path) -> Counter[Site]:
    """Count Python candidates in tracked runtime files."""
    sites: Counter[Site] = Counter()
    for path in tracked_sources(root):
        with tokenize.open(root / path) as source:
            sites.update(scan_source(path, source.read()))
    return sites


def read_policy(path: Path) -> dict[Site, int]:
    """Read reviewed Python rows and reject invalid or duplicate entries."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("unsupported polling policy version")
    rows: dict[Site, int] = {}
    for row in payload["sites"]:
        site = Site(row["path"], row["symbol"], row["kind"])
        if (
            site in rows
            or row["category"] not in CATEGORIES
            or not isinstance(row["reason"], str)
            or not row["reason"].strip()
            or type(row["count"]) is not int
            or row["count"] < 1
        ):
            raise ValueError(f"invalid polling policy row: {site}")
        if (
            Path(site.path).suffix != ".py"
            or not runtime_source(site.path)
            or any(char in site.path for char in "*?[")
            or site.kind == "shell-loop-sleep"
        ):
            safe_path = json.dumps(site.path, ensure_ascii=True)
            raise ValueError(
                f"policy paths must name a Python runtime file: {safe_path}"
            )
        rows[site] = row["count"]
    return rows


def violations(sites: Counter[Site], policy: dict[Site, int]) -> list[str]:
    """Compare owner counts; equal-count edits still need code review."""

    def printable(value: str) -> str:
        """Escape terminal controls in source-derived identity fields."""
        return json.dumps(value, ensure_ascii=True)[1:-1]

    errors = []
    for site in sorted(sites.keys() | policy.keys()):
        expected = policy.get(site, 0)
        actual = sites[site]
        if actual != expected:
            errors.append(
                f"{printable(site.path)}:{printable(site.symbol)} "
                f"[{printable(site.kind)}]: "
                f"found {actual}, recorded {expected}"
            )
    return errors


def main() -> int:
    """Print or check the explicitly selected Python-only inventory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", choices=["python"], required=True)
    parser.add_argument(
        "--inventory", action="store_true", help="print Python candidates"
    )
    args = parser.parse_args()
    sites = inventory(ROOT)
    if args.inventory:
        print(
            json.dumps(
                [
                    dict(
                        path=site.path, symbol=site.symbol, kind=site.kind, count=count
                    )
                    for site, count in sorted(sites.items())
                ],
                indent=2,
            )
        )
        return 0
    errors = violations(sites, read_policy(POLICY))
    if errors:
        print("Python polling inventory changed; review each row:")
        print("\n".join(errors))
        return 1
    print(f"Python-only inventory: {sum(sites.values())} candidates match.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
