"""Owner-only proxy for the hosted EDD whiteboard (ADR-0133)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    OptionalGithub,
    Refinement,
    SessionUser,
    require_refinement,
)
from ge_api.routers.refinement_repo_scan import (
    MAX_REPOS,
    SCAN_RESPONSES,
    RepoSelection,
    distinct_selections,
    scanned_repos,
)
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_claim import OwnedWorkflows
from ge_api.services.repo_tree_scan import ScannedRepoTree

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


class ScanRepoRequest(RepoSelection):
    """A connection UUID or public GitHub URL or owner/repo, with optional scope."""

    role: Literal["target_repo", "template", "legacy_agent", "recon_notes"] | None = (
        None
    )
    notes: str = ""

    def payload(self, tree: ScannedRepoTree) -> dict[str, Any]:
        """EDD stores the encoded folder in the shelf path."""
        payload = super().payload(tree)
        if tree.folder:
            payload["logical_path"] += "/" + quote(tree.folder)
        return {**payload, "notes": self.notes}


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
    **SCAN_RESPONSES,
}


class GenerateBoard(_Sent):
    """The repositories for whole-board generation."""

    repos: Annotated[
        list[ScanRepoRequest],
        Field(min_length=1, max_length=MAX_REPOS),
        AfterValidator(distinct_selections),
    ]
    include_agent_placeholder: bool = True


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


async def _send_trees(
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    refinement: Refinement,
    github: OptionalGithub,
    path: str,
    sent: ScanRepoRequest | GenerateBoard,
) -> dict[str, Any]:
    """Send the shelf entry or whole board while its scan slot is held."""
    selections = sent.repos if isinstance(sent, GenerateBoard) else [sent]
    async with scanned_repos(
        principal,
        session,
        services,
        github,
        selections,
        notes_size=sum(len(selection.notes) for selection in selections),
    ) as repos:
        body = (
            {
                "repos": repos,
                "include_agent_placeholder": sent.include_agent_placeholder,
            }
            if isinstance(sent, GenerateBoard)
            else repos[0]
        )
        return await _change(
            principal, session, refinement, "POST", path, body, missing=NO_SUCH_BOARD
        )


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
    github: OptionalGithub,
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
    summary="Generate an EDD board from public or connected GitHub repositories",
    responses=_SCAN_RESPONSES,
)
async def generate_board(
    board_id: BoardId,
    sent: GenerateBoard,
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    github: OptionalGithub,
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
