"""`RepoImportWorkflow` reads every pending folder and always closes the import."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_worker.workflows.repo_import import RepoImportWorkflow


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
            activities=[fake.pending, fake.task, fake.finish],
        ):
            await env.client.execute_workflow(
                RepoImportWorkflow.run,
                "import-1",
                id=f"repo-import-{uuid4()}",
                task_queue=queue,
            )
    assert fake.calls == [
        ("pending", "import-1"),
        ("task", "alpha"),
        ("task", "broken"),
        ("task", "broken"),
        ("task", "broken"),
        ("task", "gamma"),
        ("finish", "import-1"),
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
            activities=[fake.pending, fake.task, fake.finish],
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
            activities=[fake.pending, fake.task, fake.finish],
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
        ("pending", "b"),
        ("pending", "d"),
        ("finish", "import-3"),
    ]
    assert [call[1] for call in fake.calls if call[0] == "task"] == fake.FOLDERS
