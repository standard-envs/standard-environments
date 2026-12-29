"""Engine and session factory.

One engine per process, created lazily so importing `ge_api` does not open a
connection -- which is what lets `export_openapi.py` run in CI with no database
anywhere.

`expire_on_commit=False` because FastAPI serializes response models *after* the
request's session closes. With the default, every attribute access after commit
issues a refresh against a connection that is gone, and the failure looks like a
mysterious `MissingGreenlet` rather than what it is.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import event, func, inspect, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_session,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, SessionTransaction

from ge_api.db.cloud_sql import CloudSqlCreator
from ge_api.performance import TimedAsyncAdaptedQueuePool
from ge_api.services.worker_wakes import DISPATCHER_SUBJECT, QUEUE_CHANNEL
from ge_api.settings import ApiSettings, get_api_settings
from ge_cli_core.scrubber import scrub

logger = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_cloud_sql: CloudSqlCreator | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
#: How long a request waits for one of the pool's connections before it fails.
POOL_WAIT_SECONDS: Final = 30.0
_WAKE_KEY = "ge_wake_job_dispatcher"
_FAILED_KEY = "ge_failed_job_lines"
_RUN_WRITE_FENCE_KEY = "ge_dataset_run_write_fence"
_TURN_KEY = "ge_session_turn"


def session_turn(session: AsyncSession) -> asyncio.Lock:
    """The lock that reads started side by side on *session* take turns on, since a
    session runs one statement at once."""
    turn: asyncio.Lock = session.info.setdefault(_TURN_KEY, asyncio.Lock())
    return turn


def schedule_run_write_fence(
    session: AsyncSession, fence: Callable[[AsyncSession], Awaitable[None]]
) -> None:
    """Run a dataset pipeline row fence after the commit's other SQL hooks."""
    session.sync_session.info[_RUN_WRITE_FENCE_KEY] = fence


def wake_dispatcher_on_commit(session: Session) -> None:
    """Ask for a dispatcher pass with this commit, for a change its triggers miss."""
    session.info[_WAKE_KEY] = True


#: The jobs of runs a cancel may end in this transaction; its commit asks.
SETTLED_KEY = "ge_settled_jobs"


def ask_at_commit(session: AsyncSession, jobs: Iterable[UUID]) -> None:
    """Ask as `ask_after_retry_decisions` does for these *jobs* when this transaction
    commits, once its caller holds every row lock it takes and no board mark yet."""
    session.sync_session.info.setdefault(SETTLED_KEY, set()).update(jobs)


