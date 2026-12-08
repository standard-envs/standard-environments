"""One deployment's gateway cleanup, run one pass at a time."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import timedelta
from itertools import count

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_core.ports.gateway_cleanup import (
        CleanupRequest,
        CleanupResult,
        CleanupVersion,
    )
    from ge_worker.workflows.retry import (
        THREE_ATTEMPTS,
        failure_wait,
        wait_after_failure,
    )


_VERSION_RETRIES = "gateway-cleanup-version-retries"


@dataclass(frozen=True)
class _CleanupRetry:
    """A refusal count and deadline, or a due target waiting for an ask."""

    version: CleanupVersion
    failures: int
    retry_at: float | None


@dataclass(frozen=True)
class GatewayCleanupInput:
    """Heartbeat, pending asks and failure state carried across continue-as-new."""

    heartbeat_seconds: float = 120.0
    failed_passes: int = 0
    retries: list[_CleanupRetry] = field(default_factory=list)
    scan_new: bool = True


def _update_retries(
    known: dict[CleanupVersion, _CleanupRetry],
    result: CleanupResult,
    due: list[CleanupVersion],
    now: float,
) -> dict[CleanupVersion, _CleanupRetry]:
    """Keep present holds and give each refused version its next deadline."""
    attempted = set(due)
    pending = {
        version: replace(known[version], retry_at=None)
        if version in attempted
        else known[version]
        for version in result.retained
    }
    for version in result.refused:
        previous = known.get(version)
        failures = 1 if previous is None else previous.failures + 1
        wait = failure_wait(failures)
        pending[version] = _CleanupRetry(
            version, failures, None if wait is None else now + wait.total_seconds()
        )
    return pending


# polling-allowed: retry GatewayCleanupWorkflow._run_versioned failure-only wait
@workflow.defn(name="GatewayCleanupWorkflow")
class GatewayCleanupWorkflow:
    """Clean new work on an ask and retry each refused version on its own deadline."""

    def __init__(self) -> None:
        """No ask and no discarded secret has arrived yet."""
        self.asked = False
        self.discarded: list[CleanupVersion] = []

    @workflow.signal
    def ask(self) -> None:
        """Run one more pass: each start that joins this run sends it."""
        self.asked = True

    @workflow.signal
    def discard(self, versions: list[CleanupVersion]) -> None:
        """Keep the secrets a commit gave up for the pass its `ask` starts."""
        # Storing is all it may do: a run an older worker left open issued no command
        # for it, and replays here.
        # Review (`_run_legacy` loses these) does not hold: since 2026-11-23 a run
        # leaves that loop at its first live look, and each worker start asks for one.
        self.discarded.extend(versions)

    @workflow.run
    async def run(self, request: GatewayCleanupInput) -> None:
        """Clean until a pass leaves nothing refused and no ask arrived during it."""
        if workflow.patched(_VERSION_RETRIES):
            await self._run_versioned(request)
            return
        await self._run_legacy(request)

    async def _run_legacy(self, request: GatewayCleanupInput) -> None:
        """Replay the original passes until a live pass can adopt versioned retries."""
        failed = request.failed_passes
        # Review (headless, replay of 100-pass continue-as-new) stands: ContinueAsNew is
        # terminal and closes its run, so no open workflow history holds one; passes
        # 0..99 emit identical activity/timer commands, and pass 101 runs live.
        for passes in count():
            # Asks grow the history without spending passes, so the server's suggestion
            # hands over; the next execution opens with a pass that answers them.
            if workflow.info().is_continue_as_new_suggested():
                # Review (2026-11-19), shown invalid: main already handed over here on
                # the suggestion (break, then continue_as_new), so replay issues the
                # same command and no patch is needed.
                workflow.continue_as_new(replace(request, failed_passes=failed))
            if workflow.patched(f"{_VERSION_RETRIES}/{passes}"):
                await self._run_versioned(replace(request, failed_passes=failed))
                return
            self.asked = False
            try:
                await workflow.execute_activity(
                    "gateway_cleanup_pass",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=THREE_ATTEMPTS,
                )
            except ActivityError as error:
                # A cancel ends the run; a pass that left a refusal waits, then reruns.
                if is_cancelled_exception(error):
                    raise
                # Review (a row no deployment clears doubles the wait to hours) does not
                # hold: each worker's orphan reconcile asks, which ends the wait
                # (`test_an_ask_ends_the_wait_after_a_refused_pass_at_once`).
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            failed = 0
            # An ask may arrive after the pass's last read, even as the run closes.
            if not self.asked:
                return

    async def _run_versioned(self, request: GatewayCleanupInput) -> None:
        """Run a new-work or due pass, keeping failure deadlines in workflow state."""
        retries = {retry.version: retry for retry in request.retries}
        scan_new = request.scan_new
        failed = request.failed_passes
        while True:
            for version in self.discarded:
                retries.setdefault(version, _CleanupRetry(version, 0, None))
            self.discarded.clear()
            include_new = scan_new or self.asked
            if not include_new and not retries:
                return
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(
                    replace(
                        request,
                        failed_passes=failed,
                        retries=list(retries.values()),
                        scan_new=include_new,
                    )
                )
            now = workflow.time()
            due = [
                retry.version
                for retry in retries.values()
                if (include_new if retry.retry_at is None else retry.retry_at <= now)
            ]
            if not include_new and not due:
                nearest = min(
                    (r.retry_at for r in retries.values() if r.retry_at is not None),
                    default=None,
                )
                wait = None if nearest is None else timedelta(seconds=nearest - now)
                with suppress(TimeoutError):
                    await workflow.wait_condition(lambda: self.asked, timeout=wait)
                continue

            self.asked = False
            due_versions = set(due)
            try:
                result = await workflow.execute_activity(
                    "gateway_cleanup_pass",
                    CleanupRequest(
                        held=[
                            version
                            for version in retries
                            if version not in due_versions
                        ],
                        due=due,
                        include_new=include_new,
                    ),
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=THREE_ATTEMPTS,
                    result_type=CleanupResult,
                )
            except ActivityError as error:
                if is_cancelled_exception(error):
                    raise
                scan_new = include_new
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            retries = _update_retries(retries, result, due, workflow.time())
            scan_new = False
            failed = 0


__all__ = ["GatewayCleanupInput", "GatewayCleanupWorkflow"]
