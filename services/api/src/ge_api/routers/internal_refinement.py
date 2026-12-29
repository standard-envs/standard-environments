"""The routes the refinement service and its jobs call (ADR-0092); each caller proves
its Google account, and a job also proves which job it is."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path,
    Request,
    Response,
    status,
)
from google.auth.exceptions import GoogleAuthError
from pydantic import BaseModel, ConfigDict

from ge_api.db.session import get_sessionmaker
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    DbSession,
    Github,
    ModelCatalogs,
    WorkflowTraceStore,
)
from ge_api.routers.workflows import batch_answers, batch_body
from ge_api.services.google_callers import RefinementCaller, refinement_caller
from ge_api.services.plugin_runs import BALANCE_EXHAUSTED
from ge_api.services.refinement_access import (
    RoleAccess,
    RoleAsk,
    keep_sign_in,
    role_access,
)
from ge_api.services.refinement_collected import JobSession, collected_in
from ge_api.services.refinement_credentials import WorkflowAgent, workflow_agent
from ge_api.services.refinement_jobs import (
    AdmittedJob,
    Changes,
    EvalInputs,
    EvalInputsAsk,
    JobAdmission,
    RefinementJobMissing,
    RepositoryExpectation,
    RepositoryToken,
    ServiceChanges,
    WorkflowRepositoryToken,
    admit_job,
    finish_job,
    job_eval_inputs,
    job_run,
    job_token,
    tell_of_changes,
    tell_of_job_changes,
    workflow_read_token,
    working_job,
)
from ge_api.services.refinement_linear import (
    LinearAsk,
    LinearIssue,
    LinearReport,
    job_linear,
)
from ge_api.services.refinement_roles import RefinementRefused, RoleName
from ge_api.services.refinement_runs import JobRun
from ge_api.services.trace_ingest import BatchReceipt, WorkflowGone, add_batch
from ge_api.services.workflow_databases import JobDatabase, job_database
from ge_api.services.workflow_repositories import TargetLane

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/refinement", tags=["internal"], include_in_schema=False
)

#: The status a refusal answers with, by its code; any other is a 409.
#: Review, shown invalid: "map `run_missing` to 404, or its 409 reads as try again".
#: A caller goes by the code: `round_taken` is a 409 that no second try changes either.
_REFUSAL_STATUS = {
    BALANCE_EXHAUSTED: status.HTTP_402_PAYMENT_REQUIRED,
    "user_inactive": status.HTTP_403_FORBIDDEN,
    "no-access": status.HTTP_403_FORBIDDEN,
    "read_only": status.HTTP_403_FORBIDDEN,
    "workflow_missing": status.HTTP_404_NOT_FOUND,
    "role_unknown": status.HTTP_404_NOT_FOUND,
    "no_sign_in": status.HTTP_404_NOT_FOUND,
    "no_database": status.HTTP_404_NOT_FOUND,
    "gateway_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "provider_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "models_unread": status.HTTP_503_SERVICE_UNAVAILABLE,
    "no_bucket": status.HTTP_503_SERVICE_UNAVAILABLE,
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


async def _job_only(caller: Caller) -> None:
    """Refuse the service where a person's key, sign-in or run is handed out."""
    if caller is not RefinementCaller.JOB:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only a job may ask this")


async def _job_key(
    caller: Caller, key: Annotated[str, Header(alias="x-refinement-job-key")] = ""
) -> str | None:
    """The key a job must send, empty when it sent none; None for the service.

    Review note (PR 4428): the service speaks for every job and owner by design, and
    ADR-0092 decision 5 says so."""
    return None if caller is RefinementCaller.SERVICE else key


async def _caller_left(request: Request) -> AsyncIterator[Callable[[], bool]]:
    """Whether the caller has hung up by now, as a plain call: a task listens for it."""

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
JobOnly = Depends(_job_only)
#: A role's name in a path, which admission named.
Role = Annotated[RoleName, Path()]
JobKey = Annotated[str | None, Depends(_job_key)]
CallerLeft = Annotated[Callable[[], bool], Depends(_caller_left)]


