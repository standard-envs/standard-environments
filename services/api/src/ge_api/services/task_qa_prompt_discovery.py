"""Prompt source discovery shared by conversation, runtime and approval reads."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RepoBenchmark
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.prompt_task_listing import project_instruction_paths
from ge_api.services.task_qa_prompt_types import PromptDiscovery
from ge_api.services.task_tree import read_visible_task_manifest
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

PROMPT_SUFFIXES = (".md", ".txt")
NOT_TEXT = "Task QA edits .md and .txt prompt files only"
CHANGED_UPSTREAM = "Changed upstream; review it in Prompts first"
RETAINED = "Recover its retained edits in Prompts first"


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
) -> PromptDiscovery:
    """Keep executable prompt files paired with their exact configured source."""
    benchmark_id = await repository_benchmark(db, row)
    items: list[dict[str, Any]] = []
    unavailable: list[dict[str, str]] = []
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
        )
        retained = (
            {item.path for item in listing.rebase_conflict.instructions}
            if listing.rebase_conflict is not None
            else set()
        )
        for skill in listing.skills:
            for file in skill.files:
                reason = (
                    NOT_TEXT
                    if not file.path.endswith(PROMPT_SUFFIXES)
                    else CHANGED_UPSTREAM
                    if file.changed_upstream
                    else None
                )
                if reason is not None:
                    unavailable.append(
                        {"path": file.path, "kind": "skill", "reason": reason}
                    )
                    continue
                items.append(
                    {"path": file.path, "kind": "skill", "commit": listing.commit}
                )
        for task in listing.tasks:
            for path in task.instruction_paths:
                if path in retained:
                    unavailable.append(
                        {"path": path, "kind": "instruction", "reason": RETAINED}
                    )
                    continue
                items.append(
                    {
                        "path": path,
                        "task_id": str(task.task_id),
                        "relative_path": path.removeprefix(task.folder + "/"),
                        "kind": "instruction",
                        "commit": listing.commit,
                    }
                )
        tick_skills, tick_instructions, roots = workspace.tick_candidates(
            listing.skills, listing.tasks
        )
        return PromptDiscovery(
            items,
            source,
            skill_roots=tuple(roots),
            edited_paths=frozenset(
                file.path
                for skill in listing.skills
                for file in skill.files
                if file.edited
            ),
            unavailable=tuple(unavailable),
            tick_skills=tuple(tick_skills),
            tick_instructions=tuple(tick_instructions),
        )
    else:
        tasks = [(UUID(value), value) for value in context.get("task_ids", [])]
    # Complete selections retain compact rows while full inputs live for one task.
    for task_id, folder in tasks:
        entries = await read_visible_task_manifest(db, storage, principal, task_id)
        relative_paths = await workspace.instruction_paths(storage, entries)
        del entries
        for path, full_path in zip(
            relative_paths,
            project_instruction_paths(folder, relative_paths),
            strict=True,
        ):
            items.append(
                {
                    "path": full_path,
                    "task_id": str(task_id),
                    "relative_path": path,
                    "kind": "instruction",
                }
            )
    return PromptDiscovery(items)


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
) -> workspace.RepoRead | None:
    """Fetch remote prompt sources without a database session or transaction."""
    if prepared is None:
        return None
    if github is None:
        raise HTTPException(503, "GitHub repositories are not configured")
    return await workspace.fetch_repo_read(prepared, github)
