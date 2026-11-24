"""A review job whose `queued` delivery was lost starts on a later reconcile pass, and
an ended job's leftover runner is retired with its VM."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from test_review_runners import (
    JOB,
    LABELS,
    REPOSITORY,
    SHAPE,
    VM,
    FakeBatch,
    FakeRunners,
    GitHub,
)
from test_review_runners import app_key as app_key  # noqa: F401 -- fixture

from ge_api.services.review_runners import (
    GithubRunners,
    ReviewJob,
    relaunch,
    relaunch_waiting,
)
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    DELETION_IN_PROGRESS,
    FAILED,
    QUEUED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchJobExists,
    BatchJobRequest,
    BatchJobView,
)


@pytest.mark.parametrize(
    ("listed", "held"),
    [
        ([{"id": 31, "name": "review-runner-4242", "busy": False}], True),
        ([{"id": 9, "name": "review-runner-42", "busy": False}], False),
        ([], False),
    ],
    ids=["named", "only-other-runners", "none-listed"],
)
async def test_a_runner_name_is_held_only_by_the_runner_of_that_name(
    app_key, listed: list[dict], held: bool
) -> None:
    """Only a runner listed under the job's exact name holds it, whatever else the
    listing returns."""
    pem, _ = app_key
    github = GitHub(runners=listed)

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        assert await GithubRunners(5772031, pem, client).held(JOB) is held

    listing = next(r for r in github.seen if r.url.path.endswith("/actions/runners"))
    assert dict(listing.url.params) == {"name": "review-runner-4242"}


#: A reconcile pass's clock: a job queued before 09:55 has waited past five minutes.
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
LEFT = ReviewJob("completed", 4242, REPOSITORY, 77, ())


class FakeInstalled(FakeRunners):
    """GitHub's side of a reconcile pass over one repository, with runner names it
    already holds; removing a runner frees its name, as GitHub does."""

    def __init__(
        self,
        *,
        waiting: tuple[ReviewJob, ...] = (),
        left: tuple[ReviewJob, ...] = (),
        held: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> None:
        """*waiting* and *left* are what the pass lists; *held* are taken names."""
        super().__init__(**kwargs)
        self.jobs_waiting, self.jobs_left = list(waiting), list(left)
        self.registered.extend(held)
        self.asked_before: list[datetime] = []

    async def installations(self) -> list[int]:
        """The App's one installation."""
        return [77]

    async def repositories(self, installation_id: int) -> list[str]:
        """The one repository that installation covers."""
        return [REPOSITORY]

    async def runs(self, installation_id: int, repository: str) -> list[int]:
        """The repository's one active run."""
        return [1]

    async def waiting(
        self,
        installation_id: int,
        repository: str,
        run_id: int,
        queued_before: datetime,
    ) -> list[ReviewJob]:
        """The waiting jobs, recording the cut-off the pass asked with."""
        self.asked_before.append(queued_before)
        return self.jobs_waiting

    async def idle(self, installation_id: int, repository: str) -> list[ReviewJob]:
        """The jobs the listed idle runners are named for."""
        return self.jobs_left

    async def finished(self, job: ReviewJob) -> bool:
        """Every job an idle runner here is named for has ended."""
        return True

    async def listed(
        self, installation_id: int, repository: str, name: str | None = None
    ) -> set[str]:
        """The names registered and not yet removed, or only *name* if it is one."""
        return {n for n in self.registered if name in (None, n)}

    async def remove(self, job: ReviewJob, runner_id: int) -> None:
        """Take the runner back by id and free its name, as GitHub does."""
        await super().remove(job, runner_id)
        if job.runner in self.registered:
            self.registered.remove(job.runner)

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Take the runner back and free its name unless it is busy."""
        removed = await super().remove_unused(job)
        if removed and job.runner in self.registered:
            self.registered.remove(job.runner)
        return removed


async def test_a_job_whose_queued_delivery_was_lost_starts_on_the_next_pass() -> None:
    """The route started nothing for it; the pass registers its runner and VM, and
    asks only for jobs that have waited five minutes."""
    github, batch = FakeInstalled(waiting=(JOB,)), FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 1

    assert github.registered == [JOB.runner]
    assert [request.job_id for request in batch.requests] == [JOB.runner]
    assert github.asked_before == [datetime(2026, 11, 24, 9, 55, tzinfo=UTC)]


async def test_a_held_name_with_no_vm_is_cleared_then_started_in_one_pass() -> None:
    """A redelivery fails here with 500 and starts nothing; the pass removes the
    leftover runner and starts the job."""
    github, batch = FakeInstalled(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 1

    assert github.removed == [JOB.runner]
    assert github.registered == [JOB.runner]
    assert [request.job_id for request in batch.requests] == [JOB.runner]


@pytest.mark.parametrize(
    ("state", "deleted"),
    [
        (FAILED, [VM]),
        (CANCELLED, [VM]),
        (SUCCEEDED, [VM]),
        (DELETION_IN_PROGRESS, []),
    ],
)
async def test_a_held_name_whose_vm_cannot_run_the_job_is_cleared_for_a_later_pass(
    state: str, deleted: list[str]
) -> None:
    """Batch keeps the id until its delete ends, so this pass frees the runner and
    deletes the VM job once, and starts nothing."""
    github, batch = FakeInstalled(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()
    batch.states[JOB.runner] = state

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [JOB.runner]
    assert batch.deleted == deleted
    assert batch.requests == []


@pytest.mark.parametrize("state", [QUEUED, SCHEDULED, RUNNING])
async def test_a_held_name_whose_vm_is_still_coming_is_left_alone(state: str) -> None:
    """A slow VM's runner is not taken back from under it."""
    github, batch = FakeInstalled(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()
    batch.states[JOB.runner] = state

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [] and batch.deleted == [] and batch.requests == []


async def test_a_busy_held_runner_is_left_alone() -> None:
    """GitHub says it is running a job, so neither it nor any VM is touched."""
    github = FakeInstalled(waiting=(JOB,), held=(JOB.runner,), busy=True)
    batch = FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [] and batch.deleted == [] and batch.requests == []


@pytest.mark.parametrize(
    ("state", "deleted"),
    [(RUNNING, [VM]), (FAILED, [VM]), (DELETION_IN_PROGRESS, [])],
)
async def test_a_batch_job_left_with_no_runner_is_deleted_for_a_later_pass(
    state: str, deleted: list[str]
) -> None:
    """A late delivery's VM holds the id after its runner was taken back, so that
    VM can serve nobody: the pass deletes it once, and the job starts later."""
    github, batch = FakeInstalled(waiting=(JOB,)), FakeBatch(BatchJobExists(VM))
    batch.states[JOB.runner] = state

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [901]
    assert batch.deleted == deleted


async def test_a_runner_its_ended_job_left_is_removed_with_its_vm() -> None:
    """The job's `completed` delivery was lost or found nothing; the pass retires it."""
    github, batch = FakeInstalled(left=(LEFT,)), FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [JOB.runner]
    assert batch.deleted == [VM]


async def test_one_jobs_failure_skips_no_other_and_fails_the_pass() -> None:
    """Every waiting job gets its start; the failure is raised once they ran."""
    other = ReviewJob("queued", 4343, REPOSITORY, 77, LABELS)

    class FailsFirst(FakeBatch):
        """Batch refuses the first job's VM only."""

        async def create_job(self, request: BatchJobRequest) -> Any:
            """Refuse `review-runner-4242`, record the rest."""
            if request.job_id == JOB.runner:
                raise RuntimeError("quota")
            return await super().create_job(request)

    github, batch = FakeInstalled(waiting=(JOB, other)), FailsFirst()

    with pytest.raises(RuntimeError, match="review-runner-4242: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [other.runner]


def _page(request: httpx.Request, items: list[dict]) -> list[dict]:
    """The slice of *items* GitHub returns for the request's `page` and `per_page`,
    which defaults to 30 and never exceeds 100."""
    size = min(int(request.url.params.get("per_page", "30")), 100)
    page = int(request.url.params.get("page", "1"))
    return items[(page - 1) * size : page * size]


class Estate:
    """GitHub's REST API for an App installed on one repository, as a mock transport:
    runs by status with their open pull requests and jobs, the runners, job states."""

    def __init__(
        self,
        *,
        runs: dict[str, list[dict]] | None = None,
        jobs: dict[int, list[dict]] | None = None,
        runners: list[dict] | None = None,
        states: dict[int, str] | None = None,
        failing: tuple[int, ...] = (),
        unlisted: bool = False,
    ) -> None:
        """Each argument is what GitHub lists or reports for this repository; a run
        with no entry in *jobs*, a job in *failing*, and the runner list while
        *unlisted*, are answered with a 502."""
        self.runs, self.jobs = runs or {}, jobs or {}
        self.runners, self.states = runners or [], states or {}
        self.failing, self.unlisted = failing, unlisted
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer the token, installation, run, job and runner calls; a removed runner
        leaves the list, and a read by `name` lists only that name, as on GitHub."""
        self.seen.append(request)
        path = request.url.path
        if path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_fixture"})
        if path == "/app/installations":
            suspended = {"id": 76, "suspended_at": "2026-11-20T00:00:00Z"}
            return httpx.Response(
                200, json=[suspended, {"id": 77, "suspended_at": None}]
            )
        if path == "/installation/repositories":
            return httpx.Response(
                200, json={"repositories": [{"full_name": REPOSITORY}]}
            )
        if path == "/repos/acme/widgets/actions/runs":
            runs = self.runs.get(request.url.params["status"], [])
            return httpx.Response(200, json={"workflow_runs": _page(request, runs)})
        if path.startswith("/repos/acme/widgets/actions/runs/"):
            run_id = int(path.split("/")[-2])
            if run_id not in self.jobs:
                return httpx.Response(502, json={"message": "Server Error"})
            return httpx.Response(200, json={"jobs": _page(request, self.jobs[run_id])})
        if path.endswith("/actions/runners/generate-jitconfig"):
            registered = {"runner": {"id": 901}, "encoded_jit_config": "jit-config"}
            return httpx.Response(201, json=registered)
        if path.startswith("/repos/acme/widgets/actions/jobs/"):
            job_id = int(path.rsplit("/", 1)[1])
            if job_id in self.failing:
                return httpx.Response(502, json={"message": "Server Error"})
            if job_id not in self.states:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"status": self.states[job_id]})
        if request.method == "DELETE":
            runner_id = int(path.rsplit("/", 1)[1])
            self.runners = [r for r in self.runners if r["id"] != runner_id]
            return httpx.Response(204)
        if self.unlisted:
            return httpx.Response(502, json={"message": "Server Error"})
        name = request.url.params.get("name")
        runners = [r for r in self.runners if name is None or r["name"] == name]
        return httpx.Response(200, json={"runners": _page(request, runners)})


def _job(job_id: int, created_at: str, *, status: str = "queued", labels=LABELS):
    """One entry of a run's job list, in the fields GitHub sends that the pass reads."""
    return {
        "id": job_id,
        "status": status,
        "labels": list(labels),
        "created_at": created_at,
    }


async def test_only_an_old_waiting_review_job_on_an_open_pull_request_is_waiting(
    app_key,
) -> None:
    """A young job, a started job and another pool's job are left alone, and so is a
    job whose pull request closed: GitHub then lists no pull request on its run."""
    pem, _ = app_key
    later = replace(JOB, job_id=4270)
    estate = Estate(
        runs={
            "queued": [
                {"id": 1, "pull_requests": [{"number": 10}]},
                {"id": 2, "pull_requests": []},
            ],
            # A run whose first job finished is in progress while its review job waits.
            "in_progress": [{"id": 4, "pull_requests": [{"number": 12}]}],
        },
        jobs={
            1: [
                _job(4242, "2026-11-24T09:50:00Z"),
                _job(4243, "2026-11-24T09:57:00Z"),
                _job(4244, "2026-11-24T09:50:00Z", status="in_progress"),
                _job(4245, "2026-11-24T09:50:00Z", labels=("ubuntu-latest",)),
            ],
            2: [_job(4250, "2026-11-24T09:50:00Z")],
            4: [
                _job(4269, "2026-11-24T09:40:00Z", status="completed"),
                _job(4270, "2026-11-24T09:50:00Z"),
            ],
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        installed = await github.installations()
        repositories = await github.repositories(77)
        runs = await github.runs(77, REPOSITORY)
        cutoff = NOW - timedelta(minutes=5)
        waiting = [
            job
            for run in runs
            for job in await github.waiting(77, REPOSITORY, run, cutoff)
        ]

    # A suspended installation cannot mint a token, so the pass never asks it.
    assert installed == [77]
    assert repositories == [REPOSITORY]
    assert not any("/installations/76/" in r.url.path for r in estate.seen)
    assert runs == [1, 4]
    assert waiting == [JOB, later]
    asked = [
        r.url.params["status"] for r in estate.seen if r.url.path.endswith("/runs")
    ]
    assert asked == ["queued", "in_progress"]


async def test_a_left_over_runner_is_an_idle_review_runner_whose_job_ended(
    app_key,
) -> None:
    """A runner whose job still waits is a VM coming up, a busy one is GitHub's, and
    another pool's runner is not ours."""
    pem, _ = app_key
    estate = Estate(
        runners=[
            {"id": 31, "name": "review-runner-4242", "busy": False},
            {"id": 32, "name": "review-runner-4243", "busy": False},
            {"id": 33, "name": "review-runner-4244", "busy": True},
            {"id": 34, "name": "beast-1", "busy": False},
        ],
        states={4242: "completed", 4243: "queued", 4244: "completed"},
    )
    batch = FakeBatch()

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == [VM]


async def test_a_runner_only_named_like_ours_is_never_taken_for_one(app_key) -> None:
    """Anyone who administers an installed repository can name a runner: a name that
    is no job number, a zero-padded one, or one naming no job here is skipped."""
    pem, _ = app_key
    estate = Estate(
        runners=[
            {"id": 35, "name": "review-runner-abc", "busy": False},
            {"id": 36, "name": "review-runner-04242", "busy": False},
            {"id": 37, "name": "review-runner-9999", "busy": False},
            {"id": 38, "name": "review-runner-+4242", "busy": False},
            {"id": 31, "name": "review-runner-4242", "busy": False},
        ],
        states={4242: "completed"},
    )
    batch = FakeBatch()

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    # Review finding shown invalid: the valid runner does not mask a malformed one.
    # `deleted` is a list, so a name misread as job 4242 deletes the same VM again.
    # With `idle()` changed to accept `04242` and `+4242`, this assert failed on two
    # extra deletes.
    assert batch.deleted == [VM]


async def test_one_runners_refused_status_read_skips_no_other_runner(app_key) -> None:
    """A runner whose job status GitHub refuses still lets a later, ended job's runner
    and VM go, and the pass fails once every runner was read."""
    pem, _ = app_key
    estate = Estate(
        runners=[
            {"id": 32, "name": "review-runner-4243", "busy": False},
            {"id": 31, "name": "review-runner-4242", "busy": False},
        ],
        states={4242: "completed"},
        failing=(4243,),
    )
    batch = FakeBatch()

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        with pytest.raises(RuntimeError, match="review-runner-4243: HTTPStatusError"):
            await relaunch_waiting(github, batch, SHAPE, NOW)

    assert batch.deleted == [VM]


async def test_one_repositorys_failure_skips_no_other_repository() -> None:
    """A repository GitHub will not list for still lets the next one's jobs start,
    and the pass fails once every repository was read."""
    other = ReviewJob("queued", 5151, "acme/gadgets", 78, LABELS)

    class TwoRepositories(FakeInstalled):
        """The App on two repositories, the first of which cannot be listed."""

        async def installations(self) -> list[int]:
            """Widgets' installation first, then gadgets'."""
            return [77, 78]

        async def repositories(self, installation_id: int) -> list[str]:
            """Each installation's one repository."""
            return [REPOSITORY if installation_id == 77 else "acme/gadgets"]

        async def runs(self, installation_id: int, repository: str) -> list[int]:
            """Fail for widgets; gadgets has one active run."""
            if repository == REPOSITORY:
                raise RuntimeError("listing refused")
            return [1]

        async def waiting(
            self,
            installation_id: int,
            repository: str,
            run_id: int,
            queued_before: datetime,
        ) -> list[ReviewJob]:
            """Gadgets' run has one waiting job."""
            return [other]

    github, batch = TwoRepositories(), FakeBatch()

    with pytest.raises(RuntimeError, match="acme/widgets: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [other.runner]


async def test_one_installations_failure_skips_no_other_installation() -> None:
    """An installation whose repositories cannot be listed keeps its VMs and lets the
    next installation's jobs start, and the pass fails once every one was read."""
    other = ReviewJob("queued", 5151, "acme/gadgets", 78, LABELS)

    class TwoInstallations(FakeInstalled):
        """The App on two installations, the first of which lists nothing."""

        async def installations(self) -> list[int]:
            """Widgets' installation first, then gadgets'."""
            return [77, 78]

        async def repositories(self, installation_id: int) -> list[str]:
            """Fail for widgets' installation; gadgets' has one repository."""
            if installation_id == 77:
                raise RuntimeError("token refused")
            return ["acme/gadgets"]

        async def waiting(
            self,
            installation_id: int,
            repository: str,
            run_id: int,
            queued_before: datetime,
        ) -> list[ReviewJob]:
            """Gadgets has one waiting job."""
            return [other]

    github, batch = TwoInstallations(), FakeBatch()
    batch.pool = [_vm(JOB.job_id)]

    with pytest.raises(RuntimeError, match="installation 77: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [other.runner]
    assert batch.deleted == []


async def test_a_failed_runner_listing_still_starts_the_waiting_jobs() -> None:
    """Leftover runners are read apart from waiting jobs, so a refused runner list
    costs only the cleanup, and the pass reports it."""

    class RunnersRefused(FakeInstalled):
        """GitHub refuses the repository's runner list."""

        async def idle(self, installation_id: int, repository: str) -> list[ReviewJob]:
            """Refuse, as a 403 on the runner list would."""
            raise RuntimeError("runners refused")

    github, batch = RunnersRefused(waiting=(JOB,)), FakeBatch()

    with pytest.raises(RuntimeError, match="acme/widgets runners: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [JOB.runner]


class Retaken(FakeInstalled):
    """A late delivery registers the name again as soon as the pass removes it."""

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Record the removal; the name stays taken."""
        return await FakeRunners.remove_unused(self, job)


@pytest.mark.parametrize(
    ("github", "batch"),
    [
        (
            FakeInstalled(waiting=(JOB,), held=(JOB.runner,)),
            FakeBatch(BatchJobExists(VM)),
        ),
        (Retaken(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()),
    ],
    ids=["batch id taken", "name taken again"],
)
async def test_a_late_delivery_taking_the_job_back_is_left_to_the_next_pass(
    github: FakeInstalled, batch: FakeBatch
) -> None:
    """Between clearing a held name and launching, a late delivery can take the name
    or the Batch id; the pass starts nothing, raises nothing, and the next pass sees."""
    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.requests == []


class Replaced(FakeInstalled):
    """A late delivery registers the freed name and creates its VM before the pass
    looks the Batch id up."""

    def __init__(self, batch: FakeBatch, **kwargs: Any) -> None:
        """*batch* is where the late delivery's VM appears."""
        super().__init__(**kwargs)
        self.batch = batch

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Free the name, then let the late delivery register it and queue its VM."""
        removed = await super().remove_unused(job)
        await self.register(job)
        self.batch.states[job.runner] = QUEUED
        return removed


async def test_a_late_deliverys_new_vm_is_not_deleted_as_a_leftover() -> None:
    """The VM found after clearing a held name belongs to whoever holds the name now,
    so the pass leaves it and its runner to serve the job."""
    batch = FakeBatch()
    github = Replaced(batch, waiting=(JOB,), held=(JOB.runner,))

    assert await relaunch(JOB, github, batch, SHAPE) is False

    assert batch.deleted == []
    assert github.registered == [JOB.runner]


async def test_one_runs_refused_job_list_skips_no_other_run(app_key) -> None:
    """A run whose job list GitHub refuses still lets another run's waiting job start,
    and the pass fails once every run was read."""
    pem, _ = app_key
    later = replace(JOB, job_id=4270)
    estate = Estate(
        runs={
            "queued": [{"id": 1, "pull_requests": [{"number": 10}]}],
            "in_progress": [{"id": 4, "pull_requests": [{"number": 12}]}],
        },
        jobs={4: [_job(4270, "2026-11-24T09:50:00Z")]},
        states={4270: "queued"},
    )
    batch = FakeBatch()

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        with pytest.raises(RuntimeError, match="acme/widgets run 1: HTTPStatusError"):
            await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [later.runner]


async def test_a_run_listed_after_githubs_first_page_still_has_its_job_started(
    app_key,
) -> None:
    """GitHub lists 100 runs a page at most, so a run with an open pull request after
    100 others is read from the next page and its waiting job starts."""
    pem, _ = app_key
    others = [{"id": run, "pull_requests": []} for run in range(1000, 1100)]
    estate = Estate(
        runs={"queued": [*others, {"id": 4, "pull_requests": [{"number": 12}]}]},
        jobs={4: [_job(4270, "2026-11-24T09:50:00Z")]},
        states={4270: "queued"},
    )
    batch = FakeBatch()

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 1

    assert [request.job_id for request in batch.requests] == ["review-runner-4270"]


async def test_each_repository_in_a_pass_gets_a_token_for_itself(app_key) -> None:
    """One instance serves a pass over several repositories, so a token minted for
    one never carries another's calls."""
    pem, _ = app_key
    other = ReviewJob("queued", 5151, "acme/gadgets", 78, LABELS)
    tokens = iter(["ghs_widgets", "ghs_gadgets"])
    seen: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        """Mint a new token per request for one, and report every job queued."""
        seen.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": next(tokens)})
        return httpx.Response(200, json={"status": "queued"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        runners = GithubRunners(5772031, pem, client)
        for job in (JOB, other, JOB):
            assert await runners.still_queued(job) is True

    minted = [r for r in seen if r.url.path.endswith("/access_tokens")]
    assert [json.loads(r.content)["repositories"] for r in minted] == [
        ["widgets"],
        ["gadgets"],
    ]
    reads = [r for r in seen if "/actions/jobs/" in r.url.path]
    assert [(r.url.path.split("/")[3], r.headers["authorization"]) for r in reads] == [
        ("widgets", "Bearer ghs_widgets"),
        ("gadgets", "Bearer ghs_gadgets"),
        ("widgets", "Bearer ghs_widgets"),
    ]


def _vm(job_id: int, *, state: str = RUNNING, installation: int | None = 77):
    """A runner's Batch job as Batch lists it, labelled as `RunnerShape.request` does;
    *installation* None is a VM started before that label existed."""
    job = replace(JOB, job_id=job_id, installation_id=installation or 0)
    labels = dict(SHAPE.request(job, "jit").labels)
    if installation is None:
        del labels["ge-installation"]
    name = SHAPE.job_name(job.runner)
    return BatchJobView(name=name, uid=str(job_id), state=state, labels=labels)


async def test_a_vm_left_by_a_failed_delete_goes_on_the_next_pass(app_key) -> None:
    """Batch refuses to delete an ended job's VM after its runner is removed; the next
    pass finds that VM with no runner listed and deletes it."""
    pem, _ = app_key
    estate = Estate(
        runners=[{"id": 31, "name": "review-runner-4242", "busy": False}],
        states={4242: "completed"},
    )
    batch = FakeBatch(refused_deletes=1)
    batch.pool = [_vm(4242)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        with pytest.raises(RuntimeError, match="review-runner-4242: RuntimeError"):
            await relaunch_waiting(github, batch, SHAPE, NOW)
        assert estate.runners == [] and batch.deleted == []

        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == [VM]


@pytest.mark.parametrize("state", [QUEUED, SCHEDULED, RUNNING])
async def test_a_vm_whose_runner_github_lists_is_left_alone(app_key, state) -> None:
    """A launch registers its runner before creating its VM, so a VM waiting, starting
    or running a job has its runner listed and is never deleted as a leftover."""
    pem, _ = app_key
    estate = Estate(
        runners=[
            {"id": 33, "name": "review-runner-4243", "busy": False},
            {"id": 34, "name": "review-runner-4244", "busy": True},
        ],
        states={4243: "queued", 4244: "in_progress"},
    )
    batch = FakeBatch()
    batch.pool = [_vm(4243, state=state), _vm(4244)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == []
    assert batch.lists == [('labels.ge-purpose="review-runner"', ["us-east1"])]


async def test_only_a_live_vm_of_a_read_installation_with_no_runner_is_deleted(
    app_key,
) -> None:
    """A VM of the suspended installation, one from before the installation label,
    and ones ended or ending are left; a running VM with no runner listed is deleted."""
    pem, _ = app_key
    estate = Estate()
    batch = FakeBatch()
    batch.pool = [
        _vm(5001, installation=76),
        _vm(5002, installation=None),
        _vm(5003, state=SUCCEEDED),
        _vm(5004, state=CANCELLATION_IN_PROGRESS),
        _vm(5005, state=DELETION_IN_PROGRESS),
        _vm(5006),
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == [_vm(5006).name]


async def test_a_failed_runner_read_leaves_that_installations_vms(app_key) -> None:
    """Without the whole runner list a VM's runner may still be listed, so none is
    deleted, and the pass fails once the rest was tried."""
    pem, _ = app_key
    estate = Estate(unlisted=True)
    batch = FakeBatch()
    batch.pool = [_vm(5006)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        with pytest.raises(RuntimeError, match="widgets runner names: HTTPStatusError"):
            await relaunch_waiting(github, batch, SHAPE, NOW)

    assert batch.deleted == []


class LaunchedMidPass(Estate):
    """A delivery registers job 4243's runner and creates its VM just after the pass
    first reads the runner list."""

    def __init__(self, batch: FakeBatch) -> None:
        """*batch* is where the delivery's VM appears."""
        super().__init__()
        self.batch = batch

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer as GitHub does, then launch once the runner list was first read."""
        response = super().__call__(request)
        path = request.url.path
        if path.endswith("/actions/runners") and not self.runners:
            self.runners.append({"id": 33, "name": "review-runner-4243", "busy": False})
            self.batch.pool.append(_vm(4243, state=QUEUED))
        return response


async def test_a_vm_launched_while_the_pass_reads_github_is_left_alone(app_key) -> None:
    """Batch is read before GitHub, so a VM created after GitHub's runner list was read
    is not in the pass's Batch list either."""
    pem, _ = app_key
    batch = FakeBatch()
    estate = LaunchedMidPass(batch)

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.pool and batch.deleted == []


async def test_a_vm_the_sweep_deleted_is_not_deleted_again_by_relaunch() -> None:
    """An installation's VMs are swept before its jobs relaunch, so relaunch finds the
    leftover VM deleting and Batch gets one delete."""
    github, batch = FakeInstalled(waiting=(JOB,)), FakeBatch(BatchJobExists(VM))
    batch.states[JOB.runner] = RUNNING
    batch.pool = [_vm(JOB.job_id)]

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == [VM]


class Redelivered(FakeBatch):
    """A late delivery registers the job's runner again and recreates its VM as soon
    as Batch has deleted the old one."""

    def __init__(self, github: FakeInstalled) -> None:
        """*github* is where the late delivery registers its runner."""
        super().__init__(BatchJobExists(VM))
        self.github = github

    async def delete_job(self, name: str) -> None:
        """Delete the VM, then let the delivery take its name once."""
        await super().delete_job(name)
        if JOB.runner not in self.github.registered:
            await self.github.register(JOB)
            self.states[JOB.runner] = QUEUED


async def test_a_vm_recreated_under_a_swept_name_is_left_alone() -> None:
    """The VM a late delivery creates after the leftover is deleted has its runner
    listed, so the pass leaves that VM and its runner to serve the job."""
    github = FakeInstalled(waiting=(JOB,))
    batch = Redelivered(github)
    batch.states[JOB.runner] = RUNNING
    batch.pool = [_vm(JOB.job_id)]

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == [VM]
    assert github.registered == [JOB.runner]


class RunnerLeaves(Estate):
    """One of 101 busy runners leaves GitHub's list just after the pass reads its first
    page, so the 101st moves onto that page and the second lists nothing."""

    def __init__(self) -> None:
        """Runners 5000 to 5100, each running a job."""
        busy = [
            {"id": n, "name": f"review-runner-{n}", "busy": True}
            for n in range(5000, 5101)
        ]
        super().__init__(runners=busy)
        self.left = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer as GitHub does, then drop the first runner after the first page."""
        response = super().__call__(request)
        params = request.url.params
        listing = request.url.path.endswith("/actions/runners") and "name" not in params
        if listing and params.get("page") == "1" and not self.left:
            self.runners.pop(0)
            self.left = True
        return response


async def test_a_runner_a_shifted_page_left_out_keeps_its_vm(app_key) -> None:
    """The runner list missed runner 5100, but a read by its name lists it, so its VM
    is left; only that missing runner is read by name."""
    pem, _ = app_key
    estate = RunnerLeaves()
    batch = FakeBatch()
    batch.pool = [_vm(5100)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == []
    by_name = [r.url.params["name"] for r in estate.seen if "name" in r.url.params]
    assert by_name == ["review-runner-5100"]


class NamesRefused(Estate):
    """GitHub lists the runners but answers each read of one by name with a 502."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Refuse a read by name; answer anything else as GitHub does."""
        if "name" in request.url.params:
            self.seen.append(request)
            return httpx.Response(502, json={"message": "Server Error"})
        return super().__call__(request)


async def test_a_failed_read_by_name_keeps_the_vm_and_fails_the_pass(app_key) -> None:
    """A runner whose read by name failed may still hold the VM, so the VM is left and
    the pass fails once the rest was tried."""
    pem, _ = app_key
    estate = NamesRefused()
    batch = FakeBatch()
    batch.pool = [_vm(5006)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        with pytest.raises(RuntimeError, match="review-runner-5006 in acme/widgets"):
            await relaunch_waiting(github, batch, SHAPE, NOW)

    assert batch.deleted == []


class SharedInstallation(Estate):
    """Installation 77 covers widgets, which lists runner 5006 as busy, and then
    gadgets, which lists no runner and has no run."""

    def __init__(self) -> None:
        """Widgets' one runner."""
        super().__init__(
            runners=[{"id": 36, "name": "review-runner-5006", "busy": True}]
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer gadgets' reads and the repository list; the rest as GitHub does."""
        path = request.url.path
        if path == "/installation/repositories":
            self.seen.append(request)
            listed = [{"full_name": REPOSITORY}, {"full_name": "acme/gadgets"}]
            return httpx.Response(200, json={"repositories": listed})
        if path.startswith("/repos/acme/gadgets/actions/"):
            self.seen.append(request)
            key = "runners" if path.endswith("/runners") else "workflow_runs"
            return httpx.Response(200, json={key: []})
        return super().__call__(request)


async def test_a_runner_one_repository_lists_keeps_its_vm_with_no_name_read(
    app_key,
) -> None:
    """A VM's label names its installation, so a runner any of its repositories
    listed keeps the VM, and that runner is never read by name."""
    pem, _ = app_key
    estate = SharedInstallation()
    batch = FakeBatch()
    batch.pool = [_vm(5006)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == []
    assert [r for r in estate.seen if "name" in r.url.params] == []
    assert any(r.url.path == "/repos/acme/gadgets/actions/runners" for r in estate.seen)


class LaterRepositoryLists(SharedInstallation):
    """Widgets lists no runner; gadgets lists runners 5000 to 5100, and its full list
    misses runner 5100 to a shifted page, as `RunnerLeaves` does."""

    def __init__(self) -> None:
        """No runner in widgets; gadgets' runner reads go to a `RunnerLeaves`."""
        super().__init__()
        self.runners, self.gadgets = [], RunnerLeaves()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer gadgets' runner reads from the `RunnerLeaves`; the rest as
        `SharedInstallation` does."""
        if request.url.path == "/repos/acme/gadgets/actions/runners":
            self.seen.append(request)
            return self.gadgets(request)
        return super().__call__(request)


async def test_a_runner_only_a_later_repository_lists_by_name_keeps_its_vm(
    app_key,
) -> None:
    """Every repository of the installation is read by name, so runner 5100 keeps its
    VM when only gadgets, the second repository, lists it by name."""
    pem, _ = app_key
    estate = LaterRepositoryLists()
    batch = FakeBatch()
    batch.pool = [_vm(5100)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == []
    by_name = [r.url.path.split("/")[3] for r in estate.seen if "name" in r.url.params]
    assert by_name == ["widgets", "gadgets"]
