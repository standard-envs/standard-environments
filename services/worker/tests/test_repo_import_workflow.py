"""`RepoImportWorkflow` reads every pending folder and always closes the import."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from uuid import uuid4

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from ge_worker.workflows.repo_import import FOLDERS_IN_FLIGHT, RepoImportWorkflow


class FakeImport:
    """Activities recording each call; folder `broken` fails every attempt."""

    def __init__(self) -> None:
        """Start with no calls."""
        self.calls: list[tuple[str, ...]] = []

    @activity.defn(name="repo_import_pending")
    async def pending(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> list[str]:
        """Three folders, the middle one broken."""
        self.calls.append(("pending", import_id))
        return ["alpha", "broken", "gamma"]

    @activity.defn(name="repo_import_blobs")
    async def blobs(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> None:
        """Copy the page's blobs."""
        self.calls.append(("blobs", after or ""))

    @activity.defn(name="repo_import_task")
    async def task(self, import_id: str, path: str) -> None:
        """Read one folder; `broken` raises as an unexpected error would."""
        self.calls.append(("task", path))
        if path == "broken":
            raise RuntimeError("GitHub reset the connection")

    @activity.defn(name="repo_import_finish")
    async def finish(self, import_id: str) -> None:
        """Close the import."""
        self.calls.append(("finish", import_id))


async def test_a_folder_that_keeps_failing_does_not_stop_the_others() -> None:
    """A broken folder gets three tries; the rest are read, then the import closes."""
    fake = FakeImport()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                "import-1",
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
            )
    # Folders run side by side, so only the calls are fixed, not their order.
    assert fake.calls[:2] == [("pending", "import-1"), ("blobs", "")]
    assert fake.calls[-1] == ("finish", "import-1")
    assert sorted(fake.calls[2:-1]) == [
        ("task", "alpha"),
        ("task", "broken"),
        ("task", "broken"),
        ("task", "broken"),
        ("task", "gamma"),
    ]


class BrokenPending(FakeImport):
    """Activities whose pending read fails every attempt."""

    @activity.defn(name="repo_import_pending")
    async def pending(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> list[str]:
        """Fail as a database blip would."""
        self.calls.append(("pending", import_id))
        raise RuntimeError("database unavailable")


async def test_a_failed_pending_read_still_closes_the_import() -> None:
    """Finish runs even when the folder list cannot be read, freeing the slot."""
    fake = BrokenPending()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                "import-2",
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
            )
    assert fake.calls[-1] == ("finish", "import-2")
    assert ("pending", "import-2") in fake.calls


class ManyFolders(FakeImport):
    """Five pending folders, read past a cursor a page at a time."""

    FOLDERS = ["a", "b", "c", "d", "e"]

    @activity.defn(name="repo_import_pending")
    async def pending(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> list[str]:
        """The folders after *after*, at most *limit* of them."""
        self.calls.append(("pending", after or ""))
        rest = [path for path in self.FOLDERS if after is None or path > after]
        return rest[:limit] if limit else rest


async def test_a_large_import_continues_as_new_and_reads_every_folder_once() -> None:
    """Temporal caps a run's history, so each run reads a page and passes its cursor."""
    fake = ManyFolders()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                args=["import-3", None, 2],
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
                execution_timeout=timedelta(minutes=5),
            )
    assert [call for call in fake.calls if call[0] != "task"] == [
        ("pending", ""),
        ("blobs", ""),
        ("pending", "b"),
        ("blobs", "b"),
        ("pending", "d"),
        ("blobs", "d"),
        ("finish", "import-3"),
    ]
    assert sorted(call[1] for call in fake.calls if call[0] == "task") == fake.FOLDERS


class SlowFolders(FakeImport):
    """Ten pending folders whose reads each take a moment, counting reads in flight."""

    FOLDERS = [f"task-{index:02d}" for index in range(10)]

    def __init__(self) -> None:
        """Start with nothing in flight."""
        super().__init__()
        self.in_flight = 0
        self.peak = 0
        self.full = asyncio.Event()

    @activity.defn(name="repo_import_pending")
    async def pending(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> list[str]:
        """All ten folders."""
        return list(self.FOLDERS)

    @activity.defn(name="repo_import_task")
    async def task(self, import_id: str, path: str) -> None:
        """Hold the read until the bound's worth is in flight, so overlap does not
        hang on timing; a run that never fills the bound waits out the timeout."""
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        if self.in_flight == FOLDERS_IN_FLIGHT:
            self.full.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.full.wait(), timeout=2)
        self.in_flight -= 1
        self.calls.append(("task", path))


async def test_folders_are_read_several_at_a_time_up_to_the_bound() -> None:
    """Folders are independent, so an import reads FOLDERS_IN_FLIGHT of them at once
    instead of one after another, and never more."""
    fake = SlowFolders()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                "import-4",
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
            )
    assert fake.peak == FOLDERS_IN_FLIGHT
    assert sorted(call[1] for call in fake.calls if call[0] == "task") == fake.FOLDERS
    assert fake.calls[-1] == ("finish", "import-4")


