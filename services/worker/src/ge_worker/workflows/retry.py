"""Activity retry policies: a worker restart is never a step's failure. A capped policy
lives here only, and `RESTART_EXEMPT` names each activity using one, with the reason."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

#: Retries through restarts and transient faults until the step succeeds or the
#: workflow is cancelled; a refusal ends it by raising a non-retryable error.
RESTART_SAFE = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
)
# Review finding shown invalid: this ceiling refuses no work, it only bounds the wait
# before a live key's revoke is asked again; `RESTART_SAFE` has one too, and without it
# Temporal waits up to 100 times the initial interval (200 s).
#: Idempotent job steps retry through worker faults; the row decides what they do.
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
)
#: One attempt; each activity on it gives its reason in `RESTART_EXEMPT` (a second paid
#: execution, the job's own recovery, or the next scheduled sweep).
ONE_ATTEMPT = RetryPolicy(maximum_attempts=1)
#: Three attempts for passes and reads whose failure the next run, the next ask or the
#: workflow's own wait after a failed pass repairs.
THREE_ATTEMPTS = RetryPolicy(maximum_attempts=3)
#: The wait after a pass that failed, before the pass runs again.
FIRST_FAILURE_WAIT = timedelta(seconds=30)
#: A timer's range: protobuf's Duration ends at 315,576,000,000 s, and a doubled wait
#: past it waits for an ask with no timer, since `timedelta` overflows soon after.
LONGEST_TIMER = timedelta(seconds=315_576_000_000)


def failure_wait(failed: int) -> timedelta | None:
    """Double the failure wait until it exceeds Temporal's timer range."""
    doubled = 2 ** (failed - 1)
    if doubled > LONGEST_TIMER / FIRST_FAILURE_WAIT:
        return None
    return FIRST_FAILURE_WAIT * doubled


async def wait_after_failure(failed: int, asked: Callable[[], bool]) -> None:
    """Wait the failure delay or until asked, with an ask alone beyond timer range."""
    with suppress(TimeoutError):
        await workflow.wait_condition(asked, timeout=failure_wait(failed))


def attempts_to_ceiling(policy: RetryPolicy) -> int:
    """Tries made, every one refused, by the time the policy's wait stops growing."""
    tries, wait = 1, policy.initial_interval
    while (
        policy.maximum_interval is not None
        and policy.backoff_coefficient > 1
        and wait < policy.maximum_interval
    ):
        tries, wait = tries + 1, wait * policy.backoff_coefficient
    return tries


#: Activities on a capped policy, each with why losing an attempt to a restart is safe.
RESTART_EXEMPT: dict[str, str] = {
    "repo_snapshot_refresh": (
        "a refresh only rereads and stores the same snapshot; a restart's next "
        "webhook or read refreshes it again"
    ),
    "plugin_run_launch": (
        "a blind retry could start a second paid execution; a launch that started "
        "is recovered from its STARTED_FAILURE details"
    ),
    "task_qa_launch": (
        "a blind retry could start a second paid execution; task_qa_finish files "
        "the failed launch on the session"
    ),
    "trace_conversion_launch": (
        "a blind retry could start a second paid execution; trace_conversion_finish "
        "files the failed launch on the group"
    ),
    "job_launch": (
        "a failed launch goes through the job's own recovery, never a blind retry"
    ),
    "housekeeping": (
        "the next scheduled run of the same sweep is the retry, and the round "
        "registry runs its pass again after a wait that doubles"
    ),
    "analyze_rebuild_pass": (
        "a board that fails keeps its rebuild mark, and the workflow runs the pass "
        "again after a wait that doubles"
    ),
    "gateway_cleanup_pass": (
        "a refused key, entry, context or secret stays unreleased, and the workflow "
        "runs the pass again after a wait that doubles"
    ),
    "score_drain_pass": (
        "a failed family keeps its queued row, and the next score change asks for "
        "a drain again"
    ),
    "catalog_search_build": (
        "a failed build leaves the stored versions as they were, and the workflow "
        "runs it again after a wait that doubles"
    ),
    "search_v2_build": (
        "retrying a launch could start a second paid execution. The workflow "
        "backs off and checks the latest publication before launching again"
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

__all__ = [
    "FIRST_FAILURE_WAIT",
    "LONGEST_TIMER",
    "ONE_ATTEMPT",
    "RESTART_EXEMPT",
    "RESTART_SAFE",
    "STEP_RETRY",
    "THREE_ATTEMPTS",
    "attempts_to_ceiling",
    "failure_wait",
    "wait_after_failure",
]
