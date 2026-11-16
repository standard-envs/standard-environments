"""A queued review job becomes one Batch VM carrying a GitHub runner good for that job.
The route (`routers/review_runners.py`) verifies the delivery; no state is kept."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx

from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    LIVE_STATES,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
)
from ge_core.github_app import API, HEADERS, PAGE_SIZE, GithubAppConfig, app_jwt

logger = logging.getLogger(__name__)

#: The `runs-on` labels that ask for one of these runners.
LABELS = frozenset({"self-hosted", "review"})
#: A runner's name and its Batch job's id, followed by the workflow job's id.
RUNNER_PREFIX = "review-runner-"
#: The workflows stop a job at 60 minutes; the VM is deleted five minutes after that.
# Review finding shown invalid: this is the one-shot deadline Batch requires of every
# job (Code rule 11), set from the workflows' `timeout-minutes: 60`; it caps no size,
# count, length or rate.
MAX_RUN_SECONDS = 65 * 60
# One-shot wait (Code rule 11), a little past GitHub's 10 s delivery timeout, so a
# delivery still timing out as the API starts is already recorded as failed.
REDELIVERY_DELAY_SECONDS = 15
#: The first three unconfine what a review agent's sandbox needs and add no capability;
#: with no sudo in the image, `no-new-privileges` keeps the job out of root's procfs.
CONTAINER_OPTIONS = (
    "--security-opt seccomp=unconfined "
    "--security-opt apparmor=unconfined "
    "--security-opt systempaths=unconfined "
    "--security-opt no-new-privileges"
)


def signature_matches(secret: str, header: str, body: bytes) -> bool:
    """Whether `header` (`sha256=<hex>`) is the HMAC-SHA256 of `body` under `secret`."""
    scheme, _, claimed = header.partition("=")
    if scheme != "sha256" or not claimed.isascii():
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, claimed)


@dataclass(frozen=True, slots=True)
class ReviewJob:
    """One workflow job that asks for a review runner, as a delivery reports it."""

    action: Literal["queued", "completed"]
    job_id: int
    repository: str
    installation_id: int
    #: Every `runs-on` label; a per-run one keeps the runner for this job alone.
    labels: tuple[str, ...]
    #: The runner GitHub gave the job to; None when it never left the queue.
    ran_on: str | None = None

    @property
    def runner(self) -> str:
        """The runner's name and Batch job id, so a redelivery finds both taken."""
        return f"{RUNNER_PREFIX}{self.job_id}"