@workflow.defn(name="RepoImportWorkflow")
class SequentialRepoImportWorkflow:
    """The workflow as it ran before folders were read side by side."""

    @workflow.run
    async def run(self, import_id: str) -> None:
        """Read each pending folder after the last, then close the import."""
        paths: list[str] = await workflow.execute_activity(
            "repo_import_pending",
            args=[import_id, None, 1000],
            start_to_close_timeout=timedelta(minutes=1),
            result_type=list[str],
        )
        for path in paths:
            try:
                await workflow.execute_activity(
                    "repo_import_task",
                    args=[import_id, path],
                    start_to_close_timeout=timedelta(minutes=15),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError:
                continue
        await workflow.execute_activity(
            "repo_import_finish",
            import_id,
            start_to_close_timeout=timedelta(minutes=1),
        )


async def test_an_import_started_before_the_change_replays_on_the_new_worker() -> None:
    """A deploy mid-import replays its history on the new code, which must take the
    one-at-a-time path for it rather than fail as nondeterministic."""
    fake = FakeImport()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        workflow_id = f"repo-import-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[SequentialRepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                SequentialRepoImportWorkflow.run,
                "import-5",
                id=workflow_id,
                task_queue=queue,
            )
        history = await env.client.get_workflow_handle(workflow_id).fetch_history()

    await Replayer(workflows=[RepoImportWorkflow]).replay_workflow(history)


async def test_an_import_prefetches_its_blobs_before_its_folders() -> None:
    """Each page copies its folders' missing blobs once before any folder is read,
    so folders that share files never race to read them from GitHub."""
    fake = SlowFolders()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                "import-6",
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
            )
    assert fake.calls[0] == ("blobs", "")
    assert sorted(call[1] for call in fake.calls[1:-1]) == fake.FOLDERS


class FailingBlobs(FakeImport):
    """Activities whose blob copy fails every attempt."""

    @activity.defn(name="repo_import_blobs")
    async def blobs(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> None:
        """Fail as a GitHub outage would."""
        self.calls.append(("blobs", after or ""))
        raise RuntimeError("GitHub reset the connection")


async def test_a_failed_blob_copy_still_reads_every_folder() -> None:
    """The copy only saves reads: when it keeps failing, each folder reads its own
    files as before, and the import still closes."""
    fake = FailingBlobs()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RepoImportWorkflow],
            activities=[fake.pending, fake.blobs, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                "import-7",
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
            )
    assert fake.calls.count(("blobs", "")) == 3
    assert {call[1] for call in fake.calls if call[0] == "task"} == {
        "alpha",
        "broken",
        "gamma",
    }
    assert fake.calls[-1] == ("finish", "import-7")


@workflow.defn(name="RepoImportWorkflow")
class FoldersInFlightRepoImportWorkflow:
    """The workflow as it ran before a page's blobs were copied first."""

    @workflow.run
    async def run(self, import_id: str, after: str | None = None) -> None:
        """Read the pending folders several at a time, then close the import."""
        paths: list[str] = await workflow.execute_activity(
            "repo_import_pending",
            args=[import_id, after, 1000],
            start_to_close_timeout=timedelta(minutes=1),
            result_type=list[str],
        )
        if workflow.patched("repo-import-folders-in-flight"):
            slots = asyncio.Semaphore(FOLDERS_IN_FLIGHT)

            async def read(path: str) -> None:
                """One folder under a slot; a failing one is left for finish."""
                async with slots:
                    with contextlib.suppress(ActivityError):
                        await workflow.execute_activity(
                            "repo_import_task",
                            args=[import_id, path],
                            start_to_close_timeout=timedelta(minutes=15),
                            retry_policy=RetryPolicy(maximum_attempts=3),
                        )

            await asyncio.gather(*(read(path) for path in paths))
        await workflow.execute_activity(
            "repo_import_finish",
            import_id,
            start_to_close_timeout=timedelta(minutes=1),
        )


async def test_an_import_started_before_the_prefetch_replays_on_the_new_worker() -> (
    None
):
    """A deploy mid-import replays a run that never copied blobs first; the new code
    must skip the copy for it rather than fail as nondeterministic."""
    fake = FakeImport()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"repo-import-test-{uuid4()}"
        workflow_id = f"repo-import-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[FoldersInFlightRepoImportWorkflow],
            activities=[fake.pending, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                FoldersInFlightRepoImportWorkflow.run,
                "import-8",
                id=workflow_id,
                task_queue=queue,
            )
        history = await env.client.get_workflow_handle(workflow_id).fetch_history()

    assert ("blobs", "") not in fake.calls
    await Replayer(workflows=[RepoImportWorkflow]).replay_workflow(history)