@event.listens_for(Session, "after_flush")
def _note_job_failures(session: Session, _context: Any) -> None:
    """Hold one line per job this transaction moved to `failed`, logged on commit."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    for row in (*session.new, *session.dirty):
        if not isinstance(row, JobSubmission):
            continue
        if row.status != RunStatus.FAILED:
            # Moved off `failed` before commit: the database will not hold the failure.
            if inspect(row).attrs.status.history.added:
                for lines in session.info.get(_FAILED_KEY, {}).values():
                    lines.pop(row.job_id, None)
            continue
        # An imported external run failed elsewhere; nothing in production did.
        if row.orchestration == "external":
            continue
        if row not in session.new and not inspect(row).attrs.status.history.added:
            continue
        # Keyed by the innermost transaction: a savepoint rollback drops only its own.
        owner = session.get_nested_transaction() or session.get_transaction()
        line = (
            f"job failed job_id={row.job_id} kind={row.kind} lane={row.environment} "
            f"reason={row.failure_reason or 'none'} retryable={row.failure_retryable} "
            f"stage={row.failure_stage or 'none'}"
        )
        # Last and quoted: the metric's ` kind=` and ` reason=` extractors match first.
        if row.last_error:
            line += f" error={json.dumps(scrub(row.last_error))}"
        lines = session.info.setdefault(_FAILED_KEY, {}).setdefault(owner, {})
        lines[row.job_id] = line


@event.listens_for(Session, "after_rollback")
def _forget_dispatcher_wake(session: Session) -> None:
    """A rolled-back transaction gave the dispatcher no work, so it wakes nothing."""
    # A rolled-back savepoint also fires after_rollback: the outer ask still stands.
    if session.get_nested_transaction() is None:
        session.info.pop(_WAKE_KEY, None)


@event.listens_for(Session, "after_soft_rollback")
def _forget_job_failures(session: Session, previous: SessionTransaction) -> None:
    """A rolled-back savepoint drops its own lines; the outermost rollback drops all."""
    pending = session.info.get(_FAILED_KEY)
    if pending is not None:
        pending.pop(previous, None)
    if previous.parent is None:
        session.info.pop(_FAILED_KEY, None)


# Review finding (PR 1158, move projection off request commits) stands for one family:
# a task-row change re-projects it in the writer's commit (3.1-4.5 s for the largest).
# A change to several families goes to the score drain (principal, 2026-10-30).
@event.listens_for(Session, "before_commit")
def _project_scores(session: Session) -> None:
    """Project the scores this transaction changed, so they commit with the change."""
    from ge_api.services.score_projection import project_on_commit

    project_on_commit(session)


@event.listens_for(Session, "before_commit")
def _ask_for_settled_runs(session: Session) -> None:
    """Ask for the runs this transaction's cancels ended, once it holds every
    row lock it takes: a loop of cancels never waits on a job row holding a mark."""
    from ge_api.services.run_ends import ask_settled_on_commit

    ask_settled_on_commit(session)


@event.listens_for(Session, "after_rollback")
def _forget_settled_runs(session: Session) -> None:
    """A rolled-back transaction settled nothing, so it asks for no run."""
    # A rolled-back savepoint also fires after_rollback: the outer cancel still stands.
    if session.get_nested_transaction() is None:
        session.info.pop(SETTLED_KEY, None)


@event.listens_for(Session, "after_transaction_end")
def _forget_failed_drains(session: Session, transaction: SessionTransaction) -> None:
    """The outermost transaction's end clears the queue rows its drains failed."""
    from ge_api.services.score_projection import FAILED_KEY

    if transaction.parent is None:
        session.info.pop(FAILED_KEY, None)


# Registered after `_project_scores` and `_ask_for_settled_runs`, so a pass that either
# of them asks has its listing asked in the same commit.
@event.listens_for(Session, "before_commit")
def _ask_listings(session: Session) -> None:
    """Ask the refresh of each listed benchmark this transaction asks a pass for."""
    from ge_api.services.public_benchmarks import ask_listings_on_commit

    ask_listings_on_commit(session)


@event.listens_for(Session, "before_commit")
def _notify_dispatcher(session: Session) -> None:
    """Send an asked dispatcher wake, which Postgres delivers only if this commits."""
    # A released savepoint also fires before_commit: the wake waits for the outermost.
    # Review: "a wake asked in the commit's own flush is missed" was shown invalid:
    # no flush hook asks for one.
    if session.get_nested_transaction() is None and session.info.pop(_WAKE_KEY, False):
        session.execute(select(func.pg_notify(QUEUE_CHANNEL, DISPATCHER_SUBJECT)))


@event.listens_for(Session, "after_commit")
def _log_score_drain_timings(session: Session) -> None:
    """Release savepoint measurements, logging drain commit windows on root commit."""
    from ge_api.services.score_projection import commit_drain_timings

    commit_drain_timings(session)


@event.listens_for(Session, "after_transaction_end")
def _end_score_drain_timings(session: Session, transaction: SessionTransaction) -> None:
    """Discard uncommitted drain measurements when their transaction ends."""
    from ge_api.services.score_projection import discard_drain_timings

    discard_drain_timings(session, transaction)


@event.listens_for(Session, "after_commit")
def _log_job_failures(session: Session) -> None:
    """The production job-failure alert counts these lines (infra/control-plane/dev)."""
    pending = session.info.get(_FAILED_KEY)
    if not pending:
        return
    # A released savepoint also fires after_commit: its lines join its parent's.
    nested = session.get_nested_transaction()
    if nested is not None:
        pending.setdefault(nested.parent, {}).update(pending.pop(nested, {}))
        return
    for lines in session.info.pop(_FAILED_KEY).values():
        for line in lines.values():
            logger.warning("%s", line)


