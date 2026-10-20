"""Prompt source discovery shared by conversation, runtime and approval reads."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import prompt_listing_limits
from ge_api.db.tables import RepoBenchmark
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.task_qa_prompt_types import PromptDiscovery
from ge_api.services.task_tree import ManifestReadBudget, read_visible_task_manifests
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

PROMPT_SUFFIXES = (".md", ".txt")


async def repository_benchmark(db: AsyncSession, row: TaskQaSession) -> UUID | None:
    """Only repository imports have GitHub prompt workspaces; collections use drafts."""
    if row.benchmark_id is None:
        return None
    repository = await db.get(RepoBenchmark, row.benchmark_id)
    return row.benchmark_id if repository is not None else None


async def discover_prompt_files(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    github: GithubApp | None,
    row: TaskQaSession,
    context: dict[str, Any],
    *,
    prepared: workspace.RepoRead | None = None,
    admitted: bool = False,
) -> PromptDiscovery:
    """Keep executable prompt files paired with their exact configured source."""
    benchmark_id = await repository_benchmark(db, row)
    items: list[dict[str, Any]] = []
    budget = ManifestReadBudget(remaining=prompt_listing_limits.MAX_MANIFEST_READ_BYTES)
    if benchmark_id:
        if github is None:
            raise HTTPException(503, "GitHub repositories are not configured")
        listing, source = await workspace.discover_prompts(
            db,
            storage,
            principal,
            benchmark_id,
            github,
            prepared=prepared,
            admitted=admitted,
            budget=budget,
        )
        for skill in listing.skills:
            for file in skill.files:
                if file.path.endswith(PROMPT_SUFFIXES) and not file.changed_upstream:
                    items.append(
                        {"path": file.path, "kind": "skill", "commit": listing.commit}
                    )
        for task in listing.tasks:
            for path in task.instruction_paths:
                items.append(
                    {
                        "path": path,
                        "task_id": str(task.task_id),
                        "relative_path": path.removeprefix(task.folder + "/"),
                        "kind": "instruction",
                        "commit": listing.commit,
                    }
                )
        return PromptDiscovery(
            items,
            source,
            skill_roots=tuple(skill.path for skill in listing.skills),
            budget=budget,
        )
    else:
        tasks = [(UUID(value), value) for value in context.get("task_ids", [])]
    manifests = await read_visible_task_manifests(
        db, storage, principal, [task_id for task_id, _ in tasks], budget=budget
    )
    for task_id, folder in tasks:
        entries = manifests[task_id]
        for path in await workspace.instruction_paths(storage, entries, budget=budget):
            items.append(
                {
                    "path": f"{folder}/{path}",
                    "task_id": str(task_id),
                    "relative_path": path,
                    "kind": "instruction",
                }
            )
    return PromptDiscovery(items, budget=budget)


async def prepare_prompt_sources(
    db: AsyncSession, principal: Principal, row: TaskQaSession
) -> workspace.RepoReadInput | None:
    """Capture authorized repository inputs before the route commits its reads."""
    benchmark_id = await repository_benchmark(db, row)
    if benchmark_id is None:
        return None
    return await workspace.prepare_repo_read(db, principal, benchmark_id)


async def fetch_prompt_sources(
    prepared: workspace.RepoReadInput | None,
    github: GithubApp | None,
    *,
    admitted: bool = False,
) -> workspace.RepoRead | None:
    """Fetch remote prompt sources without a database session or transaction."""
    if prepared is None:
        return None
    if github is None:
        raise HTTPException(503, "GitHub repositories are not configured")
    return await workspace.fetch_repo_read(prepared, github, admitted=admitted)
