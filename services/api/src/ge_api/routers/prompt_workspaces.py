"""A repository benchmark's prompt workspace: list the prompts its repository declares,
edit them on the platform, and build the skill overlays a comparison runs."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse

from ge_api import prompt_listing_limits
from ge_api.deps import (
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    Github,
    GithubCallback,
    Storage,
    UploadSlot,
)
from ge_api.prompt_workspace_schemas import (
    InstructionsEdit,
    InstructionsEditRead,
    PromptEditRead,
    PromptListingRead,
    PromptOverlaysRead,
    PromptPicks,
    PromptPullRequestPush,
    PromptPullRequestRead,
    PromptPullRequestStart,
    PromptRecoveryPrecondition,
    PromptTreeRead,
    PromptViewRead,
    PromptViewWrite,
)
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.prompt_workspaces import (
    build_overlays,
    clear_picks,
    discard_prompt_file,
    edit_instructions,
    fetch_repo_read,
    list_prepared_prompts,
    load_base,
    prepare_repo_read,
    prompt_tree,
    push_pull_request,
    read_prompt_file,
    save_prompt_file,
    save_view,
    set_picks,
)
from ge_api.workspace_errors import WORKSPACE_FAILURES, workspace_error
from ge_core.github_app import (
    GithubAuthorizationFailed,
    authorize_url,
    check_pull_state,
    pull_state,
)

router = APIRouter(prefix="/custom-benchmarks", tags=["custom-benchmarks"])

_ERRORS: dict[int | str, dict[str, str]] = {
    404: {"description": "No repository benchmark of the caller's with this id"},
    409: {"description": "The repository is not imported, or GitHub refuses the read"},
    422: {"description": "The path or change is not one the workspace can take"},
    502: {"description": "GitHub did not answer"},
}


def _recovery_precondition(
    x_prompt_draft_id: Annotated[UUID | None, Header()] = None,
    x_prompt_revision_id: Annotated[UUID | None, Header()] = None,
) -> PromptRecoveryPrecondition | None:
    """Require both identity headers before treating a request as recovery."""
    if (x_prompt_draft_id is None) != (x_prompt_revision_id is None):
        raise HTTPException(
            422, "Recovery requires both prompt draft and revision headers"
        )
    if x_prompt_draft_id is None or x_prompt_revision_id is None:
        return None
    return PromptRecoveryPrecondition(
        draft_id=x_prompt_draft_id, revision_id=x_prompt_revision_id
    )


RecoveryPrecondition = Annotated[
    PromptRecoveryPrecondition | None, Depends(_recovery_precondition)
]


async def _capped_body(request: Request) -> bytes:
    """The request body, refused with 413 once it passes the draft file cap."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_FILE_BYTES:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"a prompt file is at most {MAX_FILE_BYTES} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get(
    "/{benchmark_id}/prompts",
    response_model=PromptListingRead,
    responses=_ERRORS | {429: {"description": "Prompt listing is busy; retry shortly"}},
    summary="The prompts a repository benchmark's repository declares",
)
async def read_prompts(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    github: Github,
) -> PromptListingRead:
    """Skill folders and template files at the imported commit, and each task's
    instruction, with the workspace's edits marked."""
    try:
        prepared = await prepare_repo_read(session, principal, benchmark_id)
        with prompt_listing_limits.listing_slot(principal.user_id):
            await session.commit()
            fetched = await fetch_repo_read(prepared, github, admitted=True)
            listing = await list_prepared_prompts(
                session,
                storage,
                principal,
                benchmark_id,
                github,
                prepared=fetched,
            )
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return listing


@router.put(
    "/{benchmark_id}/prompts/view",
    response_model=PromptViewRead,
    responses=_ERRORS,
    summary="Remember the caller's ticked prompt files and bulk-edit tasks",
)
async def put_view(
    benchmark_id: UUID,
    body: PromptViewWrite,
    principal: CurrentUser,
    session: DbSession,
) -> PromptViewRead:
    """The caller's own ticks, kept per benchmark so any browser reopens them."""
    try:
        view = await save_view(session, principal, benchmark_id, body)
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return view


@router.get(
    "/{benchmark_id}/prompts/files/{path:path}",
    response_class=StreamingResponse,
    responses=_ERRORS
    | {429: {"description": "Prompt preparation is busy; retry shortly"}},
    summary="One prompt file as the workspace has it",
)
async def read_file(
    benchmark_id: UUID,
    path: str,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    github: Github,
    recovery: RecoveryPrecondition,
) -> StreamingResponse:
    """The edit when the workspace holds one, else the committed file."""
    try:
        chunks = await read_prompt_file(
            session, storage, principal, github, benchmark_id, path, recovery=recovery
        )
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return StreamingResponse(chunks, media_type="text/plain; charset=utf-8")


@router.put(
    "/{benchmark_id}/prompts/files/{path:path}",
    response_model=PromptEditRead,
    responses=_ERRORS
    | {
        413: {"description": "The body passes the file cap"},
        429: {"description": "Prompt preparation is busy; retry shortly"},
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "text/plain": {"schema": {"type": "string", "format": "binary"}}
            },
            "required": True,
        }
    },
    summary="Keep an edited prompt file on the platform",
)
async def put_file(
    benchmark_id: UUID,
    path: str,
    request: Request,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    github: Github,
    _slot: UploadSlot,
    recovery: RecoveryPrecondition,
) -> PromptEditRead:
    """The body is the file's whole new content; saving what the commit holds clears
    the edit."""
    data = await _capped_body(request)
    try:
        edit = await save_prompt_file(
            session,
            storage,
            principal,
            github,
            benchmark_id,
            path,
            data,
            recovery=recovery,
        )
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return edit


