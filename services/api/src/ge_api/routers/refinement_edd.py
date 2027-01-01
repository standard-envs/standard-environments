"""Owner-only proxy for the hosted EDD whiteboard (ADR-0133)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from ge_api.deps import (
    CurrentUser,
    DbSession,
    Refinement,
    SessionUser,
    require_refinement,
)
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_claim import OwnedWorkflows

router = APIRouter(
    prefix="/refinement/edd",
    tags=["refinement"],
    dependencies=[Depends(require_refinement)],
)

#: The same shape the refinement service accepts for a board id.
BOARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,95}$")
NO_SUCH_BOARD = "Board not found"
_NO_BOARD: dict[int | str, dict[str, Any]] = {
    404: {"description": "Board not found, or refinement is not set up"}
}
_REFUSED: dict[int | str, dict[str, Any]] = {
    422: {"description": "The service refused this"}
}


def _board_id(board_id: str) -> str:
    """A board id the service can store, or 404 before anything is forwarded."""
    if not BOARD_ID_RE.fullmatch(board_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SUCH_BOARD)
    return board_id


BoardId = Annotated[str, Depends(_board_id)]


def _own(user_id: str, *, may_act: bool) -> OwnedWorkflows:
    """The caller's own boards, with action narrowed to what this route does."""
    return OwnedWorkflows(user_id, (), may_act=may_act)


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

    port_base: Annotated[int, Field(ge=1024, le=64500)] | None = None


@router.get("/templates", response_model=dict[str, Any], summary="The EDD templates")
async def list_templates(
    principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """The service's template list for the caller."""
    return await refinement.read(
        principal.user_id, _own(principal.user_id, may_act=False), "/v1/edd/templates"
    )


@router.get("/boards", response_model=dict[str, Any], summary="The caller's EDD boards")
async def list_boards(principal: CurrentUser, refinement: Refinement) -> dict[str, Any]:
    """The service's boards for the caller."""
    return await refinement.read(
        principal.user_id, _own(principal.user_id, may_act=False), "/v1/edd/boards"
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
        _own(principal.user_id, may_act=False),
        f"/v1/edd/boards/{board_id}",
        missing=NO_SUCH_BOARD,
    )


@router.put(
    "/boards/{board_id}",
    response_model=dict[str, Any],
    summary="Replace one of the caller's EDD boards",
    responses={**_NO_BOARD, **_REFUSED},
)
async def update_board(
    board_id: BoardId,
    sent: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """The board after the service stores the sent document."""
    return await _change(
        principal, session, refinement, "PUT", f"/v1/edd/boards/{board_id}", sent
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
        principal, session, refinement, "DELETE", f"/v1/edd/boards/{board_id}", None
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
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id, may_act=False),
        f"/v1/edd/boards/{board_id}/brief",
        body=(sent or BriefRequest()).model_dump(),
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
    sent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The service's validation of the stored board, or of the sent document."""
    _check_preview(sent)
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id, may_act=False),
        f"/v1/edd/boards/{board_id}/validate",
        body=sent,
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
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id, may_act=False),
        f"/v1/edd/boards/{board_id}/scaffold-preview",
        body=(sent or ScaffoldPreview()).model_dump(),
        missing=NO_SUCH_BOARD,
    )


def _check_preview(sent: dict[str, Any] | None) -> None:
    """Refuse a port base the service would refuse, before the call."""
    if sent is None or "port_base" not in sent or sent["port_base"] is None:
        return
    port = sent["port_base"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 64500:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid port base")


async def _change(
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    method: Literal["POST", "PUT", "DELETE"],
    path: str,
    body: dict[str, Any] | None,
) -> dict[str, Any]:
    """One stored change, then a notice for the caller's open eval pages."""

    async def tell(_rounds: list[str]) -> None:
        """Tell the caller's pages that their boards changed."""
        await notify_refinement(session, evals_of=principal.user_id)
        await session.commit()

    return await refinement.write(
        principal.user_id,
        _own(principal.user_id, may_act=True),
        path,
        body,
        tell,
        method=method,
        missing=NO_SUCH_BOARD if "/boards/" in path else None,
    )