class TokenAsk(BaseModel):
    """What a job is about to do; the repository is the one it was admitted for."""

    model_config = ConfigDict(extra="forbid")

    access: Literal["read", "write"]


class WorkflowTokenAsk(BaseModel):
    """The scope and optional target that the service expects to read."""

    model_config = ConfigDict(extra="forbid")

    lane: TargetLane = ""
    expected_repository: RepositoryExpectation | None = None


class SignInBack(BaseModel):
    """A sign-in file as the role's CLI left it."""

    model_config = ConfigDict(extra="forbid")

    text: str


@router.post("/jobs", dependencies=[ServiceOnly])
async def admit(
    body: JobAdmission,
    session: DbSession,
    github: Github,
    services: CoreServices,
    api: ApiConfig,
    catalogs: ModelCatalogs,
) -> AdmittedJob:
    """Admit one job, or say why it may not start; nothing is recorded on a refusal."""
    try:
        return await admit_job(session, github, services, api, catalogs, body)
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


@router.post("/jobs/{job_id}/eval-inputs", dependencies=[JobOnly])
async def eval_inputs(
    job_id: UUID,
    body: EvalInputsAsk,
    key: JobKey,
    session: DbSession,
    response: Response,
) -> EvalInputs:
    """Verified metadata for the ended workflow runs a running eval job selects."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await job_eval_inputs(session, job_id, key, body)
    except (RefinementRefused, RefinementJobMissing) as exc:
        error = _answer(exc)
        error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
        raise error from exc


@router.post("/jobs/{job_id}/run", dependencies=[JobOnly])
async def run_steps(
    job_id: UUID,
    key: JobKey,
    session: DbSession,
    store: WorkflowTraceStore,
    response: Response,
) -> JobRun:
    """The run a running job was admitted for, and a token that reads its steps."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await job_run(session, store, job_id, key)
    except GoogleAuthError as exc:
        logger.warning("no storage token for refinement job %s: %s", job_id, exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Google did not answer"
        ) from exc
    except (RefinementRefused, RefinementJobMissing) as exc:
        raise _answer(exc) from exc


@router.post("/jobs/{job_id}/linear", dependencies=[JobOnly])
async def linear(
    job_id: UUID,
    key: JobKey,
    body: LinearAsk,
    session: DbSession,
    services: CoreServices,
    store: WorkflowTraceStore,
    response: Response,
) -> LinearIssue | LinearReport:
    """Read a pinned issue or request an automated phase comment."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await job_linear(session, services.secrets, store, job_id, key, body)
    except (RefinementRefused, RefinementJobMissing) as exc:
        error = _answer(exc)
        # Only role sign-in waits carry Retry-After. Linear uses a pinned API key.
        error.headers = {"Cache-Control": "no-store"}
        raise error from None


@router.post("/jobs/{job_id}/database", dependencies=[JobOnly])
async def database(
    job_id: UUID,
    key: JobKey,
    session: DbSession,
    services: CoreServices,
    response: Response,
) -> JobDatabase:
    """The team database saved for a running job's lane, or else for its workflow."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await job_database(session, services.secrets, job_id, key)
    except (RefinementRefused, RefinementJobMissing) as exc:
        raise _answer(exc) from exc


