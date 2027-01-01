"""Owner-only proxy for the hosted EDD whiteboard (ADR-0133)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    Github,
    Refinement,
    SessionUser,
    require_refinement,
)
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_claim import OwnedWorkflows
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

router = APIRouter(
    prefix="/refinement/edd",
    tags=["refinement"],
    dependencies=[Depends(require_refinement)],
)

#: What is safe in the service's address. How long an id may be is the service's rule.
BOARD_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
REPO_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
NO_SUCH_BOARD = "Board not found"
_NO_BOARD: dict[int | str, dict[str, Any]] = {
    404: {"description": "Board not found, or refinement is not set up"}
}
_REFUSED: dict[int | str, dict[str, Any]] = {
    422: {"description": "The service refused this"}
}


def _board_id(board_id: str) -> str:
    """A board id that is safe to forward, or 404 before the call."""
    if not BOARD_ID_RE.fullmatch(board_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_BOARD)
    return board_id


BoardId = Annotated[str, Depends(_board_id)]


#: A port base the service's scaffold can use.
PortBase = Annotated[int, Field(ge=1024, le=64500)]


def _own(user_id: str) -> OwnedWorkflows:
    """The caller as owner of no workflow: a board belongs to a person alone."""
    return OwnedWorkflows(user_id, ())


class _Sent(BaseModel):
    """A body with only the fields named here."""

    model_config = ConfigDict(extra="forbid")


class CreateBoard(_Sent):
    """A new board, matching the service's create body."""

    id: str | None = None
    name: str = "New EDD Board"
    goal: str = ""
    template_id: str | None = None
    template_repo: str | None = None


class ScanRepoRequest(_Sent):
    """A connected GitHub source and the branch and folder to scan."""

    repo_source_id: UUID
    folder: str | None = None
    ref: str | None = None
    role: Literal["target_repo", "template", "legacy_agent", "recon_notes"] | None = (
        None
    )
    notes: str = ""


# STA-2089, 2027-01-01: local tests ran 101 scans on one board and sent 25.9 MB
# for eight trees before a simulated refusal.
_MAX_REPOS = 100
# STA-2089, 2027-01-01: 100 branch aliases for one commit made 700 simulated
# GitHub requests. Bound branch lookups even when the archives are small.
_MAX_SCAN_GROUPS = 20
# STA-2089, 2027-01-01: a local generation request sent 5,001 files across
# three trees before the refinement validator rejected it.
_MAX_FILES = 5_000
# STA-2089, 2027-01-01: a local request forwarded 8,000,001 note characters
# before the service validator refused it. Share the tree allowance with notes.
_MAX_CHARS = 8_000_000
_REPO_WRITE_RESPONSES: dict[int | str, dict[str, Any]] = {
    402: {"description": "The refinement service requires payment"},
    404: {"description": "Board or repository not found, or refinement is not set up"},
    409: {"description": "The change conflicts with the board"},
    **_REFUSED,
    503: {"description": "Refinement is unavailable"},
}
_SCAN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_REPO_WRITE_RESPONSES,
    404: {"description": "Board or source not found, or refinement is not set up"},
    409: {
        "description": "Repository, branch or archive unavailable, or board conflict"
    },
    422: {"description": "Invalid or oversized scan request, or service refusal"},
    429: {"description": "The owner or API process is busy scanning repositories"},
    502: {"description": "Could not read the repository from GitHub"},
    503: {"description": "GitHub is not configured or refinement is unavailable"},
}


class GenerateBoard(_Sent):
    """The repositories for whole-board generation."""

    repos: list[ScanRepoRequest] = Field(min_length=1, max_length=_MAX_REPOS)
    include_agent_placeholder: bool = True

    @field_validator("repos")
    @classmethod
    def distinct_selections(cls, repos: list[ScanRepoRequest]) -> list[ScanRepoRequest]:
        """Reject repeated shelf entries before opening any repository."""
        selections = {(r.repo_source_id, r.ref, r.folder or None) for r in repos}
        if len(selections) != len(repos):
            raise ValueError("Select each repository branch and folder once.")
        if len({(r.repo_source_id, r.ref) for r in repos}) > _MAX_SCAN_GROUPS:
            raise ValueError("Too many repository and branch combinations.")
        return repos


class LogIteration(_Sent):
    """One iteration appended to a board."""

    phase: str = "run_eval"
    model_used: str = ""
    summary: str = ""
    what_broke: str = ""
    fix_plan: str = ""
    path_results: dict[str, str] | None = None
    linked_eval_id: str | None = None
    linked_session_id: str | None = None
    linked_state_pack_id: str | None = None


class BriefRequest(_Sent):
    """Which stage a preview brief is for."""

    stage: Literal[
        "seed_world",
        "design_and_build",
        "analyze_local",
        "run_and_debug",
        "graduate_to_eval",
    ] = "design_and_build"


class ScaffoldPreview(_Sent):
    """An optional port base for a scaffold preview."""

    port_base: PortBase | None = None


