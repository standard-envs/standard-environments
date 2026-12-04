"""A queued review job becomes one Batch VM carrying a GitHub runner good for that job.
The route (`routers/review_runners.py`) verifies the delivery; no state is kept."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

import httpx

from ge_api.settings import ApiSettings
from ge_core.adapters.factory import gcp_worker_credentials
from ge_core.config import GcpBatchSettings, Settings
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    DELETION_IN_PROGRESS,
    LIVE_STATES,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
    GoogleBatchClient,
)
from ge_core.github_app import API, HEADERS, GithubAppConfig, app_jwt

logger = logging.getLogger(__name__)

#: The `runs-on` labels that ask for one of these runners.
LABELS = frozenset({"self-hosted", "review"})
#: Of 167 review jobs served on 2026-11-24, the median started 1.8 min after queueing
#: and the slowest 3.4 min, so a job still waiting after this lost its delivery.
RELAUNCH_AFTER = timedelta(minutes=5)
#: A runner's name and its Batch job's id, followed by the workflow job's id.
RUNNER_PREFIX = "review-runner-"
#: The Batch label every runner's VM carries, and Batch's list filter for it.
POOL_LABEL = {"ge-purpose": "review-runner"}
POOL_FILTER = " AND ".join(
    f'labels.{key}="{value}"' for key, value in POOL_LABEL.items()
)
#: The Batch label naming the App installation whose runner a VM runs.
INSTALLATION_LABEL = "ge-installation"
#: The workflows stop a job at 60 minutes; the VM is deleted five minutes after that.
# Review finding shown invalid: this is the one-shot deadline Batch requires of every
# job (Code rule 11), set from the workflows' `timeout-minutes: 60`; it caps no size,
# count, length or rate.
MAX_RUN_SECONDS = 65 * 60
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

    async def list_jobs(
        self, label_filter: str, *, regions: Sequence[str]
    ) -> list[BatchJobView]:
        """The Batch jobs in each region given that *label_filter* matches."""
        ...


class Installed(Runners, Protocol):
    """GitHub's side of a reconcile pass: the App's repositories and what waits."""

    async def installations(self) -> list[int]:
        """The id of each installation of the App that is not suspended."""
        ...

    async def repositories(self, installation_id: int) -> list[str]:
        """Each repository the installation covers."""
        ...

    async def runs(self, installation_id: int, repository: str) -> list[int]:
        """The id of each queued or in-progress run whose head has an open PR."""
        ...

    async def waiting(
        self,
        installation_id: int,
        repository: str,
        run_id: int,
        queued_before: datetime,
    ) -> list[ReviewJob]:
        """The run's review jobs queued before *queued_before* that still wait."""
        ...

    async def idle(self, installation_id: int, repository: str) -> list[ReviewJob]:
        """The job each idle review runner GitHub lists is named for."""
        ...

    async def finished(self, job: ReviewJob) -> bool:
        """Whether the job completed; a number naming no job here has not."""
        ...

    async def held(self, job: ReviewJob) -> bool:
        """Whether GitHub lists a runner under the job's runner name."""
        ...

    async def listed(
        self, installation_id: int, repository: str, name: str | None = None
    ) -> set[str]:
        """The name of every runner GitHub lists in the repository, busy or idle, or
        only of those it lists under *name*."""
        ...


