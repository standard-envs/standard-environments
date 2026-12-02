"""Catalog search: what the builder agent can find, and what it can never see."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import CURATOR, _classify, _digest, _member, _publication
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskMetadataDocument,
    TaskTaxonomyAssignment,
)
from ge_api.db.tables.task_metadata import SEARCH_LINES
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.run_admission import admitted_by_columns, run_readiness
from ge_api.services.task_catalog_search import (
    COMMUNITY_SUFFIX,
    LIMIT_COLUMNS,
    CatalogFilters,
    catalog_tasks,
    grep_catalog,
    matched_lines,
    pattern_match_set,
    pattern_problem,
    search_catalog,
)
from ge_core.conversation_tools import OPERATIONS
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis


def _admit(task: Task, **declared: object) -> Task:
    """A task the indexer read, so admission runs it from its image."""
    task.runtime_verifier_environment_mode = "shared"
    task.runtime_has_explicit_steps = False
    task.runtime_image_references = []
    for column, value in declared.items():
        setattr(task, column, value)
    return task


class _Index:
    """Holds this test's way of building the search index."""

    build = None


@pytest.fixture(autouse=True)
def _index_for_text_searches(index_catalog) -> None:
    """A text search reads the index, so each test can build one from its catalog."""
    _Index.build = index_catalog


async def _search(session, filters=None, seed="s", limit=50, offset=0):
    """Run one search after pending fixtures reach the database and the index."""
    await session.flush()
    if filters is not None and filters.q:
        await _Index.build(session)
    return await search_catalog(
        session, filters or CatalogFilters(), seed=seed, limit=limit, offset=offset
    )


def _names(page) -> set[str]:
    """The task names on a page."""
    return {row.task.name for row in page.rows}


async def _catalog(session, tasks: int, *, name="bench-a", seed="a") -> list[Task]:
    """One current publication with admitted members."""
    dataset = await _publication(session, name=name, seed=seed, task_count=tasks)
    return [
        _admit(await _member(session, dataset, ordinal=ordinal, seed=seed))
        for ordinal in range(tasks)
    ]


#: A published benchmark's columns, as an admin's publish writes them.
PUBLISHED_STATE = {"visibility": "public", "published_by": CURATOR}


async def community(
    session,
    tasks: int,
    *,
    name="RandomBench",
    seed="c",
    owner=CURATOR,
    forked_from: str | None = None,
    **state,
) -> list[Task]:
    """A Community benchmark of private forks, of the version *forked_from* names when
    given, published unless *state* says not."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=name,
        description=f"Picks sampled for {name}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        published_at=(
            datetime.now(UTC) if state.get("visibility", "public") == "public" else None
        ),
        **{**PUBLISHED_STATE, **state},
    )
    session.add(benchmark)
    await session.flush()
    members = []
    for ordinal in range(tasks):
        task = Task(
            org="harbor",
            name=f"fork-{seed}-{ordinal}",
            version=1,
            digest=_digest(f"fork-{seed}-{ordinal}"),
            archive_digest=_digest(f"fork-{seed}-a-{ordinal}"),
            contributor_id=CURATOR,
            title=f"Fork {seed}{ordinal}",
            domain="office",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.CONTRIBUTED,
            forked_from_digest=forked_from,
        )
        task.visibility = TaskVisibility.PRIVATE
        session.add(task)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        members.append(_admit(task))
    await session.flush()
    return members
























def test_the_tool_schema_offers_every_limit_and_no_other() -> None:
    """The agent's filter names and the columns they bound cannot drift apart."""
    properties = OPERATIONS["search_tasks"].arguments["properties"]

    assert {name for name in properties if name.startswith("max_")} == set(
        LIMIT_COLUMNS
    )
























def metadata_record(
    *,
    summary: str = "Compose a short video of a cat in an airport terminal.",
    deliverable: str = "An h264 mp4 video at /app/output.mp4.",
    software: tuple[str, ...] = (),
    servers: tuple[str, ...] = (),
    difficulty: str | None = None,
    grading: str = "judge",
) -> dict:
    """A document as `task-metadata export` writes it, copied from a2-bench/0005."""
    return {
        "mcp": {
            "count": len(servers),
            "hints": [],
            "gateway": None,
            "servers": [
                {
                    "via": "task.toml",
                    "name": name,
                    "endpoint": "/usr/local/bin/apex-mcp",
                    "transport": "stdio",
                }
                for name in servers
            ],
            "tool_count": None,
            "declaration": "declared" if servers else "none",
            "declared_entries": len(servers),
        },
        "task": "0005",
        "shape": {
            "steps": 0,
            "language": None,
            "artifacts": 1,
            "file_types": {"mp4": 1},
            "required_keys": [],
            "files_mentioned": ["/app/output.mp4"],
        },
        "schema": 1,
        "dataset": "a2-bench",
        "grading": {
            "nop": "untested",
            "style": grading,
            "metric": None,
            "oracle": "untested",
            "criteria": None,
            "evidence": ["tests:judge prompt"],
            "has_solution": True,
            "separate_verifier": True,
        },
        "declared": {
            "tags": ["video-generation"],
            "title": None,
            "domain": None,
            "source": None,
            "authors": ["Skywork/A2-Bench"],
            "license": "Apache-2.0",
            "category": None,
            "difficulty": difficulty,
            "description": "Elements-to-Video.",
        },
        "judgment": {
            "skills": ["motion plausibility"],
            "summary": summary,
            "keywords": ["image-to-video"],
            "software": list(software),
            "deliverable": deliverable,
            "instruction_language": "en",
        },
        "extractor": "0.1.0",
        "task_name": "a2-bench/0005",
        "environment": {
            "cpus": 2,
            "gpus": 0,
            "compose": False,
            "workdir": None,
            "internet": "public",
            "gpu_types": [],
            "memory_mb": 4096,
            "storage_mb": None,
            "allowed_hosts": None,
            "agent_timeout_sec": 3600,
            "verifier_timeout_sec": 900,
        },
        "task_version": "1.0.1",
        "instruction_chars": 1647,
        "instruction_sha256": "6b10473fa0dfab6233d98d7c47d918596ac12503f05ff9a1c4adbd1d6a12139f",  # noqa: E501
    }


def describe(session, task: Task, **record: object) -> None:
    """Give *task* the generated document the import would store for it."""
    session.add(
        TaskMetadataDocument(
            task_id=task.task_id,
            digest=task.digest,
            instruction_sha256="0" * 64,
            document=metadata_record(**record),
            generator={"plugin": "0.1.6", "model": "claude-haiku-5-5"},
        )
    )












































