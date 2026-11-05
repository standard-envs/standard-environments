"""Activity retry policies: a worker restart is never a step's failure. A capped policy
lives here only, and `RESTART_EXEMPT` names each activity using one, with the reason."""

from __future__ import annotations

from datetime import timedelta

from temporalio.common import RetryPolicy

#: Retries through restarts and transient faults until the step succeeds or the
#: workflow is cancelled; a refusal ends it by raising a non-retryable error.
RESTART_SAFE = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
)
#: One attempt; each activity on it gives its reason in `RESTART_EXEMPT` (a second paid
#: execution, the job's own recovery, or the next scheduled sweep).
ONE_ATTEMPT = RetryPolicy(maximum_attempts=1)
#: Three attempts for passes and reads whose failure the next run or ask repairs.
THREE_ATTEMPTS = RetryPolicy(maximum_attempts=3)

#: Activities on a capped policy, each with why losing an attempt to a restart is safe.
RESTART_EXEMPT: dict[str, str] = {
    "plugin_run_launch": (
        "a blind retry could start a second paid execution; a launch that started "
        "is recovered from its STARTED_FAILURE details"
    ),
    "task_qa_launch": (
        "a blind retry could start a second paid execution; task_qa_finish files "
        "the failed launch on the session"
    ),
    "job_launch": (
        "a failed launch goes through the job's own recovery, never a blind retry"
    ),
    "housekeeping": "the next scheduled run of the same sweep is the retry",
    "analyze_rebuild_pass": (
        "a board that fails keeps its rebuild mark, and the next ask runs it again"
    ),
    "analyze_follow_pass": (
        "a pass that fails is dropped, and the board's next change or rebuild brings "
        "its stored rows level"
    ),
    "score_drain_pass": (
        "a failed family keeps its queued row, and the next score change asks for "
        "a drain again"
    ),
    "repo_import_pending": (
        "the path query only reads, and when it keeps failing finish marks every "
        "folder unread and frees the slot"
    ),
    "repo_import_blobs": (
        "the prefetch's failure is suppressed, and each folder's own read copies "
        "whatever it missed"
    ),
    "repo_import_task": (
        "a folder's read is idempotent, and one that keeps failing is left for finish "
        "to mark unread"
    ),
}

__all__ = ["ONE_ATTEMPT", "RESTART_EXEMPT", "RESTART_SAFE", "THREE_ATTEMPTS"]
