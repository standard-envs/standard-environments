"""One repository import: each pending folder read by its own activity, then closed."""

from __future__ import annotations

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
        for path in paths:
            try:
                await workflow.execute_activity(
                    "repo_import_task",
                    args=[import_id, path],
                    start_to_close_timeout=timedelta(minutes=15),
                    retry_policy=_FOLDER_RETRY,
                )
            except ActivityError:
                continue
        if len(paths) == per_run:
            # A full page may have more behind it; the next run starts past this one.
            workflow.continue_as_new(args=[import_id, paths[-1], per_run])
        # Retried until it lands: a running import holds its repository's only slot.
        await workflow.execute_activity(
            "repo_import_finish",
            import_id,
            start_to_close_timeout=timedelta(minutes=1),
        )


__all__ = ["RepoImportWorkflow"]