@router.post("/jobs/{job_id}/roles/{role}/access", dependencies=[JobOnly])
async def access(
    job_id: UUID,
    role: Role,
    body: RoleAsk,
    key: JobKey,
    session: DbSession,
    services: CoreServices,
    catalogs: ModelCatalogs,
    response: Response,
) -> RoleAccess:
    """The model key or sign-in one role of a running job works with."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await role_access(session, services, catalogs, job_id, key, role, body)
    except (RefinementRefused, RefinementJobMissing) as exc:
        raise _answer(exc) from exc


@router.post(
    "/jobs/{job_id}/roles/{role}/sign-in",
    dependencies=[JobOnly],
    status_code=status.HTTP_204_NO_CONTENT,
)
async def sign_in(
    job_id: UUID,
    role: Role,
    body: SignInBack,
    key: JobKey,
    session: DbSession,
    services: CoreServices,
) -> Response:
    """Take a sign-in its CLI renewed back; one it did not renew changes nothing."""
    try:
        await keep_sign_in(session, services, job_id, key, role, body.text)
    except (RefinementRefused, RefinementJobMissing) as exc:
        raise _answer(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/jobs/{job_id}/session", dependencies=[JobOnly], response_model=BatchReceipt
)
async def keep_session(
    job_id: UUID, key: JobKey, request: Request, store: WorkflowTraceStore
) -> BatchReceipt | Response:
    """Keep a batch of a session that a running job's agents ran, for the admins; 204
    when nothing is kept of it, before its body is read unless the job just ended."""
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    nothing = Response(status_code=status.HTTP_204_NO_CONTENT)
    try:
        async with sessions() as session:
            started = (await working_job(session, job_id, key)).round
            assert started.workflow_id is not None  # A working job has one.
            place = await collected_in(
                session, job_id, started.round_id, started.workflow_id
            )
    except (RefinementRefused, RefinementJobMissing) as exc:
        raise _answer(exc) from exc
    if place is None:
        return nothing
    body = await batch_body(request)
    try:
        with batch_answers():
            batch = await asyncio.to_thread(
                lambda: place.batch(JobSession.model_validate_json(body))
            )
            return await add_batch(
                sessions,
                store,
                place.workflow_id,
                batch,
                n_bytes=len(body),
                source=place.source,
            )
    except WorkflowGone:
        return nothing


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
    body: WorkflowTokenAsk | None = None,
) -> WorkflowRepositoryToken:
    """A read token for the exact workflow or lane repository, with pull access."""
    response.headers["Cache-Control"] = "no-store"
    asked = body or WorkflowTokenAsk()
    try:
        return await workflow_read_token(
            session,
            github,
            workflow_id,
            caller_left,
            lane=asked.lane,
            expected_repository=asked.expected_repository,
        )
    except (RefinementRefused, httpx.HTTPError) as exc:
        raise _answer(exc) from exc


@router.post("/workflows/{workflow_id}/agent", dependencies=[ServiceOnly])
async def owners_agent(
    workflow_id: UUID, session: DbSession, response: Response
) -> WorkflowAgent:
    """The CLI, model and effort a workflow's owner picked under Settings, Plugins, for
    a round whose own settings name none."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await workflow_agent(session, workflow_id)
    except RefinementRefused as exc:
        raise _answer(exc) from exc


@router.post(
    "/notices", dependencies=[ServiceOnly], status_code=status.HTTP_204_NO_CONTENT
)
async def service_notice(body: ServiceChanges, session: DbSession) -> Response:
    """Have the open pages read again what the service changed for one person."""
    try:
        await tell_of_changes(session, body)
    except RefinementRefused as exc:
        raise _answer(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/jobs/{job_id}/notices", status_code=status.HTTP_204_NO_CONTENT)
async def job_notice(
    job_id: UUID, body: Changes, key: JobKey, session: DbSession
) -> Response:
    """Have the open pages read again what a running job changed."""
    try:
        await tell_of_job_changes(session, job_id, key, body)
    except (RefinementRefused, RefinementJobMissing) as exc:
        raise _answer(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _answer(exc: Exception) -> HTTPException:
    """The HTTP answer to a refusal, an unknown job, or GitHub failing."""
    if isinstance(exc, RefinementRefused):
        wait = exc.ask_again_in
        return HTTPException(
            _REFUSAL_STATUS.get(exc.code, status.HTTP_409_CONFLICT),
            {"code": exc.code, "message": str(exc)},
            # Whole seconds and rounded up, so that asking then is not too early.
            headers=None
            if wait is None
            else {"Retry-After": str(max(1, math.ceil(wait.total_seconds())))},
        )
    if isinstance(exc, RefinementJobMissing):
        return HTTPException(status.HTTP_404_NOT_FOUND, "no such job")
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "GitHub did not answer")
