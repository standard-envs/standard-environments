"""Bounded repository scans for refinement writes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from ge_api.deps import CoreServices, DbSession, Github, SessionUser
from ge_api.services.refinement_service import NOT_ACCEPTED
from ge_api.services.repo_sources import RepoSourceNotFound, SourceUnavailable
from ge_api.services.repo_tree_scan import (
    RepoScanBusy,
    RepoScanner,
    RepoTreeTooLarge,
    ScannedRepoTree,
    repo_scans,
)
from ge_core.github_app import GithubFileMissing

# STA-2089, 2027-01-01: local tests ran 101 scans on one board and sent 25.9 MB
# for eight trees before a simulated refusal.
MAX_REPOS = 100
# STA-2089, 2027-01-01: 100 branch aliases for one commit made 700 simulated
# GitHub requests. Bound branch lookups even when the archives are small.
_MAX_SCAN_GROUPS = 20
# STA-2089, 2027-01-01: a local generation request sent 5,001 files across
# three trees before the refinement validator rejected it.
_MAX_FILES = 5_000
# STA-2089, 2027-01-01: a local request forwarded 8,000,001 note characters
# before the service validator refused it. Share the tree allowance with notes.
_MAX_CHARS = 8_000_000

SCAN_RESPONSES: dict[int | str, dict[str, Any]] = {
    402: {"description": "The refinement service requires payment"},
    429: {"description": "The owner or API process is busy scanning repositories"},
    502: {"description": "Could not read the repository from GitHub"},
    503: {"description": "GitHub is not configured or refinement is unavailable"},
}


class RepoSelection(BaseModel):
    """A branch and folder on one of the caller's GitHub connections."""

    model_config = ConfigDict(extra="forbid")

    repo_source_id: UUID
    folder: str | None = None
    ref: str | None = None

    def identity(self) -> tuple[UUID, str | None, str | None]:
        """Identify a selection independently of its role or notes."""
        return self.repo_source_id, self.ref, self.folder or None

    def payload(self, tree: ScannedRepoTree) -> dict[str, Any]:
        """Pin the tree while keeping the selection path stable across commits."""
        branch = "default" if self.ref is None else "branch/" + quote(self.ref, safe="")
        return {
            "repo_name": tree.full_name,
            "files": tree.files,
            "source_id": str(tree.source_id),
            "commit_sha": tree.commit_sha,
            "logical_path": f"{tree.source_id}/{branch}",
            **self.model_dump(include={"role"}, exclude_none=True),
        }


def distinct_selections[T: RepoSelection](repos: list[T]) -> list[T]:
    """Bound branch lookups and reject duplicate selections before scanning."""
    if len({r.identity() for r in repos}) != len(repos):
        raise ValueError("Duplicate repository selection.")
    if len({(r.repo_source_id, r.ref) for r in repos}) > _MAX_SCAN_GROUPS:
        raise ValueError("Too many repository and branch combinations.")
    return repos


async def _scan(
    scanner: RepoScanner, group: list[RepoSelection], max_files: int, max_chars: int
) -> list[ScannedRepoTree]:
    """Read the selected branches and folders under one connection's access."""
    try:
        return await scanner(
            group[0].repo_source_id,
            selections=[(selection.ref, selection.folder) for selection in group],
            max_files=max_files,
            max_chars=max_chars,
        )
    except RepoSourceNotFound:
        raise HTTPException(404, "Repository source not found") from None
    except (SourceUnavailable, GithubFileMissing):
        raise HTTPException(
            409, "The repository, branch or archive is no longer available."
        ) from None
    except httpx.HTTPError:
        raise HTTPException(502, "Could not read the repository from GitHub.") from None
    except RepoTreeTooLarge:
        raise HTTPException(
            422, "Repository scans exceed the file or text limit."
        ) from None
    except ValueError:
        raise HTTPException(
            422, "Invalid repository path, branch or archive."
        ) from None


@asynccontextmanager
async def scanned_repos(
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    github: Github,
    selections: Sequence[RepoSelection],
    *,
    notes_size: int = 0,
) -> AsyncIterator[list[dict[str, Any]]]:
    """Keep a scan slot through delivery and hide code quoted by service refusals."""
    try:
        with repo_scans(
            session,
            principal,
            github,
            key_prefix=services.settings.identity.api_key_prefix,
        ) as scanner:
            repos = await _trees(scanner, selections, notes_size)
            try:
                yield repos
            except HTTPException as exc:
                if exc.status_code in (402, 409, 422):
                    detail = exc.detail
                    if isinstance(detail, dict):
                        raise HTTPException(
                            exc.status_code, {**detail, "summary": NOT_ACCEPTED}
                        ) from None
                    raise HTTPException(exc.status_code, NOT_ACCEPTED) from None
                raise
    except RepoScanBusy:
        raise HTTPException(
            429, "Repository scans are busy. Try again later."
        ) from None


async def _trees(
    scanner: RepoScanner, selections: Sequence[RepoSelection], notes_size: int
) -> list[dict[str, Any]]:
    """Reserve space for notes and share the remaining budget across connections."""
    files_left = _MAX_FILES
    chars_left = _MAX_CHARS - notes_size
    if chars_left < 0:
        raise HTTPException(422, "Repository notes exceed the board's text limit.")
    groups: dict[UUID, list[int]] = {}
    for index, selection in enumerate(selections):
        groups.setdefault(selection.repo_source_id, []).append(index)
    repos: list[dict[str, Any]] = [{} for _ in selections]
    for indexes in groups.values():
        group = [selections[index] for index in indexes]
        trees = await _scan(scanner, group, files_left, chars_left)
        for index, tree in zip(indexes, trees, strict=True):
            files_left -= len(tree.files)
            chars_left -= sum(
                len(path) + len(text) for path, text in tree.files.items()
            )
            repos[index] = selections[index].payload(tree)
    return repos