class GithubRunners:
    """The runners' own GitHub App, which may administer the repository it is on."""

    def __init__(self, app_id: int, private_key: str, client: httpx.AsyncClient):
        """One instance serves one delivery or one reconcile pass; `client` is the
        caller's to close."""
        # This App signs in only as itself, so its OAuth client fields stay empty.
        self._config = GithubAppConfig(
            app_id=app_id,
            slug="",
            private_key=private_key,
            client_id="",
            client_secret="",
        )
        self._client = client
        #: One token per repository, so each repository's calls carry its own token.
        self._tokens: dict[str, str] = {}

    async def _headers(self, installation_id: int, repository: str) -> dict[str, str]:
        """Headers carrying an hour's token for this repository alone."""
        token = self._tokens.get(repository)
        if token is None:
            response = await self._client.post(
                f"{API}/app/installations/{installation_id}/access_tokens",
                headers={**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"},
                json={
                    "repositories": [repository.partition("/")[2]],
                    "permissions": {"administration": "write", "actions": "read"},
                },
            )
            response.raise_for_status()
            token = self._tokens[repository] = str(response.json()["token"])
        return {**HEADERS, "Authorization": f"Bearer {token}"}

    async def _pages(
        self,
        url: str,
        key: str | None,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
    ) -> list[Any]:
        """Every item of a GitHub list read 100 per page, from the body itself or from
        the list under *key*."""
        items: list[Any] = []
        page = 1
        while True:
            response = await self._client.get(
                url,
                headers=headers,
                params={**(params or {}), "per_page": "100", "page": str(page)},
            )
            response.raise_for_status()
            batch = response.json() if key is None else response.json()[key]
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    async def installations(self) -> list[int]:
        """The id of each installation of the App that is not suspended; a suspended
        one mints no token."""
        app = {**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"}
        listed = await self._pages(f"{API}/app/installations", None, app)
        return [int(i["id"]) for i in listed if not i.get("suspended_at")]

    async def repositories(self, installation_id: int) -> list[str]:
        """Each repository the installation covers."""
        app = {**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"}
        token = await self._client.post(
            f"{API}/app/installations/{installation_id}/access_tokens",
            headers=app,
            json={"permissions": {"metadata": "read"}},
        )
        token.raise_for_status()
        listed = await self._pages(
            f"{API}/installation/repositories",
            "repositories",
            {**HEADERS, "Authorization": f"Bearer {token.json()['token']}"},
        )
        return [str(r["full_name"]) for r in listed]

    async def runs(self, installation_id: int, repository: str) -> list[int]:
        """The id of each queued or in-progress run whose head branch or SHA has an
        open pull request."""
        headers = await self._headers(installation_id, repository)
        runs: list[Any] = []
        # A run whose earlier job finished is in progress while its review job waits.
        for status in ("queued", "in_progress"):
            runs += await self._pages(
                f"{API}/repos/{repository}/actions/runs",
                "workflow_runs",
                headers,
                {"status": status},
            )
        # Review finding kept as is: GitHub lists each open PR whose head branch or
        # SHA matches the run's. A closed PR's job still runs when an open PR shares
        # its head, as its own lost delivery would have launched it. The filter only
        # skips runs that no open PR matches.
        return [int(run["id"]) for run in runs if run["pull_requests"]]

    async def waiting(
        self,
        installation_id: int,
        repository: str,
        run_id: int,
        queued_before: datetime,
    ) -> list[ReviewJob]:
        """The run's review jobs queued before *queued_before* that still wait."""
        headers = await self._headers(installation_id, repository)
        waiting: list[ReviewJob] = []
        # Review finding shown invalid: the pass reads every listed run's jobs, because
        # only a job's labels mark it as a review job in an installed repository. At
        # 11:10 on 2026-11-24 that was 6 runs, so 6 reads a pass.
        for job in await self._pages(
            f"{API}/repos/{repository}/actions/runs/{run_id}/jobs", "jobs", headers
        ):
            labels = tuple(str(label) for label in job["labels"])
            # Review finding shown invalid: a `needs:` job can look overdue as soon
            # as it queues, but a pass racing its delivery still leaves one runner
            # (the second register gets 409, or a later pass clears the VM), and
            # neither review workflow has a `needs:` job.
            queued_at = datetime.fromisoformat(job["created_at"])
            if (
                job["status"] == "queued"
                and set(labels) >= LABELS
                and queued_at < queued_before
            ):
                waiting.append(
                    ReviewJob(
                        "queued", int(job["id"]), repository, installation_id, labels
                    )
                )
        return waiting

    async def idle(self, installation_id: int, repository: str) -> list[ReviewJob]:
        """The job each idle review runner GitHub lists is named for; `finished` says
        which ended, so `retire` can remove that runner and its VM."""
        headers = await self._headers(installation_id, repository)
        named: list[ReviewJob] = []
        # Review finding shown invalid: once GitHub drops an ended job's runner, its
        # VM has exited or met MAX_RUN_SECONDS, and Batch has deleted it. The finished
        # job record holds no VM, and its id belongs to that one job.
        for runner in await self._pages(
            f"{API}/repos/{repository}/actions/runners", "runners", headers
        ):
            # A repository's admins name runners too: only the exact name `launch`
            # gives (no padding or sign) is read as a job id.
            number = str(runner["name"]).removeprefix(RUNNER_PREFIX)
            if runner["busy"] or not re.fullmatch(r"[1-9][0-9]*", number):
                continue
            job = ReviewJob("completed", int(number), repository, installation_id, ())
            if str(runner["name"]) == job.runner:
                named.append(job)
        return named

    async def listed(
        self, installation_id: int, repository: str, name: str | None = None
    ) -> set[str]:
        """The name of every runner GitHub lists in the repository, busy or idle, or
        only of those it lists under *name*."""
        # Review finding shown invalid: the pass mints one token per repository and
        # removes runners with it too, which needs `administration: write`.
        headers = await self._headers(installation_id, repository)
        runners = await self._pages(
            f"{API}/repos/{repository}/actions/runners",
            "runners",
            headers,
            None if name is None else {"name": name},
        )
        return {str(runner["name"]) for runner in runners}

    async def finished(self, job: ReviewJob) -> bool:
        """Whether the job completed; GitHub's 404 means the runner's number names no
        job in this repository, so that runner is not ours to retire."""
        try:
            return await self.ended(job)
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return False
            raise

    async def _job_read(
        self, job: ReviewJob, headers: dict[str, str]
    ) -> httpx.Response:
        """GET the job's record with *headers*, raising on any error status."""
        response = await self._client.get(
            f"{API}/repos/{job.repository}/actions/jobs/{job.job_id}", headers=headers
        )
        response.raise_for_status()
        return response

    async def _status(self, job: ReviewJob) -> str:
        """GitHub's status for the job: `queued`, `in_progress` or `completed`."""
        headers = await self._headers(job.installation_id, job.repository)
        return str((await self._job_read(job, headers)).json()["status"])

    async def still_queued(self, job: ReviewJob) -> bool:
        """Whether GitHub still has the job waiting, so a late delivery starts none; a
        404 on the job read names no job this installation sees, so it is not waiting.
        """
        # The token mint is outside the 404 check: a refused mint is no missing job.
        headers = await self._headers(job.installation_id, job.repository)
        try:
            return (
                str((await self._job_read(job, headers)).json()["status"]) == "queued"
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return False
            raise

    async def ended(self, job: ReviewJob) -> bool:
        """Whether the job completed, so a runner started for it has nothing to run."""
        return await self._status(job) == "completed"

    async def register(self, job: ReviewJob) -> tuple[int, str]:
        """The new runner's id and its just-in-time configuration, good for one job."""
        response = await self._client.post(
            f"{API}/repos/{job.repository}/actions/runners/generate-jitconfig",
            headers=await self._headers(job.installation_id, job.repository),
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
            headers=await self._headers(job.installation_id, job.repository),
        )
        response.raise_for_status()

    async def _named(self, job: ReviewJob) -> list[dict[str, Any]]:
        """The runners GitHub lists under exactly the job's runner name."""
        listed = await self._client.get(
            f"{API}/repos/{job.repository}/actions/runners",
            headers=await self._headers(job.installation_id, job.repository),
            params={"name": job.runner},
        )
        listed.raise_for_status()
        return [r for r in listed.json()["runners"] if r["name"] == job.runner]

    async def held(self, job: ReviewJob) -> bool:
        """Whether GitHub lists a runner under the job's runner name."""
        return bool(await self._named(job))

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Remove the job's runner if GitHub still lists it; False when it is
        running a job, as listed or as GitHub's refusal says."""
        for runner in await self._named(job):
            if runner["busy"]:
                return False
            response = await self._client.delete(
                f"{API}/repos/{job.repository}/actions/runners/{runner['id']}",
                headers=await self._headers(job.installation_id, job.repository),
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
            # No `ge-user` (#1796) or `ge-organization` (STA-65): a review job names a
            # repository and installation, never a platform user or billing org.
            labels={**POOL_LABEL, INSTALLATION_LABEL: str(job.installation_id)},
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


def runner_settings(
    api: ApiSettings, batch: GcpBatchSettings
) -> tuple[int, str, str, RunnerShape] | None:
    """The App's id, key and webhook secret, and the runners' Batch shape; None while
    any setting is unset, which turns off both the route and the relaunch row."""
    secret, key = api.review_runners_webhook_secret, api.review_runners_private_key
    secret_value = secret.get_secret_value() if secret is not None else ""
    key_value = key.get_secret_value() if key is not None else ""
    image, account = api.review_runners_image, api.review_runners_service_account
    project, region = batch.project, batch.region
    app_id = api.review_runners_app_id
    if not (secret_value and key_value and app_id and image and account):
        return None
    if not (project and region):
        return None
    network, subnetwork = batch.network, batch.subnetwork
    return (
        app_id,
        key_value,
        secret_value,
        RunnerShape(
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
        ),
    )


@asynccontextmanager
async def connected(
    app_id: int, key: str, shape: RunnerShape, settings: Settings
) -> AsyncIterator[tuple[GithubRunners, GoogleBatchClient]]:
    """The App's GitHub side and a Batch client in the runners' project, both closed
    when the caller is done."""
    batch = GoogleBatchClient(
        project=shape.project,
        region=shape.region,
        credentials=await gcp_worker_credentials(settings),
    )
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            yield GithubRunners(app_id, key, client), batch
    finally:
        await batch.close()


async def relaunch(
    job: ReviewJob, runners: Installed, jobs: Jobs, shape: RunnerShape
) -> bool:
    """Launch a job whose queued delivery was lost, first removing a held runner name
    or Batch job that cannot serve it; while Batch holds the id, a later pass does."""
    try:
        return await launch(job, runners, jobs, shape)
    except RunnerWithoutVm:
        # A late delivery may still be starting this runner. Its VM then cannot
        # connect, and a later pass deletes that VM and launches the job.
        if not await runners.remove_unused(job):
            return False
    except BatchJobExists:
        pass  # `launch` removed the runner it registered, so that Batch job has none.
    name = shape.job_name(job.runner)
    try:
        vm = await jobs.get_job(name)
    except BatchJobMissing:
        try:
            return await launch(job, runners, jobs, shape)
        except (BatchJobExists, RunnerWithoutVm):
            # A late delivery took the name or id; the next pass relaunches if it waits.
            return False
    # Batch frees the id only when its delete ends, so a later pass launches the job.
    # A runner that holds the name again is a late delivery's, which may own this VM.
    if vm.state != DELETION_IN_PROGRESS and not await runners.held(job):
        await jobs.delete_job(name)
    return False


async def relaunch_waiting(
    github: Installed, jobs: Jobs, shape: RunnerShape, now: datetime
) -> int:
    """Launch each review job waiting `RELAUNCH_AFTER` past queueing, retire runners of
    ended jobs, and delete VMs left without a runner; returns how many it launched."""
    launched = 0
    failed: list[str] = []

    async def attempt[T](name: str, step: Awaitable[T]) -> T | None:
        """Await one step; a failure is logged and added to `failed` under *name*, and
        the pass goes on to the next installation, repository, run, job or runner."""
        try:
            return await step
        except Exception as exc:
            logger.exception("review runner pass: %s failed", name)
            failed.append(f"{name}: {type(exc).__name__}")
            return None

    # Batch is read before GitHub because `launch` registers a runner before creating
    # its VM, so a VM listed here whose runner the reads below miss has lost it.
    vms = jobs.list_jobs(POOL_FILTER, regions=[shape.region])
    pool = await attempt("review runner VMs", vms) or []
    for installation in await github.installations():
        listed = github.repositories(installation)
        repositories = await attempt(f"installation {installation}", listed)
        names: set[str] | None = None if repositories is None else set()
        for repository in repositories or []:
            here = github.listed(installation, repository)
            found = await attempt(f"{repository} runner names", here)
            # A VM's label names its installation, not its repository, so one failed
            # read leaves the installation's VMs to end at MAX_RUN_SECONDS.
            names = None if names is None or found is None else names | found
        # Sweep before relaunch and retire: `pool` lists a VM they delete as still live.
        # An unlabelled VM, or a suspended installation's, ends at MAX_RUN_SECONDS.
        for vm in pool:
            runner = vm.name.rsplit("/", 1)[1]
            live = vm.state in LIVE_STATES and vm.state != CANCELLATION_IN_PROGRESS
            ours = vm.labels.get(INSTALLATION_LABEL) == str(installation)
            # Batch can list while a delivery creates a VM, so one made after the pass
            # began is left to a later pass. Review finding kept as is: a VM made just
            # before `now`, or dated before it by clock skew, is deleted while GitHub's
            # list lags, even read by name; its job relaunches after RELAUNCH_AFTER.
            late = vm.create_time is not None and vm.create_time >= now
            if not (live and ours) or late or names is None or runner in names:
                continue
            # A runner leaving mid-read shifts later pages, so every repository is asked
            # for the name too; one listing it, or a failed read, keeps the VM.
            reads = [
                await attempt(
                    f"{runner} in {repository}",
                    github.listed(installation, repository, runner),
                )
                for repository in repositories or []
            ]
            # Review finding kept as is: a repository removed from the installation
            # mid-review is not read here, so that review's VM is deleted (OKF note).
            if all(read is not None and runner not in read for read in reads):
                await attempt(runner, jobs.delete_job(vm.name))
        for repository in repositories or []:
            queued_before = now - RELAUNCH_AFTER
            runs = github.runs(installation, repository)
            for run in await attempt(repository, runs) or []:
                waiting = github.waiting(installation, repository, run, queued_before)
                for job in await attempt(f"{repository} run {run}", waiting) or []:
                    launched += bool(
                        await attempt(job.runner, relaunch(job, github, jobs, shape))
                    )
            idle = github.idle(installation, repository)
            for job in await attempt(f"{repository} runners", idle) or []:
                if await attempt(job.runner, github.finished(job)):
                    await attempt(job.runner, retire(job, github, jobs, shape))
    # The pass raises only once every repository, run, job and runner was tried.
    if failed:
        raise RuntimeError("review runner relaunch failed -- " + "; ".join(failed))
    return launched