@event.listens_for(Session, "after_commit")
def _start_rebuilds_after_commit(session: Session) -> None:
    """Merge a released savepoint's asks into its parent, or start on outer commit."""
    from ge_api.services.analyze_rebuild import (
        commit_rebuild_frame,
        log_rebuild_frame,
        start_rebuilds,
    )

    frame = commit_rebuild_frame(session)
    if frame is not None:
        log_rebuild_frame(frame)
        if frame.owners:
            start_rebuilds(frame.owners, frame.run_finished)


# The publication row lock is deliberately last: the score projector above can
# still issue SQL in `before_commit`, even after the publisher flushed its receipt.
@event.listens_for(Session, "before_commit")
def _fence_dataset_run_writes(session: Session) -> None:
    """Take a pending publisher's run lock after every other commit hook."""
    fence = session.info.pop(_RUN_WRITE_FENCE_KEY, None)
    if fence is None:
        return
    active = async_session(session)
    if active is None:  # pragma: no cover -- scheduled only by AsyncSession writers
        raise RuntimeError("dataset run write fence requires an AsyncSession")
    from sqlalchemy.util.concurrency import await_only

    await_only(fence(active))


@event.listens_for(Session, "after_transaction_end")
def _end_rebuild_transaction(session: Session, transaction: SessionTransaction) -> None:
    """A closed or rolled-back savepoint drops its asks; ending the root drops all."""
    from ge_api.services.analyze_rebuild import discard_rebuild_frame

    discard_rebuild_frame(session, transaction)


@event.listens_for(Session, "after_commit")
def _start_studio_loads_after_commit(session: Session) -> None:
    """Merge released savepoints' lifecycle actions, or run them after root commit."""
    from ge_api.services.studio_control import commit_load_actions

    commit_load_actions(session)


@event.listens_for(Session, "after_transaction_end")
def _end_studio_load_transaction(
    session: Session, transaction: SessionTransaction
) -> None:
    """Discard the ended transaction's uncommitted Studio lifecycle actions."""
    from ge_api.services.studio_control import discard_load_actions

    discard_load_actions(session, transaction)


@event.listens_for(Session, "after_commit")
def _start_score_drain_after_commit(session: Session) -> None:
    """Start the score drain this transaction asked for, once it has committed."""
    from ge_api.services.score_drain import DRAIN_KEY, start_score_drain

    # A released savepoint also fires after_commit: the ask waits for the outermost.
    if session.get_nested_transaction() is None and session.info.pop(DRAIN_KEY, None):
        start_score_drain()


@event.listens_for(Session, "after_rollback")
def _forget_score_drain(session: Session) -> None:
    """A rolled-back transaction queued nothing, so it asks for nothing."""
    from ge_api.services.score_drain import DRAIN_KEY

    # A rolled-back savepoint also fires after_rollback: the outer ask still stands.
    if session.get_nested_transaction() is None:
        session.info.pop(DRAIN_KEY, None)


@event.listens_for(Session, "after_commit")
def _start_gateway_cleanup_after_commit(session: Session) -> None:
    """Ask for the gateway cleanup this transaction asked for, once it has committed."""
    from ge_api.services.gateway_cleanup import (
        CLEANUP_KEY,
        DISCARD_KEY,
        start_gateway_cleanup,
    )

    # A released savepoint also fires after_commit: the ask waits for the outermost.
    if session.get_nested_transaction() is None:
        discarded = session.info.pop(DISCARD_KEY, ())
        if session.info.pop(CLEANUP_KEY, None) or discarded:
            start_gateway_cleanup(discarded)


@event.listens_for(Session, "after_rollback")
def _forget_gateway_cleanup(session: Session) -> None:
    """A rolled-back transaction left nothing to clean, so it asks for nothing."""
    from ge_api.services.gateway_cleanup import CLEANUP_KEY, DISCARD_KEY

    # A rolled-back savepoint also fires after_rollback: the outer ask still stands.
    # Review (a savepoint's refs outlive its rollback) does not hold: the cleanup keeps
    # a ref that a row still names.
    if session.get_nested_transaction() is None:
        session.info.pop(CLEANUP_KEY, None)
        session.info.pop(DISCARD_KEY, None)


