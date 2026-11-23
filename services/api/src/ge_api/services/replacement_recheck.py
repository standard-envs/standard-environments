"""Rechecks a replacement against its source's failure after the commit that may have
missed it (#2534); okf/architectures/run-outcome-classification.md says why."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Awaitable, Callable, Hashable
from functools import partial

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ge_api.db.background import run_beside
from ge_api.db.session import SESSION_AUTOFLUSH

logger = logging.getLogger(__name__)

#: The session.info key holding the rechecks a transaction asks for once it commits.
RECHECK_KEY = "ge_replacement_rechecks"
Recheck = Callable[[AsyncSession], Awaitable[None]]


class _Queue(list[Recheck]):
    """The asks a transaction holds, with the key of each that has one."""

    def __init__(self) -> None:
        """Start with no asks."""
        super().__init__()
        self.keys: set[Hashable] = set()


def _ask_key(recheck: Recheck) -> Hashable | None:
    """The function and arguments that make two asks one, or None if unhashable."""
    if not isinstance(recheck, partial):
        return None
    key = (recheck.func, recheck.args, tuple(sorted(recheck.keywords.items())))
    try:
        hash(key)
    except TypeError:
        return None
    return key


def ask_recheck(session: AsyncSession, recheck: Recheck) -> None:
    """Ask for *recheck* once this session's outermost commit succeeds, unless an equal
    ask is queued; it runs in a new session, so it reads what others committed."""
    # Review finding shown invalid: every session here comes from a bound sessionmaker
    # or connection, and nothing sets `binds=` or overrides `get_bind`, so bind is set.
    bind = session.bind
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine
    queue = session.sync_session.info.setdefault(RECHECK_KEY, (engine, _Queue()))[1]
    key = _ask_key(recheck)
    if key is not None:
        if key in queue.keys:
            return
        queue.keys.add(key)
    queue.append(recheck)


def start_rechecks(asked: tuple[AsyncEngine, list[Recheck]]) -> None:
    """Run the asked rechecks in the background; a failure is logged, never raised."""
    engine, rechecks = asked
    # Review finding shown invalid: the stored-failures rerun repairs a lost ask, as
    # the OKF note says; an outbox adds a table, a migration and a reader to recover
    # it, for a loss window of one gap between a commit and its recheck.
    run_beside(partial(_run, engine, rechecks), "replacement source recheck")


async def _run(engine: AsyncEngine, rechecks: list[Recheck]) -> None:
    """Run each recheck in its own committed session, then the ones it asked for, all in
    this task so a drain waits for the chain; one failing leaves the rest."""
    queue = deque(rechecks)
    while queue:
        recheck = queue.popleft()
        # Review finding shown invalid: like every `run_beside` start, a failed recheck
        # is logged and never raised, so a command's exit status stays its own work's;
        # rerunning `--include-stored-failures` repairs the replacement.
        try:
            async with AsyncSession(
                engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
            ) as session:
                await recheck(session)
                asked = session.sync_session.info.pop(RECHECK_KEY, None)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 -- the stored-failures rerun repairs it
            # A database error repeats the values bound to its statement, so only its
            # class is logged.
            name = getattr(getattr(recheck, "func", recheck), "__name__", "recheck")
            logger.warning("post-commit %s failed: %s", name, type(exc).__name__)
            continue
        if asked:
            queue.extend(asked[1])