class ValidateBoard(BaseModel):
    """A candidate board, forwarded as sent. The service uses it if it has a graph."""

    model_config = ConfigDict(extra="allow")

    port_base: PortBase | None = None


@router.get("/templates", response_model=dict[str, Any], summary="The EDD templates")
async def list_templates(
    principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """The service's template list for the caller."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/edd/templates",
        may_act=False,
    )


@router.get("/boards", response_model=dict[str, Any], summary="The caller's EDD boards")
async def list_boards(principal: CurrentUser, refinement: Refinement) -> dict[str, Any]:
    """The service's boards for the caller."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/edd/boards",
        may_act=False,
    )


@router.post(
    "/boards",
    response_model=dict[str, Any],
    summary="Create one of the caller's EDD boards",
    responses=_REFUSED,
)
async def create_board(
    sent: CreateBoard,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The board the service stored, and a notice for the caller's open pages."""
    return await _change(
        principal, session, refinement, "POST", "/v1/edd/boards", sent.model_dump()
    )


@router.get(
    "/boards/{board_id}",
    response_model=dict[str, Any],
    summary="One of the caller's EDD boards",
    responses=_NO_BOARD,
)
async def get_board(
    board_id: BoardId, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """The service's document for one board."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/edd/boards/{board_id}",
        missing=NO_SUCH_BOARD,
        may_act=False,
    )


@router.put(
    "/boards/{board_id}",
    response_model=dict[str, Any],
    summary="Update one of the caller's EDD boards",
    responses={**_NO_BOARD, **_REFUSED},
)
async def update_board(
    board_id: BoardId,
    sent: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The board after the service stores the sent fields over its own."""
    return await _change(
        principal,
        session,
        refinement,
        "PUT",
        f"/v1/edd/boards/{board_id}",
        sent,
        missing=NO_SUCH_BOARD,
    )


@router.delete(
    "/boards/{board_id}",
    response_model=dict[str, Any],
    summary="Delete one of the caller's EDD boards",
    responses=_NO_BOARD,
)
async def delete_board(
    board_id: BoardId,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The service's record of the deletion."""
    return await _change(
        principal,
        session,
        refinement,
        "DELETE",
        f"/v1/edd/boards/{board_id}",
        None,
        missing=NO_SUCH_BOARD,
    )


async def _scan(
    scanner: RepoScanner, group: list[ScanRepoRequest], max_files: int, max_chars: int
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
            422, "Repository scans exceed the board's file or text limit."
        ) from None
    except ValueError:
        raise HTTPException(
            422, "Invalid repository path, branch or archive."
        ) from None


def _tree_payload(sent: ScanRepoRequest, tree: ScannedRepoTree) -> dict[str, Any]:
    """Identify a shelf entry by connection, branch selection and folder."""
    # Escape branch slashes so they cannot move the folder boundary.
    branch = "default" if sent.ref is None else "branch/" + quote(sent.ref, safe="")
    path = f"{tree.source_id}/{branch}"
    # RepoTreeSpec rejects scanner warnings. The response is the saved board,
    # whose fields a client can send back on PUT.
    return {
        "repo_name": tree.full_name,
        "files": tree.files,
        "source_id": str(tree.source_id),
        "commit_sha": tree.commit_sha,
        "logical_path": f"{path}/{quote(tree.folder)}" if tree.folder else path,
        **sent.model_dump(include={"role", "notes"}, exclude_none=True),
    }


async def _tree_body(
    scanner: RepoScanner, sent: ScanRepoRequest | GenerateBoard
) -> dict[str, Any]:
    """Reserve space for notes before sharing the remaining budget across scans."""
    selections = sent.repos if isinstance(sent, GenerateBoard) else [sent]
    files_left = _MAX_FILES
    chars_left = _MAX_CHARS - sum(len(selection.notes) for selection in selections)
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
            repos[index] = _tree_payload(selections[index], tree)
    if isinstance(sent, GenerateBoard):
        return {
            "repos": repos,
            "include_agent_placeholder": sent.include_agent_placeholder,
        }
    return repos[0]


async def _send_trees(
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    refinement: Refinement,
    github: Github,
    path: str,
    sent: ScanRepoRequest | GenerateBoard,
) -> dict[str, Any]:
    """Hold the scan slot through delivery and keep refusal summaries private."""
    try:
        with repo_scans(
            session,
            principal,
            github,
            key_prefix=services.settings.identity.api_key_prefix,
        ) as scanner:
            # The scan requires the caller's own connection. Refinement checks board
            # ownership at write time, since a separate lookup could race deletion.
            body = await _tree_body(scanner, sent)
            try:
                return await _change(
                    principal,
                    session,
                    refinement,
                    "POST",
                    path,
                    body,
                    missing=NO_SUCH_BOARD,
                )
            except HTTPException as exc:
                if exc.status_code in (402, 409, 422):
                    raise HTTPException(exc.status_code, NOT_ACCEPTED) from None
                raise
    except RepoScanBusy:
        raise HTTPException(
            429, "Repository scans are busy. Try again later."
        ) from None


@router.post(
    "/boards/{board_id}/repos/scan-repo",
    summary="Attach or refresh one GitHub repository on an EDD board",
    responses=_SCAN_RESPONSES,
)
async def scan_repo(
    board_id: BoardId,
    sent: ScanRepoRequest,
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    github: Github,
    refinement: Refinement,
) -> dict[str, Any]:
    """Refresh the repository shelf without regenerating the board."""
    return await _send_trees(
        principal,
        session,
        services,
        refinement,
        github,
        f"/v1/edd/boards/{board_id}/repos/scan-tree",
        sent,
    )


@router.post(
    "/boards/{board_id}/generate",
    summary="Generate an EDD board from connected GitHub repositories",
    responses=_SCAN_RESPONSES,
)
async def generate_board(
    board_id: BoardId,
    sent: GenerateBoard,
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    github: Github,
    refinement: Refinement,
) -> dict[str, Any]:
    """Send the whole set once every repository has been authorized and scanned."""
    return await _send_trees(
        principal,
        session,
        services,
        refinement,
        github,
        f"/v1/edd/boards/{board_id}/generate-from-trees",
        sent,
    )


@router.delete(
    "/boards/{board_id}/repos/{repo_id}",
    summary="Remove a repository from an EDD board",
    responses=_REPO_WRITE_RESPONSES,
)
async def remove_repo(
    board_id: BoardId,
    repo_id: str,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Detach a board repository by its shelf ID."""
    missing = "Board or repository not found"
    if not REPO_ID_RE.fullmatch(repo_id):
        raise HTTPException(404, missing)
    return await _change(
        principal,
        session,
        refinement,
        "DELETE",
        f"/v1/edd/boards/{board_id}/repos/{repo_id}",
        None,
        missing=missing,
    )


@router.post(
    "/boards/{board_id}/iterations",
    response_model=dict[str, Any],
    summary="Append an iteration to one of the caller's EDD boards",
    responses={**_NO_BOARD, **_REFUSED},
)
async def log_iteration(
    board_id: BoardId,
    sent: LogIteration,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The board after the service appends the iteration."""
    return await _change(
        principal,
        session,
        refinement,
        "POST",
        f"/v1/edd/boards/{board_id}/iterations",
        sent.model_dump(),
        missing=NO_SUCH_BOARD,
    )


@router.post(
    "/boards/{board_id}/brief",
    response_model=dict[str, Any],
    summary="Preview a stage brief for one of the caller's EDD boards",
    responses={**_NO_BOARD, **_REFUSED},
)
async def brief(
    board_id: BoardId,
    principal: CurrentUser,
    refinement: Refinement,
    sent: BriefRequest | None = None,
) -> dict[str, Any]:
    """The service's brief. Nothing is stored, so no page is told."""
    return await refinement.preview(
        principal.user_id,
        f"/v1/edd/boards/{board_id}/brief",
        sent.model_dump() if sent else None,
        missing=NO_SUCH_BOARD,
    )


@router.post(
    "/boards/{board_id}/validate",
    response_model=dict[str, Any],
    summary="Preview validation for one of the caller's EDD boards",
    responses={**_NO_BOARD, **_REFUSED},
)
async def validate_board(
    board_id: BoardId,
    principal: CurrentUser,
    refinement: Refinement,
    sent: ValidateBoard | None = None,
) -> dict[str, Any]:
    """The service's validation of the stored board, or of the candidate sent."""
    return await refinement.preview(
        principal.user_id,
        f"/v1/edd/boards/{board_id}/validate",
        sent.model_dump(exclude_unset=True) if sent else None,
        missing=NO_SUCH_BOARD,
    )


@router.post(
    "/boards/{board_id}/scaffold-preview",
    response_model=dict[str, Any],
    summary="Preview a sandbox scaffold for one of the caller's EDD boards",
    responses={**_NO_BOARD, **_REFUSED},
)
async def scaffold_preview(
    board_id: BoardId,
    principal: CurrentUser,
    refinement: Refinement,
    sent: ScaffoldPreview | None = None,
) -> dict[str, Any]:
    """The service's scaffold. Nothing is stored, so no page is told."""
    return await refinement.preview(
        principal.user_id,
        f"/v1/edd/boards/{board_id}/scaffold-preview",
        sent.model_dump() if sent else None,
        missing=NO_SUCH_BOARD,
    )


async def _change(
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    method: Literal["POST", "PUT", "DELETE"],
    path: str,
    body: dict[str, Any] | None,
    *,
    missing: str | None = None,
) -> dict[str, Any]:
    """One stored change, then a notice for the caller's open eval pages."""

    async def tell(_rounds: list[str]) -> None:
        """Tell the caller's pages that their boards changed."""
        await notify_refinement(session, evals_of=principal.user_id)
        await session.commit()

    return await refinement.write(
        principal.user_id,
        _own(principal.user_id),
        path,
        body,
        tell,
        method=method,
        notify_on_ok=True,
        missing=missing,
    )
