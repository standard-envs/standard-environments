"""A reconcile pass deletes a review VM left with no runner, and keeps a VM when a
read lists its runner or fails."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from test_review_runner_relaunch import NOW, Estate, FakeInstalled, _vm
from test_review_runners import JOB, REPOSITORY, SHAPE, VM, FakeBatch
from test_review_runners import app_key as app_key  # noqa: F401 -- fixture

from ge_api.services.review_runners import (
    GithubRunners,
    ReviewJob,
    relaunch_waiting,
)
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    DELETION_IN_PROGRESS,
    QUEUED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchJobExists,
    BatchJobView,
)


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
    """A delivery creates job 4243's VM just after the pass first reads the runner list,
    and GitHub lags in listing its runner, so no read in the pass lists it."""

    def __init__(self, batch: FakeBatch) -> None:
        """*batch* is where the delivery's VM appears."""
        super().__init__()
        self.batch = batch

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer as GitHub does; the first runner read of any kind creates the VM, as a
        delivery arriving after the pass's Batch read would."""
        response = super().__call__(request)
        path = request.url.path
        if path.endswith("/actions/runners") and not self.batch.pool:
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


@pytest.mark.parametrize(("offset", "deleted"), [(-1, True), (0, False), (1, False)])
async def test_a_vm_created_after_the_pass_began_is_left_alone(
    app_key, offset, deleted
) -> None:
    """A delivery can create a VM while Batch is still listing; one created at or after
    the pass began is kept though no read lists its runner, one made before is not."""
    pem, _ = app_key
    batch = FakeBatch()
    vm = replace(_vm(4244, state=QUEUED), create_time=NOW + timedelta(seconds=offset))
    batch.pool = [vm]

    async with httpx.AsyncClient(transport=httpx.MockTransport(Estate())) as client:
        github = GithubRunners(5772031, pem, client)
        assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.deleted == ([vm.name] if deleted else [])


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
        self.runners: list[dict] = []
        self.gadgets = RunnerLeaves()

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


class ListRefused(FakeBatch):
    """Batch refuses to list the review runners' VMs."""

    async def list_jobs(
        self, label_filter: str, *, regions: Sequence[str]
    ) -> list[BatchJobView]:
        """Raise, as Batch does when it refuses the list."""
        raise RuntimeError("Batch refused the list")


async def test_a_refused_vm_list_skips_only_the_sweep() -> None:
    """With the VM list refused, the waiting job starts and the ended job's runner is
    retired with its VM; no other VM is deleted, and the pass fails naming the list."""
    ended = ReviewJob("completed", 4343, REPOSITORY, 77, ())
    github, batch = FakeInstalled(waiting=(JOB,), left=(ended,)), ListRefused()

    with pytest.raises(RuntimeError, match="review runner VMs: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [JOB.runner]
    assert github.removed == [ended.runner]
    assert batch.deleted == [SHAPE.job_name(ended.runner)]
