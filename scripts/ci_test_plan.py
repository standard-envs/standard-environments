#!/usr/bin/env python3
"""Select PR-owned CI surfaces; main and manual runs retain complete coverage."""

from __future__ import annotations

import json
import os
from pathlib import Path

from scripts import surface_map
from scripts.run_touched_tests import (
    _diff_paths,
    _git_output,
    _is_metadata,
    python_test_root,
    test_kind,
    touched_surfaces,
)

ROOT = Path(__file__).resolve().parents[1]
# Plugin suites come from the gate's own root list, so a new plugin needs no row.
PLUGIN_ROOTS = " ".join(
    str(root.relative_to(ROOT))
    for root in surface_map.test_roots(ROOT)
    if root.is_relative_to(ROOT / "packages/plugins")
)

FULL_MATRIX = (
    {"surface": "api-1", "paths": "services/api", "shard": 0},
    {"surface": "api-2", "paths": "services/api", "shard": 1},
    {"surface": "api-3", "paths": "services/api", "shard": 2},
    {"surface": "worker", "paths": "services/worker"},
    {"surface": "gateway-runtime", "paths": "services/gateway-runtime"},
    {"surface": "core", "paths": "packages/ge-core"},
    {
        "surface": "tools",
        "paths": (
            "packages/ge-cli-core packages/ge-criteria "
            "packages/ge-cloud-run-identity packages/ge-okf packages/resumable-evals "
            "services/orchestrator cli"
        ),
    },
    # CI's 60 s per-test limit, which the hook does not set, needs no override here:
    # the slowest plugin tests took 34 s and 20 s under CI's flags (2026-12-03, Mac).
    {"surface": "plugins", "paths": PLUGIN_ROOTS},
)


def related(left: str, right: str) -> bool:
    return Path(left).is_relative_to(right) or Path(right).is_relative_to(left)


def shard_count(row: dict) -> int:
    """How many rows split this row's paths; the row list is the one declaration."""
    return sum(1 for peer in FULL_MATRIX if peer["paths"] == row["paths"])


def plan(paths: list[str], *, full: bool = False) -> dict:
    paths = [path for path in paths if not _is_metadata(path)]
    roots, web, unknown = touched_surfaces(paths)
    roots.extend(
        python_test_root(path) for path in paths if test_kind(path) == "python"
    )
    web = web or any(test_kind(path) == "web" for path in paths)
    known_roots = [root for row in FULL_MATRIX for root in str(row["paths"]).split()]
    unknown.extend(
        root for root in roots if not any(related(root, known) for known in known_roots)
    )
    full = full or bool(unknown)
    matrix = []
    for row in FULL_MATRIX:
        selected = [
            root
            for root in str(row["paths"]).split()
            if full or any(related(root, touched) for touched in roots)
        ]
        if selected:
            entry = {**row, "paths": " ".join(selected)}
            if "shard" in row:
                entry["shard_count"] = shard_count(row)
            matrix.append(entry)
    web = full or web
    targets = ["contracts", "lint-py", "type-py"] if matrix else []
    if web:
        targets.append("lint-web")
    return {
        "matrix": {"include": matrix},
        "python": bool(matrix),
        "web": web,
        "lint_targets": " ".join(targets),
        "mode": "full" if full else "touched PR surfaces",
        "unmapped": sorted(set(unknown)),
    }


def main() -> None:
    event_name = os.environ["GITHUB_EVENT_NAME"]
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    paths = []
    if event_name == "pull_request":
        pr = event["pull_request"]
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        merge_base = _git_output(["git", "merge-base", base, head]).decode().strip()
        paths = _diff_paths(merge_base, head)
    result = plan(paths, full=event_name != "pull_request")
    print(json.dumps(result, indent=2))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key in ("matrix", "python", "web", "lint_targets"):
            value = result[key]
            output.write(
                f"{key}={json.dumps(value) if not isinstance(value, str) else value}\n"
            )
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        surfaces = [row["surface"] for row in result["matrix"]["include"]]
        if result["web"]:
            surfaces.append("web")
        summary.write(f"CI selection: **{result['mode']}**.\n\n")
        summary.write(
            f"Test surfaces: {', '.join(surfaces) or 'none (metadata only)'}.\n"
        )
        if result["unmapped"]:
            summary.write(
                f"\nUnmapped paths trigger complete coverage: {result['unmapped']!r}\n"
            )


if __name__ == "__main__":
    main()