@router.delete(
    "/{benchmark_id}/prompts/files/{path:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_ERRORS
    | {429: {"description": "Prompt preparation is busy; retry shortly"}},
    summary="Discard an edit and return the file to its committed content",
)
async def discard_file(
    benchmark_id: UUID,
    path: str,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    recovery: RecoveryPrecondition,
) -> Response:
    """Drops the edited copy, or writes an instruction's committed text back."""
    try:
        await discard_prompt_file(
            session, storage, principal, benchmark_id, path, recovery=recovery
        )
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{benchmark_id}/prompts/overlays",
    response_model=PromptOverlaysRead,
    responses=_ERRORS | {429: {"description": "Prompt listing is busy; retry shortly"}},
    summary="Build the skill overlays of the committed and the edited prompts",
)
async def post_overlays(
    benchmark_id: UUID,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    github: Github,
    services: CoreServices,
    _slot: UploadSlot,
) -> PromptOverlaysRead:
    """Whole skill folders for both arms of a comparison, each overlay the benchmark
    owner's; the edited arm is the committed overlay when no skill file is edited."""
    try:
        overlays = await build_overlays(
            session,
            storage,
            principal,
            github,
            benchmark_id,
            key_prefix=services.settings.identity.api_key_prefix,
        )
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return overlays


@router.post(
    "/{benchmark_id}/prompts/instructions",
    response_model=InstructionsEditRead,
    responses=_ERRORS,
    summary="Replace or append text in many tasks' instructions at once",
)
async def post_instructions(
    benchmark_id: UUID,
    body: InstructionsEdit,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    _slot: UploadSlot,
) -> InstructionsEditRead:
    """One edit for every selected task, kept in each task's draft; tasks the edit
    leaves as they were are listed with the reason."""
    try:
        outcome = await edit_instructions(
            session, storage, principal, benchmark_id, body
        )
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return outcome


@router.get(
    "/{benchmark_id}/prompts/tree",
    response_model=PromptTreeRead,
    responses=_ERRORS | {429: {"description": "Prompt listing is busy; retry shortly"}},
    summary="The repository's folders and files at the imported commit",
)
async def read_tree(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    github: Github,
) -> PromptTreeRead:
    """Every folder and file of the imported commit, to pick prompts from."""
    try:
        tree = await prompt_tree(session, principal, benchmark_id, github)
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return tree


@router.put(
    "/{benchmark_id}/prompts/picks",
    response_model=PromptPicks,
    responses=_ERRORS | {429: {"description": "Prompt listing is busy; retry shortly"}},
    summary="Pick the prompts this benchmark edits, in place of ge.toml",
)
async def put_picks(
    benchmark_id: UUID,
    body: PromptPicks,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    github: Github,
) -> PromptPicks:
    """Skill folders and files of the imported commit; each must exist there."""
    try:
        prepared = await prepare_repo_read(
            session, principal, benchmark_id, writable=True
        )
        with prompt_listing_limits.listing_slot(principal.user_id):
            await session.commit()
            fetched = await fetch_repo_read(prepared, github, admitted=True)
            await set_picks(
                session,
                storage,
                principal,
                benchmark_id,
                github,
                body,
                prepared=fetched,
            )
            await session.commit()
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    return body


@router.delete(
    "/{benchmark_id}/prompts/picks",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_ERRORS,
    summary="Forget the picked prompts, so ge.toml applies again",
)
async def delete_picks(
    benchmark_id: UUID, principal: Contributor, session: DbSession
) -> Response:
    """The manifest's `[prompts]` lists this benchmark's prompts again."""
    try:
        await clear_picks(session, principal, benchmark_id)
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{benchmark_id}/prompts/pull-request/start",
    response_model=PromptPullRequestStart,
    responses=_ERRORS,
    summary="Where to sign in to GitHub to open this benchmark's pull request",
)
async def start_pull_request(
    benchmark_id: UUID,
    principal: Contributor,
    session: DbSession,
    github: Github,
    callback: GithubCallback = None,
) -> PromptPullRequestStart:
    """GitHub's sign-in, with a state naming this benchmark that only the caller can
    complete; the callback hands the code to the push route."""
    try:
        await load_base(session, principal, benchmark_id, writable=True)
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    state = pull_state(github.config, principal.user_id, str(benchmark_id))
    return PromptPullRequestStart(
        authorize_url=authorize_url(github.config, state, callback)
    )


@router.post(
    "/{benchmark_id}/prompts/pull-request",
    response_model=PromptPullRequestRead,
    responses={
        **_ERRORS,
        403: {"description": "The sign-in is not this caller's"},
        429: {"description": "Prompt listing is busy; retry shortly"},
    },
    summary="Commit the edits as the owner and open or update the pull request",
)
async def post_pull_request(
    benchmark_id: UUID,
    body: PromptPullRequestPush,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    github: Github,
    _slot: UploadSlot,
) -> PromptPullRequestRead:
    """Exchanges GitHub's code for a user token, pushes one commit and revokes the
    token; a state started for another benchmark or user is refused first."""
    try:
        named = check_pull_state(github.config, principal.user_id, body.state)
        if named != str(benchmark_id):
            raise GithubAuthorizationFailed(
                "start the pull request from this benchmark"
            )
        pushed = await push_pull_request(
            session, storage, principal, benchmark_id, github, body.code
        )
    except GithubAuthorizationFailed as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except WORKSPACE_FAILURES as exc:
        raise workspace_error(exc) from exc
    await session.commit()
    return pushed
