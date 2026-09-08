#!/usr/bin/env python3
"""Read-only, bounded source survey; emits JSON to stdout for review.

This inspects acquisition roots, not every task's bundled dependencies. No
repositories are fetched and no source trees or catalog files are modified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

PRUNE = {
    ".git",
    ".cache",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "data",
    "datasets",
    "tasks",
    "task_files",
    "task_packs",
    "gold_files",
    "assets",
    "vendor",
    "dist",
    "build",
    "env",
    "logs",
    "outputs",
    "evaluation_examples",
    "benchmark_releases",
    "solutions",
    "tests",
    "docs",
    "secret",
    "secrets",
    ".notes",
}
SOURCE_SUFFIXES = {".py", ".ts", ".js", ".tsx", ".sh"}
CANDIDATE = re.compile(r"agent|harness|orchestrat|baseline|react", re.I)


def git(root: Path, *args: str) -> str:
    if not (root / ".git").exists():
        return ""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def acquisition_roots(data: Path) -> list[Path]:
    roots: list[Path] = []
    for group in sorted(data.iterdir()):
        if group.is_symlink():
            roots.append(group)
        elif not group.is_dir():
            continue
        elif (
            group.name.startswith("adapter:")
            or group.name
            in {
                "harbor-registry",
                "binary-audit-vendor",
            }
            or (group / ".git").exists()
            or (group / "pyproject.toml").exists()
        ):
            roots.append(group)
        elif group.name in {"github", "huggingface"}:
            for owner in sorted(group.iterdir()):
                if owner.is_dir() and not owner.is_symlink():
                    if (owner / ".source.json").is_file():
                        roots.append(owner)
                    else:
                        roots.extend(p for p in sorted(owner.iterdir()) if p.is_dir())
        else:
            roots.extend(p for p in sorted(group.iterdir()) if p.is_dir())
    return roots


def inspect(root: Path, label: str, max_depth: int, max_files: int) -> dict:
    record: dict = {"path": label}
    if root.is_symlink():
        return {
            **record,
            "disposition": "excluded_symlink",
            "reason": "External task repository collection; symlink not followed.",
        }
    if root.name.startswith("adapter:") or root.name in {
        "harbor-registry",
        "binary-audit-vendor",
    }:
        return {
            **record,
            "disposition": "excluded_generated_or_vendor",
            "reason": (
                "Converted Harbor tasks or third-party dependency bundle, "
                "not an original benchmark source repository."
            ),
        }
    if not root.is_dir():
        return {
            **record,
            "disposition": "missing_source_root",
            "reason": "The requested source root is absent or is not a directory.",
        }
    metadata_path = root / ".source.json"
    try:
        metadata = (
            json.loads(metadata_path.read_text()) if metadata_path.is_file() else {}
        )
    except (OSError, ValueError) as exc:
        metadata = {}
        record["metadata_error"] = str(exc)
    if not isinstance(metadata, dict):
        metadata = {}
        record["metadata_error"] = "Acquisition metadata must be a JSON object."
    metadata_url = metadata.get("repo") or metadata.get("url") or ""
    if not isinstance(metadata_url, str):
        metadata_url = ""
        record["metadata_error"] = "Acquisition repository URL must be a string."
    url = git(root, "remote", "get-url", "origin") or metadata_url
    sha = (
        git(root, "rev-parse", "HEAD")
        or metadata.get("sha")
        or metadata.get("commit")
        or ""
    )
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        sha = ""
    record.update(upstream_url=url.removesuffix(".git"), upstream_revision=sha)
    if metadata_path.is_file():
        record["metadata_path"] = ".source.json"
    if metadata.get("notes"):
        record["acquisition_notes"] = metadata["notes"]
    if metadata.get("known_gaps"):
        record["known_gaps"] = metadata["known_gaps"]
    record["license_paths"] = sorted(
        p.name
        for p in root.iterdir()
        if p.is_file() and p.name.lower().startswith(("license", "copying"))
    )
    candidates: list[str] = []
    count = 0
    directories = 0
    fingerprints: dict[str, str] = {}
    pruned: set[str] = set()
    frontier = [(root, 0)]
    truncated = False
    while frontier:
        directory, depth = frontier.pop()
        directories += 1
        if directories > 1000:
            truncated = True
            break
        for path in sorted(directory.iterdir()):
            if path.is_symlink():
                continue
            relative = path.relative_to(root).as_posix()
            if path.is_dir():
                if (
                    path.name in PRUNE
                    or path.name.startswith(".")
                    or depth >= max_depth
                ):
                    pruned.add(relative)
                else:
                    frontier.append((path, depth + 1))
            elif path.suffix in SOURCE_SUFFIXES:
                count += 1
                if count > max_files:
                    truncated = True
                    frontier.clear()
                    break
                if CANDIDATE.search(relative):
                    candidates.append(relative)
                    if path.stat().st_size <= 2_000_000:
                        fingerprints[relative] = hashlib.sha256(
                            path.read_bytes()
                        ).hexdigest()
    record.update(
        source_files_scanned=min(count, max_files),
        scan_truncated=truncated,
        candidate_sha256=fingerprints,
        candidate_paths=sorted(candidates),
        pruned_paths=sorted(pruned),
    )
    if candidates:
        record["disposition"] = "candidate_requires_semantic_review"
    elif count:
        record["disposition"] = "source_without_agent_filename_candidate"
    elif url or metadata:
        record["disposition"] = "data_or_metadata_only"
    else:
        record["disposition"] = "missing_source_metadata"
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--arco-root", type=Path, required=True)
    parser.add_argument("--max-depth", type=int, default=6)
    parser.add_argument("--max-files", type=int, default=4000)
    parser.add_argument("--progress", action="store_true")
    args = parser.parse_args()
    if not args.data_root.is_dir():
        parser.error("--data-root must name an existing directory")
    if args.max_depth < 0 or args.max_files < 1:
        parser.error("--max-depth must be nonnegative and --max-files must be positive")
    roots = [
        (root, "data/" + root.relative_to(args.data_root).as_posix())
        for root in acquisition_roots(args.data_root)
    ]
    roots.append((args.arco_root, "arco"))
    records = []
    for root, label in roots:
        if args.progress:
            print(label, file=sys.stderr, flush=True)
        records.append(inspect(root, label, args.max_depth, args.max_files))
    print(
        json.dumps(
            {
                "schema_version": 1,
                "scope": (
                    "Bounded acquisition-root metadata and source filename survey; "
                    "candidates need semantic review."
                ),
                "limits": {
                    "max_depth": args.max_depth,
                    "max_source_files_per_root": args.max_files,
                    "max_directories_per_root": 1000,
                    "max_fingerprinted_file_bytes": 2_000_000,
                    "pruned_directory_names": sorted(PRUNE),
                    "follow_symlinks": False,
                },
                "counts": dict(Counter(row["disposition"] for row in records)),
                "repositories": records,
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
