"""The routes the refinement service and its jobs call (ADR-0092); each caller proves
its Google account, and a job also proves which job it is."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict

from ge_api.deps import ApiConfig, DbSession, Github
from ge_api.services.google_callers import RefinementCaller, refinement_caller
from ge_api.services.plugin_runs import BALANCE_EXHAUSTED
from ge_api.services.refinement_jobs import (
    AdmittedJob,
    JobAdmission,
    RefinementJobMissing,
    RefinementRefused,
    RepositoryToken,
    admit_job,
    finish_job,
    job_token,
    workflow_read_token,
)

router = APIRouter(
    prefix="/internal/refinement", tags=["internal"], include_in_schema=False
)

#: The status a refusal answers with, by its code; any other is a 409.
_REFUSAL_STATUS = {
    BALANCE_EXHAUSTED: status.HTTP_402_PAYMENT_REQUIRED,
    "user_inactive": status.HTTP_403_FORBIDDEN,
    "no-access": status.HTTP_403_FORBIDDEN,
    "read_only": status.HTTP_403_FORBIDDEN,
    "workflow_missing": status.HTTP_404_NOT_FOUND,
}


async def _caller(
    api: ApiConfig, authorization: Annotated[str, Header()] = ""
) -> RefinementCaller:
    """Which of the refinement service's two accounts is calling."""
    return await refinement_caller(authorization, api)


Caller = Annotated[RefinementCaller, Depends(_caller)]


async def _service_only(caller: Caller) -> None:
    """Refuse a job on a route that speaks for people or starts work."""
    if caller is not RefinementCaller.SERVICE:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only the service may ask this")


async def _job_key(
    caller: Caller, key: Annotated[str, Header(alias="x-refinement-job-key")] = ""
) -> str | None:
    """The key a job must send, empty when it sent none; None for the service.

    Review note (PR 4428): the service speaks for every job and owner by design, and
    ADR-0092 decision 5 says so."""
    return None if caller is RefinementCaller.SERVICE else key


async def _caller_left(request: Request) -> AsyncIterator[Callable[[], bool]]:
    """Whether the caller has hung up by now. A task hears it, since behind this app's
    middleware `is_disconnected` never does."""

    async def hung_up() -> None:
        """Wait for the message that follows the request once its caller is gone."""
        while (await request.receive())["type"] != "http.disconnect":
            pass

    heard = asyncio.create_task(hung_up())
    try:
        yield heard.done
    finally:
        heard.cancel()


ServiceOnly = Depends(_service_only)
JobKey = Annotated[str | None, Depends(_job_key)]
CallerLeft = Annotated[Callable[[], bool], Depends(_caller_left)]


class TokenAsk(BaseModel):
    """What a job is about to do; the repository is the one it was admitted for."""

    model_config = ConfigDict(extra="forbid")

    access: Literal["read", "write"]


@router.post("/jobs", dependencies=[ServiceOnly])
async def admit(body: JobAdmission, session: DbSession, github: Github) -> AdmittedJob:
    """Admit one job, or say why it may not start; nothing is recorded on a refusal."""
    try:
        return await admit_job(session, github, body)
    except (RefinementRefused, httpx.HTTPError) as exc:
        raise _answer(exc) from exc


@router.post("/jobs/{job_id}/github-token")
async def github_token(
    job_id: UUID,
    body: TokenAsk,
    key: JobKey,
    session: DbSession,
    github: Github,
    caller_left: CallerLeft,
    response: Response,
) -> RepositoryToken:
    """A new GitHub token for a running job's own repository."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await job_token(session, github, job_id, key, body.access, caller_left)
    except (RefinementRefused, RefinementJobMissing, httpx.HTTPError) as exc:
        raise _answer(exc) from exc


@router.post("/jobs/{job_id}/finish", status_code=status.HTTP_204_NO_CONTENT)
async def finish(job_id: UUID, key: JobKey, session: DbSession) -> Response:
    """End a job; the service may do it for one whose machine died."""
    try:
        await finish_job(session, job_id, key)
    except RefinementJobMissing as exc:
        raise _answer(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/workflows/{workflow_id}/github-token", dependencies=[ServiceOnly])
async def workflow_token(
    workflow_id: UUID,
    session: DbSession,
    github: Github,
    caller_left: CallerLeft,
    response: Response,
) -> RepositoryToken:
    """A read token for a workflow's linked repository, with no job running."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await workflow_read_token(session, github, workflow_id, caller_left)
    except (RefinementRefused, httpx.HTTPError) as exc:
        raise _answer(exc) from exc


def _answer(exc: Exception) -> HTTPException:
    """The HTTP answer to a refusal, an unknown job, or GitHub failing."""
    if isinstance(exc, RefinementRefused):
        return HTTPException(
            _REFUSAL_STATUS.get(exc.code, status.HTTP_409_CONFLICT),
            {"code": exc.code, "message": str(exc)},
        )
    if isinstance(exc, RefinementJobMissing):
        return HTTPException(status.HTTP_404_NOT_FOUND, "no such job")
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "GitHub did not answer")
