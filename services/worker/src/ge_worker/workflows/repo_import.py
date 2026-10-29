"""One repository import: the blobs its pending folders lack copied once, then each
folder read by its own activity, then the import closed."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

#: A folder's read is idempotent (content-addressed store, digest identity), so a
#: crashed attempt retries; three attempts then leave it for `finish` to mark unread.
_FOLDER_RETRY = RetryPolicy(maximum_attempts=3)
#: Folders one run reads before it continues as new: each folder is several history
#: events, and Temporal ends a run at 51,200.
FOLDERS_PER_RUN = 1000
#: Folders one import reads at once: each is its own activity and transaction, so they
#: are independent; the bound keeps one import from crowding GitHub and the pool.
FOLDERS_IN_FLIGHT = 8
_FOLDERS_IN_FLIGHT_PATCH = "repo-import-folders-in-flight"
_BLOBS_FIRST_PATCH = "repo-import-blobs-first"


@workflow.defn(name="RepoImportWorkflow")
class RepoImportWorkflow:
    """Reads an import started by `POST /repo-sources/{id}/imports`."""

    @workflow.run
    async def run(
        self, import_id: str, after: str | None = None, per_run: int = FOLDERS_PER_RUN
    ) -> None:
        """Read the pending folders after *after*, a page per run, then close the import
        whatever happened to them."""
        try:
            paths: list[str] = await workflow.execute_activity(
                "repo_import_pending",
                args=[import_id, after, per_run],
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=_FOLDER_RETRY,
                result_type=list[str],
            )
        except ActivityError:
            # Finish still runs and marks every folder unread, freeing the slot.
            paths = []
        if paths and workflow.patched(_BLOBS_FIRST_PATCH):
            with contextlib.suppress(ActivityError):
                # Each folder copies whatever this missed itself.
                await workflow.execute_activity(
                    "repo_import_blobs",
                    args=[import_id, after, per_run],
                    start_to_close_timeout=timedelta(minutes=15),
                    retry_policy=_FOLDER_RETRY,
                )
        # Review note (PR 838): no pre-split control-queue run reaches this unpatched;
        # imports moved queues on 2026-10-10 (#818), and one still running an hour
        # later is superseded (repo_imports.STALE_AFTER), its folders writing nothing.
        if workflow.patched(_FOLDERS_IN_FLIGHT_PATCH):
            slots = asyncio.Semaphore(FOLDERS_IN_FLIGHT)
            await asyncio.gather(
                *(self._read_folder(import_id, path, slots) for path in paths)
            )
        else:
            # Runs started before the patch replay their folders one at a time.
            for path in paths:
                await self._read_folder(import_id, path)
        if len(paths) == per_run:
            # A full page may have more behind it; the next run starts past this one.
            workflow.continue_as_new(args=[import_id, paths[-1], per_run])
        # Retried until it lands: a running import holds its repository's only slot.
        await workflow.execute_activity(
            "repo_import_finish",
            import_id,
            start_to_close_timeout=timedelta(minutes=1),
        )

    async def _read_folder(
        self, import_id: str, path: str, slots: asyncio.Semaphore | None = None
    ) -> None:
        """Read one folder, holding a slot when given one; a folder that keeps failing
        is left pending for `finish` to mark, never failing the import."""
        async with slots or contextlib.nullcontext():
            try:
                await workflow.execute_activity(
                    "repo_import_task",
                    args=[import_id, path],
                    start_to_close_timeout=timedelta(minutes=15),
                    retry_policy=_FOLDER_RETRY,
                )
            except ActivityError:
                return


__all__ = ["FOLDERS_IN_FLIGHT", "RepoImportWorkflow"]
