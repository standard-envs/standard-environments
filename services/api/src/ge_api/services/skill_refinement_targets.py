"""Project canonical Prompts skills into eligible refinement paths."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import prompt_workspaces as workspace
from ge_core.github_app import GithubApp
from ge_core.ports.identity import Principal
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


async def prompt_paths(
    db: AsyncSession, principal: Principal, benchmark_id: UUID, github: GithubApp
) -> list[str]:
    """Use the same overlay naming validation as execution for enabled skills."""
    base = await workspace.load_base(db, principal, benchmark_id)
    repo = await workspace.open_repo(db, base, github)
    return [
        path
        for path in workspace.skill_overlay_paths(
            workspace.skill_files(repo.tree, repo.prompts.skills)
        )
        if editable_overlay_path(path)
    ]
