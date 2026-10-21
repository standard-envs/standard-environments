"""Project canonical Prompts skills into eligible refinement paths."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import SkillOverlay
from ge_api.refinement_schemas import RefinementCreate
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.skill_overlays import load_skill_overlay
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.skill_refinement import EDITABLE_PROSE_SUFFIXES, is_normalized_relative


def editable_overlay_path(path: str) -> bool:
    """Only prose outside verifier/solution trees is eligible for overlay refinement."""
    parts = path.lower().split("/")
    return (
        is_normalized_relative(path)
        and path.endswith(EDITABLE_PROSE_SUFFIXES)
        and not set(parts).intersection(
            {"tests", "solution", "grader", "rubric", "verifier"}
        )
    )


async def prompt_sources(
    db: AsyncSession, principal: Principal, benchmark_id: UUID, github: GithubApp
) -> tuple[dict[str, str], list[str]]:
    """Return eligible overlay sources alongside their actual enabled skill roots."""
    base = await workspace.load_base(db, principal, benchmark_id)
    repo = await workspace.open_repo(db, base, github, principal)
    folders = workspace.skill_files(repo.tree, repo.prompts.skills)
    return {
        path: source
        for path, source in workspace.skill_source_paths(folders).items()
        if editable_overlay_path(path)
    }, list(folders)


async def prompt_default_paths(
    db: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    sources: dict[str, str],
    *,
    skill_roots: list[str],
) -> list[str]:
    """Project the shared saved selection or entrypoint defaults onto skill paths."""
    view = await workspace.read_view(db, principal, benchmark_id)
    selected = set(
        workspace.effective_prompt_paths(
            view, list(sources.values()), [], skill_roots=skill_roots
        )
    )
    return [path for path, source in sources.items() if source in selected]


async def prompt_workspace_baseline(
    db: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    request: RefinementCreate,
    enabled_paths: list[str] | None,
    benchmark_id: UUID | None,
    github: GithubApp | None,
    key_prefix: str,
) -> SkillOverlay:
    """Validate selected Prompts files and freeze their edited baseline."""
    if not enabled_paths or not set(request.editable_paths).issubset(enabled_paths):
        raise HTTPException(
            422,
            "Select editable files from this benchmark's enabled Prompts skills",
        )
    assert benchmark_id is not None and github is not None
    overlays = await workspace.build_overlays(
        db,
        storage,
        principal,
        github,
        benchmark_id,
        key_prefix=key_prefix,
        preserve_transaction=True,
    )
    if overlays.edited_overlay_id is None:
        raise HTTPException(422, "Select this benchmark's enabled Prompts skills")
    return await load_skill_overlay(db, principal, overlays.edited_overlay_id)