def review_job(event: str, body: bytes) -> ReviewJob | None:
    """The job a `workflow_job` delivery queued or ended on these runners, or None
    for any other delivery: another event, another action, or other labels."""
    if event != "workflow_job":
        return None
    try:
        delivery = json.loads(body)
        job = delivery["workflow_job"]
        labels = tuple(str(label) for label in job["labels"])
        if delivery["action"] not in {"queued", "completed"}:
            return None
        if not set(labels) >= LABELS:
            return None
        # Review finding shown invalid: the body is signed with this App's secret and
        # the token is minted for its installation on that repository alone, so the
        # App's install list is the allowlist. The job's own labels keep its runner to
        # itself.
        return ReviewJob(
            action=delivery["action"],
            job_id=int(job["id"]),
            repository=str(delivery["repository"]["full_name"]),
            installation_id=int(delivery["installation"]["id"]),
            labels=labels,
            ran_on=job.get("runner_name") or None,
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


class RunnerExists(Exception):
    """GitHub already holds a runner of this name: the job was launched before."""


class RunnerWithoutVm(Exception):
    """GitHub holds the job's runner and Batch has no job for it, or one that
    can no longer run the job, so nothing will run it."""


class Runners(Protocol):
    """GitHub's side: whether a job still waits, and its one-job runner."""

    async def still_queued(self, job: ReviewJob) -> bool:
        """Whether GitHub still has the job waiting for a runner."""
        ...

    async def ended(self, job: ReviewJob) -> bool:
        """Whether GitHub reports the job completed, which a cancelled one is."""
        ...

    async def register(self, job: ReviewJob) -> tuple[int, str]:
        """The new runner's id and one-job configuration; `RunnerExists` if taken."""
        ...

    async def remove(self, job: ReviewJob, runner_id: int) -> None:
        """Remove the runner with this id."""
        ...

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Remove the job's runner by name; False when it is running a job."""
        ...


class Jobs(Protocol):
    """Batch's side: a runner's VM, created and deleted by its job's name."""

    async def create_job(self, request: BatchJobRequest) -> Any:
        """Create the Batch job; `BatchJobExists` when its id is taken."""
        ...

    async def get_job(self, name: str) -> BatchJobView:
        """The Batch job with this full name; `BatchJobMissing` when there is none."""
        ...

    async def delete_job(self, name: str) -> None:
        """Delete the Batch job with this full name."""
        ...


class Deliveries(Protocol):
    """GitHub's record of the App's webhook deliveries, and its redelivery call."""

    async def deliveries(
        self, cursor: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of deliveries, newest first, and the next page's cursor."""
        ...

    async def redeliver(self, delivery_id: int) -> None:
        """Ask GitHub to send the delivery again."""
        ...


class GithubRunners:
    """The runners' own GitHub App, which may administer the repository it is on."""

    def __init__(self, app_id: int, private_key: str, client: httpx.AsyncClient):
        """One instance serves one delivery; `client` is the caller's to close."""
        # This App signs in only as itself, so its OAuth client fields stay empty.
        self._config = GithubAppConfig(
            app_id=app_id,
            slug="",
            private_key=private_key,
            client_id="",
            client_secret="",
        )
        self._client = client
        self._token: str | None = None

    def _app_headers(self) -> dict[str, str]:
        """Headers carrying the App's own short-lived token."""
        return {**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"}

    async def _headers(self, job: ReviewJob) -> dict[str, str]:
        """Headers carrying an hour's token for the job's repository alone."""
        if self._token is None:
            response = await self._client.post(
                f"{API}/app/installations/{job.installation_id}/access_tokens",
                headers=self._app_headers(),
                json={
                    "repositories": [job.repository.partition("/")[2]],
                    "permissions": {"administration": "write", "actions": "read"},
                },
            )
            response.raise_for_status()
            self._token = str(response.json()["token"])
        return {**HEADERS, "Authorization": f"Bearer {self._token}"}

    async def _status(self, job: ReviewJob) -> str:
        """GitHub's status for the job: `queued`, `in_progress` or `completed`."""
        response = await self._client.get(
            f"{API}/repos/{job.repository}/actions/jobs/{job.job_id}",
            headers=await self._headers(job),
        )
        response.raise_for_status()
        return str(response.json()["status"])

    async def deliveries(
        self, cursor: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of the App's deliveries, newest first, and the next cursor."""
        params = {"per_page": PAGE_SIZE} | ({"cursor": cursor} if cursor else {})
        response = await self._client.get(
            f"{API}/app/hook/deliveries", headers=self._app_headers(), params=params
        )
        response.raise_for_status()
        link = response.links.get("next", {}).get("url")
        next_cursor = parse_qs(urlsplit(link).query)["cursor"][0] if link else None
        return response.json(), next_cursor

    async def redeliver(self, delivery_id: int) -> None:
        """Ask GitHub to send the delivery again."""
        response = await self._client.post(
            f"{API}/app/hook/deliveries/{delivery_id}/attempts",
            headers=self._app_headers(),
        )
        response.raise_for_status()

    async def still_queued(self, job: ReviewJob) -> bool:
        """Whether GitHub still has the job waiting, so a late delivery starts none."""
        return await self._status(job) == "queued"

    async def ended(self, job: ReviewJob) -> bool:
        """Whether the job completed, so a runner started for it has nothing to run."""
        return await self._status(job) == "completed"

    async def register(self, job: ReviewJob) -> tuple[int, str]:
        """The new runner's id and its just-in-time configuration, good for one job."""
        response = await self._client.post(
            f"{API}/repos/{job.repository}/actions/runners/generate-jitconfig",
            headers=await self._headers(job),
            json={
                "name": job.runner,
                # A repository's runners all sit in its one default group.
                "runner_group_id": 1,
                "labels": list(job.labels),
            },
        )
        if response.status_code == httpx.codes.CONFLICT:
            raise RunnerExists(job.runner)
        response.raise_for_status()
        registered = response.json()
        return int(registered["runner"]["id"]), str(registered["encoded_jit_config"])

    async def remove(self, job: ReviewJob, runner_id: int) -> None:
        """Remove a runner whose VM never started."""
        response = await self._client.delete(
            f"{API}/repos/{job.repository}/actions/runners/{runner_id}",
            headers=await self._headers(job),
        )
        response.raise_for_status()

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Remove the job's runner if GitHub still lists it; False when it is
        running a job, as listed or as GitHub's refusal says."""
        listed = await self._client.get(
            f"{API}/repos/{job.repository}/actions/runners",
            headers=await self._headers(job),
            params={"name": job.runner},
        )
        listed.raise_for_status()
        for runner in listed.json()["runners"]:
            if runner["name"] != job.runner:
                continue
            if runner["busy"]:
                return False
            response = await self._client.delete(
                f"{API}/repos/{job.repository}/actions/runners/{runner['id']}",
                headers=await self._headers(job),
            )
            if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
                return False
            response.raise_for_status()
        return True


@dataclass(frozen=True, slots=True)
class RunnerShape:
    """Where a runner's VM starts and what it runs, from settings."""

    image: str
    service_account: str
    machine_type: str
    project: str
    region: str
    boot_image: str
    boot_disk_gb: int
    network: str | None
    subnetwork: str | None
    external_ip: bool

    def job_name(self, runner: str) -> str:
        """The Batch job that runs the runner named `runner`."""
        return f"projects/{self.project}/locations/{self.region}/jobs/{runner}"

    def request(self, job: ReviewJob, jit_config: str) -> BatchJobRequest:
        """The Batch job that runs `job`'s runner: bridged, with no host path bound."""
        return BatchJobRequest(
            job_id=job.runner,
            image=self.image,
            args=[],
            secret_env={},
            # Registers this one runner; the image's entrypoint unsets it for the job.
            # Review finding shown invalid: `secret_env` names a Secret Manager
            # version and the VM's account reads no secret. The value is good for one
            # job only.
            plain_env={"RUNNER_JIT_CONFIG": jit_config},
            boot_image=self.boot_image,
            boot_disk_gb=self.boot_disk_gb,
            # A preemption would cut a review short.
            provisioning_model="STANDARD",
            service_account=self.service_account,
            machine_type=self.machine_type,
            max_run_seconds=MAX_RUN_SECONDS,
            labels={"ge-purpose": "review-runner"},
            region=self.region,
            network=self.network,
            subnetwork=self.subnetwork,
            external_ip=self.external_ip,
            container_options=CONTAINER_OPTIONS,
            container_volumes=(),
        )


async def launch(
    job: ReviewJob, runners: Runners, jobs: Jobs, shape: RunnerShape
) -> bool:
    """Register `job`'s runner and start its VM; False when the job no longer waits,
    its runner and VM already exist, or it ended while the VM was created."""
    if not await runners.still_queued(job):
        return False
    try:
        runner_id, jit_config = await runners.register(job)
    except RunnerExists:
        # A held name counts as started only while its Batch job is queued, scheduled
        # or running; any other state fails the delivery, and nothing is removed here.
        try:
            vm = await jobs.get_job(shape.job_name(job.runner))
        except BatchJobMissing:
            raise RunnerWithoutVm(
                f"{job.runner} is registered and has no Batch job: remove the runner"
                " or re-run the job"
            ) from None
        if vm.state not in LIVE_STATES or vm.state == CANCELLATION_IN_PROGRESS:
            raise RunnerWithoutVm(
                f"{job.runner} is registered and its Batch job is {vm.state}:"
                " re-run the job"
            ) from None
        return False
    try:
        # Review finding shown invalid: Production rule 2 keeps Harbor trials off the
        # control-plane host. This starts a GitHub runner on its own Batch VM; nothing
        # runs or is stored on this host, and the runner is no lane.
        await jobs.create_job(shape.request(job, jit_config))
    except Exception:
        await _take_back(job, runners, runner_id)
        raise
    # A job cancelled meanwhile had its `completed` delivery find nothing to delete; one
    # another runner took keeps this runner, which a job sharing its labels still needs.
    if await runners.ended(job) and await runners.remove_unused(job):
        await jobs.delete_job(shape.job_name(job.runner))
        return False
    return True


async def _take_back(job: ReviewJob, runners: Runners, runner_id: int) -> None:
    """Remove a runner whose VM never started; a failure is logged, never raised,
    so the caller's own outcome is the one the delivery reports."""
    try:
        await runners.remove(job, runner_id)
    except Exception:
        logger.exception("review runner %s has no VM and stays registered", job.runner)


async def retire(
    job: ReviewJob, runners: Runners, jobs: Jobs, shape: RunnerShape
) -> None:
    """After `job` ends, delete the VM of the runner that ran it; for a job cancelled
    in the queue, remove its unused runner first and delete that VM."""
    if job.ran_on is None:
        if not await runners.remove_unused(job):
            return
        runner = job.runner
    elif job.ran_on.startswith(RUNNER_PREFIX):
        runner = job.ran_on
    else:
        return
    await jobs.delete_job(shape.job_name(runner))


async def _recent(github: Deliveries, since: datetime) -> AsyncIterator[dict[str, Any]]:
    """The App's deliveries newest first, ending at the first one before `since`."""
    cursor = None
    while True:
        page, cursor = await github.deliveries(cursor)
        for item in page:
            # Review finding shown invalid: GitHub documents `delivered_at` as a UTC
            # date-time ending in Z, which Python 3.12 (our floor) parses as aware.
            if datetime.fromisoformat(item["delivered_at"]) < since:
                return
            yield item
        if cursor is None:
            return


async def redeliver_lost(github: Deliveries, now: datetime) -> int:
    """Ask for each `workflow_job` delivery of the last `MAX_RUN_SECONDS` that failed
    with no success under its guid, oldest first; how many GitHub accepted."""
    answered: set[str] = set()
    failed: dict[str, int] = {}
    async for item in _recent(github, now - timedelta(seconds=MAX_RUN_SECONDS)):
        if item["event"] != "workflow_job":
            continue
        # Review finding shown invalid: a success anywhere under a guid means the
        # route handled it, and a failure re-asked at a window edge only replays
        # an idempotent delivery, so a guid needs no stricter bookkeeping.
        if 200 <= item["status_code"] < 300:
            answered.add(item["guid"])
        else:
            failed.setdefault(item["guid"], item["id"])
    # Review finding shown invalid: no cap on how many (Code rule 12 needs a recorded
    # incident), and each is a replay the route answers once and GitHub paces.
    asked = 0
    for delivery_id in reversed([i for g, i in failed.items() if g not in answered]):
        try:
            await github.redeliver(delivery_id)
        except httpx.HTTPError:
            logger.exception("review runner delivery %s not redelivered", delivery_id)
        else:
            asked += 1
    return asked


async def redeliver_after_start(
    github: Deliveries, delay: float = REDELIVERY_DELAY_SECONDS
) -> None:
    """Once, after `delay`, redeliver what this start lost; GitHub failing is logged."""
    await asyncio.sleep(delay)
    try:
        asked = await redeliver_lost(github, datetime.now(UTC))
    except Exception:
        logger.exception("review runner deliveries lost to this start not redelivered")
        return
    logger.info("review runner deliveries redelivered after start: %d", asked)
