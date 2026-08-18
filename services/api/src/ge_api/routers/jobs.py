"""Job submission and status -- the lab's half of SPEC 8.7 item 1.

`POST /jobs` is the front door: hand us a task and some agents, and a durable
row exists before the response is written. `GET /jobs/{job_id}` is the other
half of the same promise -- a job you can still ask about after the process that
accepted it has been redeployed.

**Why 202 and not 200.** The run is containers and takes as long as the task
takes. Blocking the connection on it would tie a lab's 5,000-trial job to a
socket, which is the exact failure the durable queue exists to prevent.

**Two status codes carry all the refusals.** 402 when the ceiling says no, which
is the one a client can act on by topping up; 409 when the task cannot be run at
all -- no bundle in the store -- which no amount of money fixes. Neither is a
400: the request was well-formed both times.

`ingest` on the operator CLI reads a finished job directory someone else ran.
This is the opposite direction, and the two are deliberately not the same verb.
"""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, status

from ge_api.db.tables import JobSubmission, Task
from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.schemas import JobSubmissionRead, JobSubmitRequest
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.jobs import JobSubmissionRefused, submit_task_job
from ge_api.services.visibility import visible_to
from ge_core.ports.meter import SpendRefused

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _read(job: JobSubmission) -> JobSubmissionRead:
    return JobSubmissionRead(
        job_id=job.job_id,
        kind=job.kind,
        status=str(job.status),
        estimated_usd=job.estimated_usd,
        submitted_by=job.submitted_by,
        external_ref=job.external_ref,
        attempts=job.attempts,
        last_error=job.last_error,
        submitted_at=job.submitted_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


@router.post(
    "",
    response_model=JobSubmissionRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit a Harbor run against a stored task",
)
async def create_job(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    body: JobSubmitRequest,
) -> JobSubmissionRead:
    """Queue one job. It is durable the moment this returns.

    **Visibility decides who can run what**, rather than a second rule invented
    here. A caller who cannot see a task gets the same 404 every other route
    gives them, so "does not exist" and "is not yours" stay indistinguishable
    (007) -- and a caller who *can* see it may run it. That is the deliberate
    difference from `POST /tasks/{id}/gate`, which is author-or-admin: a gate
    run writes a verdict onto someone else's task, and this writes trials that
    belong to the person who asked for them.

    **That rule rests on an assumption about the runner, and the assumption is
    currently false.** This docstring used to justify it as "running a task
    they can already download costs them their own ceiling and nobody else's",
    which is wrong, and wrong in the direction that matters: a run also hands
    the task's own `task.toml` a read of the *worker host's* environment.
    Verified chain -- `POST /bundles` is open to any contributor and validates
    no `[verifier.env]` key; `LocalHarborRunner._child_env` passes `os.environ`
    minus the twelve names in `PROVIDER_ENV_SURFACE`; Harbor's
    `resolve_env_vars` then copies whatever `${VAR}` the task names out of that
    environment, raising only when the variable is *absent*. So a bundle
    declaring `X = "${AWS_SECRET_ACCESS_KEY}"` resolves and leaves in an
    artifact, at exit 0. `AWS_SECRET_ACCESS_KEY`, `GITHUB_TOKEN` and
    `GE_API_DATABASE_URL` are all outside `PROVIDER_ENV_SURFACE`, which is a
    provider denylist rather than an allowlist.

    Until `_child_env` takes an allowlist, "may run it" means "may read this
    host's environment through a task.toml someone else wrote". The fix belongs
    in the runner, not here -- narrowing this route to author-or-admin would
    only mean the *author* exfiltrates, which is the easier attack anyway. It
    is recorded as deferred finding 10 in `.notes/tickets/015-apex-task-end-to-end.md`;
    when it lands, delete this paragraph rather than the rule it qualifies.

    Nothing is launched here. The worker claims the row, materialises the
    bundle, and starts Harbor -- see `ge_worker.service.claim_and_launch`.
    """
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == body.task_id, visible_to(principal))
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no task {body.task_id}"
        )

    estimated_usd = (
        body.estimated_usd
        if body.estimated_usd is not None
        else settings.gate_estimated_usd
    )
    try:
        job = await submit_task_job(
            session,
            task,
            meter=services.meter,
            bundle_root=services.settings.bundle_root,
            agents=body.agents,
            credential_id=body.credential_id,
            judge_credential_id=body.judge_credential_id,
            env=body.env,
            models=body.models,
            n_attempts=body.n_attempts,
            submitted_by=principal.user_id,
            estimated_usd=estimated_usd,
            environment=services.settings.runner.environment.value,
        )
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc
    except JobSubmissionRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialSelectionAmbiguous as exc:
        # 409, alongside the other "no amount of money fixes this" refusal: the
        # request is well-formed and the caller is authorized, we simply cannot
        # pick between their credentials without guessing whose subscription to
        # bill. The message names the candidates.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialUnusable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc
    except CredentialNotFound as exc:
        # 404 rather than an unhandled 500, and the same code
        # `/settings/credentials/{id}` returns for the same mistake: a stale id
        # in a submit body is a client error, not a server one.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no credential {exc}",
        ) from exc

    return _read(job)


@router.get(
    "/{job_id}",
    response_model=JobSubmissionRead,
    summary="A submitted job's current state",
)
async def get_job(
    principal: CurrentUser, session: DbSession, job_id: UUID
) -> JobSubmissionRead:
    """Poll one job.

    Submitter or admin. A job row carries `last_error` and the external
    reference to a running process, which are operational details about someone
    else's spend rather than anything the catalog publishes.
    """
    job = await session.get(JobSubmission, job_id)
    if job is None or not (principal.is_admin or job.submitted_by == principal.user_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no job {job_id}"
        )
    return _read(job)