@event.listens_for(Session, "after_commit")
def _start_round_registry_after_commit(session: Session) -> None:
    """Ask for the registry pass this transaction's marks need, once committed."""
    from ge_api.services.round_registry_ask import REGISTRY_KEY, start_round_registry

    # A released savepoint also fires after_commit: the ask waits for the outermost.
    if session.get_nested_transaction() is None and session.info.pop(
        REGISTRY_KEY, None
    ):
        start_round_registry()


@event.listens_for(Session, "after_soft_rollback")
def _forget_round_registry(session: Session, previous: SessionTransaction) -> None:
    """A rolled-back savepoint drops its asks and those of savepoints inside it; the
    outermost rollback drops all."""
    from ge_api.services.round_registry_ask import forget_rolled_back

    forget_rolled_back(session, previous)


@event.listens_for(Session, "after_commit")
def _start_rechecks_after_commit(session: Session) -> None:
    """Start the replacement rechecks this transaction asked for, once committed."""
    from ge_api.services.replacement_recheck import RECHECK_KEY, start_rechecks

    # A released savepoint also fires after_commit: the ask waits for the outermost.
    if session.get_nested_transaction() is None and (
        asked := session.info.pop(RECHECK_KEY, None)
    ):
        start_rechecks(asked)


@event.listens_for(Session, "after_rollback")
def _forget_rechecks(session: Session) -> None:
    """A rolled-back transaction wrote nothing to recheck, so it asks for nothing."""
    from ge_api.services.replacement_recheck import RECHECK_KEY

    # Review finding shown invalid: a rolled-back savepoint keeps its ask, which runs
    # after the outer commit, but each recheck returns when its source holds no stored
    # failure, so a stale ask writes nothing and the outer asks must stand.
    if session.get_nested_transaction() is None:
        session.info.pop(RECHECK_KEY, None)


@event.listens_for(Session, "after_commit")
def _note_moments_after_commit(session: Session) -> None:
    """Ask for the account moments this transaction reached, once it has committed."""
    from ge_api.services.account_moments import MOMENTS_KEY, note_moment

    # A released savepoint also fires after_commit: the ask waits for the outermost.
    if session.get_nested_transaction() is None:
        for user_id, moment in session.info.pop(MOMENTS_KEY, ()):
            note_moment(user_id, moment)


@event.listens_for(Session, "after_rollback")
def _forget_moments(session: Session) -> None:
    """A rolled-back transaction reached no moment, so it asks for none."""
    from ge_api.services.account_moments import MOMENTS_KEY

    # A rolled-back savepoint also fires after_rollback: the outer ask still stands.
    if session.get_nested_transaction() is None:
        session.info.pop(MOMENTS_KEY, None)


#: Where a pooled connection keeps its server backend's pid and start time.
_BACKEND_KEY = "ge_backend"
_ends: set[asyncio.Task[None]] = set()


def _note_backend(dbapi_connection: Any, record: Any) -> None:
    """Record a new connection's backend pid and start, for `_end_dropped_backends`, and
    turn its JIT off: compiling a large read took longer than running it."""
    row = dbapi_connection.run_async(
        lambda conn: conn.fetchrow(
            "select pid, backend_start, set_config('jit', 'off', false)"
            " from pg_stat_activity where pid = pg_backend_pid()"
        )
    )
    record.info[_BACKEND_KEY] = (row["pid"], row["backend_start"])


