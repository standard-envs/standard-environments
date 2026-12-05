"""GitHub's `workflow_job` webhook: a queued review job starts its own runner VM, and
the job's end deletes it; a replay finds its runner and VM and starts nothing."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, HTTPException, Request, Response, status

from ge_api.deps import ApiConfig, CoreServices
from ge_api.services.github_webhooks import signature_matches
from ge_api.services.review_runners import (
    Jobs,
    ReviewJob,
    Runners,
    RunnerShape,
    connected,
    launch,
    retire,
    review_job,
    runner_settings,
)

router = APIRouter(prefix="/github", tags=["github"], include_in_schema=False)


async def _handle(
    job: ReviewJob, runners: Runners, jobs: Jobs, shape: RunnerShape
) -> bool:
    """Start a queued job's runner (True when one started), or retire an ended job's."""
    if job.action == "queued":
        return await launch(job, runners, jobs, shape)
    await retire(job, runners, jobs, shape)
    return False


@router.post("/review-runners")
async def review_runner_webhook(
    request: Request, api: ApiConfig, services: CoreServices
) -> Response:
    """Verify a GitHub delivery, then start or retire the runner of the job it names."""
    configured = runner_settings(api, services.settings.gcpbatch)
    if configured is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    app_id, key, secret, shape = configured
    body = await request.body()
    header = request.headers.get("x-hub-signature-256", "")
    if not signature_matches(secret, header, body):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
    job = review_job(request.headers.get("x-github-event", ""), body)
    if job is None:
        return Response(status_code=status.HTTP_200_OK)
    # Tests put fakes on the app's state; production builds both per delivery.
    # Review finding shown invalid: the WorkOS route takes its stand-ins from app state
    # too, and GitHub's delivery log is the only record of a failed start, so the route
    # answers after the work.
    runners = cast(
        Runners | None, getattr(request.app.state, "review_runners_github", None)
    )
    jobs = cast(Jobs | None, getattr(request.app.state, "review_runners_batch", None))
    if runners is not None and jobs is not None:
        launched = await _handle(job, runners, jobs, shape)
    else:
        async with connected(app_id, key, shape, services.settings) as (github, batch):
            launched = await _handle(job, github, batch, shape)
    return Response(
        status_code=status.HTTP_202_ACCEPTED if launched else status.HTTP_200_OK
    )
