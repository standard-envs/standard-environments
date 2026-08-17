"""Read the converted apex-agents corpus: manifest, task metadata, rubric criteria.

Un-parked 2026-08-17. The conversion DJB was building has landed, so the field
mapping below is derived from what it actually produced rather than from the
speculation this module previously carried. Three assumptions in the parked
version were wrong, and each was wrong in a way that would have failed silently:

* **The digest.** The old `compute_digest` hashed a hand-picked list of files
  under a `sha256-tree-v0` scheme of its own. Harbor's digest is a sha256 over
  `relpath\\0filehash` lines for *every* publishable file, and it is the value
  Harbor writes into `dataset.toml` and into each trial's `lock.json`. A digest
  that is not that one joins to nothing. This module now reads the digest from
  the manifest instead of inventing one -- Harbor already computed it, and
  `ge_api.services.bundles.harbor_content_digest` is what verifies it (480/480
  against this corpus).
* **The rubric path.** It looked for `tests/rubric/rubric.toml`. The real
  conversion writes `tests/<dimension>/rubric.toml`, because rewardkit takes a
  reward's name from the *directory* and not from the TOML filename (SPEC 5.3a).
  The old path exists in no converted task, so every task would have loaded with
  zero criteria and nothing would have complained.
* **Criterion fields.** There is no `name`; there is `id` (the upstream APEX
  `verifier_id`, preserved so `reward-details.json` stays traceable to the
  published rubric), `description`, `type`, and `weight`.

**This module reads; it does not write.** Indexing the corpus into Postgres and
object storage is `ge_api.services.ingest`, which needs none of this -- a Harbor
`dataset.toml` is Harbor's format, not apex's, so the ingest is generic. What
lives here is the apex-specific part: the rubric criteria, keyed by the same ids
rewardkit emits, which is what makes judge-vs-GT agreement computable once human
grades exist (SPEC 3.3, 5.2). That is the calibration loop's input, and it is
the reason to keep this package at all.

Deliberately dependency-free, so reading the corpus never requires a database.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: The suite these tasks belong to (SPEC 8.3, 8.6).
BENCHMARK_SUITE = "apex-agents"

#: Harbor's dataset manifest, written by `harbor add` / `harbor publish`.
DATASET_MANIFEST = "dataset.toml"


@dataclass(frozen=True)
class Criterion:
    """One rubric criterion, keyed so judge scores can join to GT grades.

    `id` is the upstream APEX `verifier_id`, carried through the conversion on
    purpose: it is what lets a score in `reward-details.json` be traced back to
    the published rubric entry a human graded against. Losing it would leave
    judge-vs-GT agreement computable only by matching description strings.
    """

    id: str
    description: str
    type: str = "binary"
    weight: float = 1.0


@dataclass(frozen=True)
class TaskRecord:
    """One converted task, as the corpus describes itself.

    Fields come from `task.toml` and the manifest, never from the original APEX
    source files -- a converted task is self-describing, which is what lets the
    corpus move without dragging its provenance along.
    """

    # --- identity ---------------------------------------------------------
    org: str
    name: str
    qualified_name: str  # "<org>/<name>", Harbor's PackageTaskId shape
    version: str
    #: Harbor's content digest, read from `dataset.toml`. Not recomputed here:
    #: recomputation belongs to the ingest, which verifies it against this.
    digest: str | None = None
    path: Path | None = None

    # --- classification ---------------------------------------------------
    domain: str = ""
    category: str = ""
    suite: str = BENCHMARK_SUITE
    keywords: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    # --- content ----------------------------------------------------------
    description: str = ""
    #: Reward dimension -> its criteria. A dimension is a subdirectory under
    #: `tests/`, which is how rewardkit names rewards (SPEC 5.3a).
    criteria: dict[str, tuple[Criterion, ...]] = field(default_factory=dict)
    judges: dict[str, str] = field(default_factory=dict)
    artifacts: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()

    # --- upstream provenance ---------------------------------------------
    apex_task_id: str = ""
    apex_world_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def criteria_count(self) -> int:
        return sum(len(items) for items in self.criteria.values())

    @property
    def dimensions(self) -> tuple[str, ...]:
        return tuple(sorted(self.criteria))


def read_manifest_digests(dataset_dir: Path) -> dict[str, str]:
    """`{qualified_name: digest}` from `dataset.toml`.

    Returns an empty mapping when there is no manifest, so a partially
    converted directory still loads -- the digest is then simply unknown rather
    than fabricated.
    """
    manifest = Path(dataset_dir) / DATASET_MANIFEST
    if not manifest.is_file():
        return {}
    raw = tomllib.loads(manifest.read_text(encoding="utf-8"))
    return {
        str(item["name"]): str(item["digest"])
        for item in raw.get("tasks", [])
        if isinstance(item, dict) and item.get("name") and item.get("digest")
    }


CriteriaByDimension = dict[str, tuple[Criterion, ...]]


def read_criteria(task_dir: Path) -> tuple[CriteriaByDimension, dict[str, str]]:
    """Every reward dimension's criteria and judge, keyed by dimension.

    A dimension is a subdirectory of `tests/` holding a `rubric.toml`. Reading
    the directory name rather than the file name is not a detail: rewardkit
    names a reward after its directory, and multiple TOMLs in one directory
    silently merge into a single averaged score (SPEC 5.3a). So the directory is
    the identity, and this mirrors that.
    """
    tests = Path(task_dir) / "tests"
    if not tests.is_dir():
        return {}, {}

    criteria: dict[str, tuple[Criterion, ...]] = {}
    judges: dict[str, str] = {}
    for rubric_path in sorted(tests.glob("*/rubric.toml")):
        dimension = rubric_path.parent.name
        try:
            data = tomllib.loads(rubric_path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError):
            continue
        judge = (data.get("judge") or {}).get("judge")
        if isinstance(judge, str) and judge:
            judges[dimension] = judge
        criteria[dimension] = tuple(
            Criterion(
                id=str(item.get("id", "")),
                description=str(item.get("description", "")),
                type=str(item.get("type", "binary")),
                weight=float(item.get("weight", 1.0)),
            )
            for item in data.get("criterion", [])
            if isinstance(item, dict)
        )
    return criteria, judges


def load_task(task_dir: Path, *, digest: str | None = None) -> TaskRecord:
    """Read one converted task directory."""
    task_dir = Path(task_dir)
    config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    package = config.get("task") or {}
    metadata = config.get("metadata") or {}
    environment = config.get("environment") or {}
    criteria, judges = read_criteria(task_dir)

    qualified = str(package.get("name", ""))
    org, _, short = qualified.partition("/")

    return TaskRecord(
        org=org,
        name=short or task_dir.name,
        qualified_name=qualified,
        version=str(package.get("version", "")),
        digest=digest,
        path=task_dir,
        # `domain` is APEX's vertical ("Investment Banking"); `category` is the
        # coarser grouping. Both are promoted by the ingest, so both are read.
        domain=str(metadata.get("domain", "")),
        category=str(metadata.get("category", "")),
        keywords=tuple(str(k) for k in package.get("keywords", [])),
        tags=tuple(str(t) for t in metadata.get("tags", [])),
        description=str(package.get("description", "")),
        criteria=criteria,
        judges=judges,
        artifacts=tuple(a for a in config.get("artifacts", []) if isinstance(a, str)),
        mcp_servers=tuple(
            str(entry.get("name", ""))
            for entry in environment.get("mcp_servers", [])
            if isinstance(entry, dict) and entry.get("name")
        ),
        apex_task_id=str(metadata.get("apex_task_id", "")),
        apex_world_id=str(metadata.get("apex_world_id", "")),
        metadata=dict(metadata),
    )


def load_tasks(dataset_dir: Path) -> Iterator[TaskRecord]:
    """Yield one record per converted task, in stable name order.

    Driven by the directory listing rather than by the manifest so a task that
    exists on disk but is missing from `dataset.toml` still surfaces -- that gap
    is exactly the kind of conversion bug worth seeing rather than skipping.
    """
    dataset_dir = Path(dataset_dir)
    digests = read_manifest_digests(dataset_dir)
    for task_dir in sorted(p for p in dataset_dir.iterdir() if p.is_dir()):
        if not (task_dir / "task.toml").is_file():
            continue
        record = load_task(task_dir)
        yield (
            record
            if record.qualified_name not in digests
            else load_task(task_dir, digest=digests[record.qualified_name])
        )


if __name__ == "__main__":  # pragma: no cover
    import argparse
    import json

    parser = argparse.ArgumentParser(
        prog="ge-adapter-apex-loader",
        description="Summarize the converted apex-agents corpus as JSONL.",
    )
    parser.add_argument("dataset_dir", type=Path)
    args = parser.parse_args()

    for record in load_tasks(args.dataset_dir):
        print(
            json.dumps(
                {
                    "qualified_name": record.qualified_name,
                    "digest": record.digest,
                    "domain": record.domain,
                    "category": record.category,
                    "dimensions": list(record.dimensions),
                    "criteria_count": record.criteria_count,
                    "judges": record.judges,
                    "mcp_servers": list(record.mcp_servers),
                    "apex_task_id": record.apex_task_id,
                    "suite": record.suite,
                }
            )
        )