def _end_dropped_backends(engine: AsyncEngine) -> Callable[..., None]:
    """Listen for `invalidate` and end the backend of each connection the pool drops."""

    def listener(
        dbapi_connection: Any, record: Any, _exc: BaseException | None
    ) -> None:
        """Drop our end and schedule the backend's, if `connect` recorded one."""
        backend = record.info.get(_BACKEND_KEY)
        if backend is None:
            return
        # The pool's close would wait, without a limit, for an answer to its cancel that
        # a backend ended here never sends, so our end is dropped first.
        dbapi_connection.driver_connection.terminate()
        # Review finding (PR 1243, no running loop) stands as designed: for this async
        # engine SQLAlchemy fires `invalidate` only from code inside the loop (explicit
        # invalidate, pre-ping, a statement error, a failed checkin reset); garbage
        # collection terminates a connection without it, so the loop is always running.
        task = asyncio.get_running_loop().create_task(_end_backend(engine, *backend))
        _ends.add(task)
        task.add_done_callback(_ends.discard)

    return listener


async def _end_backend(engine: AsyncEngine, pid: int, started: datetime) -> None:
    """Terminate the backend a dropped connection held, whatever locks it kept.

    asyncpg cannot cancel through the Cloud SQL connector (okf/runbooks/main-vm.md)."""
    try:
        async with engine.connect() as conn:
            ended = await conn.scalar(
                text(
                    "select pg_terminate_backend(pid) from pg_stat_activity"
                    " where pid = :pid and backend_start = :started"
                ),
                {"pid": pid, "started": started},
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 -- the server's idle-transaction timeout is the backstop
        logger.warning("ending backend %s failed: %s: %s", pid, type(exc).__name__, exc)
        return
    if ended:
        logger.warning("ended the backend of a dropped database connection pid=%s", pid)


def get_engine(settings: ApiSettings | None = None) -> AsyncEngine:
    """The process's engine; a `cloud_sql_instance` makes it open Cloud SQL itself."""
    global _engine, _cloud_sql
    if _engine is None:
        resolved = settings or get_api_settings()
        url = resolved.required_database_url()
        extra: dict[str, Any] = {}
        if resolved.cloud_sql_instance:
            _cloud_sql = CloudSqlCreator(
                resolved.cloud_sql_instance,
                url,
                resolved.cloud_sql_impersonate,
                resolved.cloud_sql_ip_type,
            )
            extra["async_creator"] = _cloud_sql
        _engine = create_async_engine(
            url,
            poolclass=TimedAsyncAdaptedQueuePool,
            echo=resolved.database_echo,
            pool_size=resolved.database_pool_size,
            max_overflow=resolved.database_max_overflow,
            pool_timeout=POOL_WAIT_SECONDS,
            # Recycle before Postgres's own idle timeout can close a pooled
            # connection under us; a stale connection surfaces as a random
            # request failure minutes after the last deploy.
            pool_pre_ping=True,
            **extra,
        )
        event.listen(_engine.sync_engine, "connect", _note_backend)
        event.listen(_engine.sync_engine, "invalidate", _end_dropped_backends(_engine))
    return _engine


#: Whether a session flushes before a query. The test suite's session reads this too,
#: so a route meets the same session in a test as on the site.
SESSION_AUTOFLUSH: Final = False


def get_sessionmaker(
    settings: ApiSettings | None = None,
) -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            get_engine(settings), expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
        )
    return _sessionmaker


async def dispose_engine() -> None:
    """Close the pool. Called on shutdown and between tests."""
    global _engine, _sessionmaker, _cloud_sql
    engine, creator = _engine, _cloud_sql
    _engine = None
    _sessionmaker = None
    _cloud_sql = None
    try:
        try:
            loop = asyncio.get_running_loop()
            ends = [task for task in _ends if task.get_loop() is loop]
            # Review note: a cancelled dispose cancels these ends with the gather.
            # Shielding them would keep `_end_backend` on this engine after the
            # finally below closes it. STA-462 ruling 2 (2026-12-07) keeps this.
            await asyncio.gather(*ends, return_exceptions=True)
        finally:
            if engine is not None:
                await engine.dispose()
    finally:
        if creator is not None:
            await creator.close()


@asynccontextmanager
async def session_scope(
    settings: ApiSettings | None = None,
) -> AsyncIterator[AsyncSession]:
    """A session with commit-on-success, rollback-on-error.

    For the worker and scripts. Request handlers get a session through
    `ge_api.deps.get_session`, which is the same contract with FastAPI's
    dependency lifecycle around it.
    """
    async with get_sessionmaker(settings)() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
