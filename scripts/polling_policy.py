#!/usr/bin/env python3
"""Inspect and check an explicitly selected polling inventory language."""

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
from scripts.polling_guard.config import configuration_sites  # noqa: E402
from scripts.polling_guard.javascript import (  # noqa: E402
    JAVASCRIPT_SUFFIXES,
    scan_javascript,
)
from scripts.polling_guard.python import scan_python  # noqa: E402
from scripts.polling_guard.shell import scan_shell  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "scripts/polling_policy.json"
LANGUAGE_SUFFIXES = {
    "config": set(),
    "python": {".py"},
    "javascript": JAVASCRIPT_SUFFIXES | {".astro"},
    "shell": JAVASCRIPT_SUFFIXES | {".py", ".astro", ".sh", ".Dockerfile", ""},
}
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
    """Scan admitted source syntax without enabling embedded shell commands."""
    if Path(path).suffix == ".py":
        return scan_python(path, source).sites
    return scan_javascript(path, source)


def source_in_language(path: str, language: str) -> bool:
    """Select a domain's inputs after shared runtime-path admission."""
    if language == "config":
        return Path(path).suffix != ".py"
    return Path(path).suffix in LANGUAGE_SUFFIXES[language]


def site_language(site: Site) -> str:
    """Separate syntax, embedded shell and non-Python configuration rows."""
    suffix = Path(site.path).suffix
    if site.kind == "shell-loop-sleep":
        return "shell" if suffix in LANGUAGE_SUFFIXES["shell"] else "config"
    if suffix == ".py":
        return "python"
    if suffix in {".yaml", ".yml"}:
        return "config"
    if site.kind in {"polling-config", "schedule", "healthcheck"}:
        return "config"
    return "javascript"


def tracked_sources(root: Path, *, language: str = "python") -> list[str]:
    """List indexed runtime files in the selected supported language."""
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached"], cwd=root, check=True, capture_output=True
    )
    return sorted(
        {
            path
            for path in result.stdout.decode().split("\0")
            if path
            and source_in_language(path, language)
            and runtime_source(path, root=root)
            and (root / path).is_file()
        }
    )


def inventory(root: Path, *, language: str = "python") -> Counter[Site]:
    """Count candidates in the explicitly selected language."""
    sites: Counter[Site] = Counter()
    for path in tracked_sources(root, language=language):
        if Path(path).suffix == ".py":
            with tokenize.open(root / path) as source_file:
                source = source_file.read()
        else:
            source = (root / path).read_text(encoding="utf-8")
        sites.update(
            configuration_sites(path, source)
            if language == "config"
            else scan_shell(path, source)
            if language == "shell"
            else scan_source(path, source)
        )
    return sites


def read_policy(path: Path, *, language: str = "python") -> dict[Site, int]:
    """Validate supported ledger rows and select the requested language."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("unsupported polling policy version")
    rows: dict[Site, int] = {}
    seen: set[Site] = set()
    for row in payload["sites"]:
        site = Site(row["path"], row["symbol"], row["kind"])
        if (
            site in seen
            or row["category"] not in CATEGORIES
            or not isinstance(row["reason"], str)
            or not row["reason"].strip()
            or type(row["count"]) is not int
            or row["count"] < 1
        ):
            raise ValueError(f"invalid polling policy row: {site}")
        if not runtime_source(site.path) or any(char in site.path for char in "*?["):
            safe_path = json.dumps(site.path, ensure_ascii=True)
            raise ValueError(
                f"policy paths must name a supported runtime file: {safe_path}"
            )
        seen.add(site)
        if site_language(site) == language:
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
    """Print or check the explicitly selected language inventory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", choices=LANGUAGE_SUFFIXES, required=True)
    parser.add_argument(
        "--inventory",
        action="store_true",
        help="print candidates in the selected language",
    )
    args = parser.parse_args()
    sites = inventory(ROOT, language=args.language)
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
    errors = violations(sites, read_policy(POLICY, language=args.language))
    if errors:
        print(f"{args.language} polling inventory changed; review each row:")
        print("\n".join(errors))
        return 1
    print(f"{args.language} inventory: {sum(sites.values())} candidates match.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
