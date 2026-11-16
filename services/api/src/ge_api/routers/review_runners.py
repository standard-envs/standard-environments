"""GitHub's `workflow_job` webhook: a queued review job starts its own runner VM, and
the job's end deletes it; a replay finds its runner and VM and starts nothing."""

from __future__ import annotations

import asyncio
from typing import cast

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import SecretStr

from ge_api.deps import ApiConfig, CoreServices
from ge_api.services.review_runners import (
    GithubRunners,
    Jobs,
    ReviewJob,
    Runners,
    RunnerShape,
    launch,
    redeliver_after_start,
    retire,
    review_job,
    signature_matches,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import gcp_worker_credentials
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.client import GoogleBatchClient

router = APIRouter(prefix="/github", tags=["github"], include_in_schema=False)


def _value(secret: SecretStr | None) -> str | None:
    """The secret's text, or None when it is unset or empty."""
    return (secret.get_secret_value() or None) if secret is not None else None


def _shape(api: ApiConfig, batch: GcpBatchSettings) -> RunnerShape | None:
    """Where runners start; None while the image, account or Batch estate is unset."""
    image, account = api.review_runners_image, api.review_runners_service_account
    project, region = batch.project, batch.region
    if not (image and account and project and region):
        return None
    network, subnetwork = batch.network, batch.subnetwork
    return RunnerShape(
        image=image,
        service_account=account,
        machine_type=api.review_runners_machine_type,
        project=project,
        region=region,
        boot_image=batch.boot_image,
        boot_disk_gb=batch.boot_disk_gb,
        network=f"global/networks/{network}"
        if network and "/" not in network
        else network,
        subnetwork=f"regions/{region}/subnetworks/{subnetwork}"
        if subnetwork and "/" not in subnetwork
        else subnetwork,
        external_ip=batch.external_ip,
    )


def _configured(
    api: ApiSettings, batch: GcpBatchSettings
) -> tuple[str, str, int, RunnerShape] | None:
    """The webhook secret, App key, App id and runner shape; None while any is unset."""
    # Review finding shown invalid: the route and the startup task share this one
    # condition (Code rule 3), and the five settings exist only in the production
    # control-plane env, so a stack without them schedules nothing.
    secret, key = (
        _value(api.review_runners_webhook_secret),
        _value(api.review_runners_private_key),
    )
    shape = _shape(api, batch)
    if not (secret and key and api.review_runners_app_id and shape):
        return None
    return secret, key, api.review_runners_app_id, shape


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
    configured = _configured(api, services.settings.gcpbatch)
    if configured is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    secret, key, app_id, shape = configured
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
        batch = GoogleBatchClient(
            project=shape.project,
            region=shape.region,
            credentials=await gcp_worker_credentials(services.settings),
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                github = GithubRunners(app_id, key, client)
                launched = await _handle(job, github, batch, shape)
        finally:
            await batch.close()
    return Response(
        status_code=status.HTTP_202_ACCEPTED if launched else status.HTTP_200_OK
    )


async def _redeliver_after_start(app_id: int, key: str) -> None:
    """Redeliver what this start lost, through the App's own GitHub client."""
    async with httpx.AsyncClient(timeout=30) as client:
        await redeliver_after_start(GithubRunners(app_id, key, client))


def schedule_redelivery(
    api: ApiSettings, batch: GcpBatchSettings
) -> list[asyncio.Task[None]]:
    """The background task that redelivers what this API start lost, once; none while
    the route would answer 404."""
    configured = _configured(api, batch)
    if configured is None:
        return []
    _, key, app_id, _ = configured
    return [asyncio.create_task(_redeliver_after_start(app_id, key))]
