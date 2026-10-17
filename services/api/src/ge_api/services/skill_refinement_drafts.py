"""Apply a reviewed immutable skill candidate to its unchanged Prompts workspace."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    PromptWorkspace,
    PromptWorkspaceFile,
    RepoBenchmark,
    RepoSource,
)
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.prompt_workspaces import RepoPrompts
from ge_api.services.skill_overlays import SkillOverlayNotFound, load_skill_overlay
from ge_api.services.skill_refinement_targets import editable_overlay_path
from ge_api.services.task_tree import TaskTreeError, read_manifest, read_manifest_file
from ge_api.workspace_errors import WORKSPACE_FAILURES, workspace_error
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


@dataclass(frozen=True)
class PromptSnapshot:
    """Prompts provenance with the locked workspace and authorized repository."""

    provenance: dict[str, Any]
    workspace: PromptWorkspace
    repo: RepoPrompts


async def prompt_snapshot(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    benchmark_id: UUID,
    github: GithubApp,
) -> PromptSnapshot:
    """Lock source and workspace, retaining provenance and skill edit revisions."""
    link = await db.get(
        RepoBenchmark, benchmark_id, with_for_update=True, populate_existing=True
    )
    if link is not None:
        await db.get(
            RepoSource, link.source_id, with_for_update=True, populate_existing=True
        )
    base = await workspace.load_base(db, principal, benchmark_id, writable=True)
    current = await workspace.synchronize_workspace(
        db, storage, principal, base, create=True
    )
    assert current is not None
    repo = await workspace.open_repo(db, base, github)
    folders = workspace.skill_files(repo.tree, repo.prompts.skills)
    paths = dict(
        zip(
            workspace.skill_overlay_paths(folders),
            (entry.path for files in folders.values() for entry in files),
            strict=True,
        )
    )
    edits = await db.scalars(
        sa.select(PromptWorkspaceFile)
        .where(PromptWorkspaceFile.workspace_id == current.workspace_id)
        .execution_options(populate_existing=True)
    )
    provenance = {
        "owner_id": base.benchmark.owner_id,
        "source_id": str(base.source.source_id),
        "source_owner_id": base.source.owner_id,
        "repository_id": base.source.github_repo_id,
        "installation_id": base.source.installation_id,
        "import_id": str(base.imported.import_id),
        "commit": base.imported.commit_sha,
        "manifest_path": base.imported.manifest_path,
        "skills": repo.prompts.skills,
        "picked_skills": current.picked_skills,
        "paths": paths,
        "edits": {
            path: [edit.digest, edit.base_blob_sha, edit.updated_at.isoformat()]
            for edit in edits
            if (path := edit.path) in paths.values()
        },
    }

    return PromptSnapshot(provenance, current, repo)


async def apply_prompt_draft(
    db: AsyncSession,
    principal: Principal,
    row: SkillRefinement,
    reviewed_overlay_id: UUID | None,
    record: dict[str, Any],
    storage: ObjectStorage,
    github: GithubApp,
    key_prefix: str,
) -> None:
    """Validate the whole frozen tree before saving any candidate file atomically."""
    if (
        not row.target.get("prompt_workspace")
        or row.status != "proposed"
        or row.candidate_overlay_id is None
        or reviewed_overlay_id != row.candidate_overlay_id
    ):
        raise HTTPException(
            409, "Review the proposed Prompts candidate before applying"
        )
    frozen = row.target.get("prompt_snapshot")
    if not frozen:
        raise HTTPException(409, "Prepare a new refinement to apply it to Prompts")
    benchmark_id = UUID(row.target["benchmark_id"])
    try:
        async with db.begin_nested():
            current = await prompt_snapshot(
                db, storage, principal, benchmark_id, github
            )
            receipt = next(
                (
                    item
                    for item in row.feedback
                    if item.get("decision") == "apply_draft"
                    and item.get("refinement_id") == str(row.refinement_id)
                ),
                None,
            )
            expected = receipt["prompt_snapshot"] if receipt else frozen
            if current.provenance != expected:
                raise HTTPException(409, "Prompts changed; prepare a new refinement")
            baseline = await load_skill_overlay(db, principal, row.base_overlay_id)
            if baseline.manifest_digest != row.target["prompt_baseline_digest"]:
                raise HTTPException(
                    409,
                    "Reset the private skill default and prepare a new "
                    "Prompts refinement",
                )
            candidate = await load_skill_overlay(
                db, principal, row.candidate_overlay_id
            )
            before = {
                e.path: e
                for e in await read_manifest(storage, baseline.manifest_digest)
            }
            after = {
                e.path: e
                for e in await read_manifest(storage, candidate.manifest_digest)
            }
            changed = [path for path in before if before[path] != after.get(path)]
            if (
                before.keys() != after.keys()
                or not changed
                or any(
                    path not in row.target["paths"]
                    or path not in frozen["paths"]
                    or not editable_overlay_path(path)
                    or before[path].directory
                    or after[path].directory
                    or before[path].mode != after[path].mode
                    for path in changed
                )
            ):
                raise HTTPException(
                    409, "Candidate changes exceed the reviewed editable files"
                )
            overlays = await workspace.build_overlays(
                db,
                storage,
                principal,
                github,
                benchmark_id,
                key_prefix=key_prefix,
                preserve_transaction=True,
            )
            live = (
                await load_skill_overlay(db, principal, overlays.edited_overlay_id)
                if overlays.edited_overlay_id
                else None
            )
            expected_digest = (
                candidate.manifest_digest
                if receipt
                else row.target["prompt_baseline_digest"]
            )
            if live is None or live.manifest_digest != expected_digest:
                raise HTTPException(409, "Prompts changed; prepare a new refinement")
            if live.overlay_id != overlays.committed_overlay_id:
                await db.delete(live)
            if receipt:
                if receipt["candidate_digest"] != candidate.manifest_digest:
                    raise HTTPException(409, "The reviewed candidate changed")
                return
            contents = {
                path: (
                    await read_manifest_file(storage, tuple(after.values()), path)
                ).content.encode()
                for path in changed
            }
            await workspace.save_prompt_files(
                db,
                storage,
                current.workspace,
                current.repo,
                {frozen["paths"][path]: data for path, data in contents.items()},
            )
            await db.flush()
            record.update(
                refinement_id=str(row.refinement_id),
                candidate_digest=candidate.manifest_digest,
                prompt_snapshot=(
                    await prompt_snapshot(db, storage, principal, benchmark_id, github)
                ).provenance,
                outcome="Saved reviewed changes as Prompts drafts. "
                "Test them before opening a pull request.",
            )
            row.feedback = [*row.feedback, record]
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    except (TaskTreeError, SkillOverlayNotFound) as exc:
        raise HTTPException(409, "Retained candidate files are unavailable") from exc
