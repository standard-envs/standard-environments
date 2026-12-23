"""Asking for the gateway cleanup: a transaction that leaves a key, login entry, log
context or secret to clean commits first, and one workflow cleans them, pass by pass."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from functools import partial
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.background import retry_beside, run_beside
from ge_api.db.tables import PluginRunGatewayRoute
from ge_api.services.gateway_cleanup_predicates import open_refinement_route
from ge_core.ports.gateway_cleanup import CleanupVersion
from ge_core.ports.secrets import SecretStore

logger = logging.getLogger(__name__)

#: The session.info key a transaction sets to ask for the cleanup once it commits.
CLEANUP_KEY = "ge_gateway_cleanup"
#: The session.info key listing the secret refs a transaction gives up.
DISCARD_KEY = "ge_discarded_secrets"
#: The start pass's name in logs, and in the key of each ask's retry.
START_PASS = "gateway cleanup start pass"
#: Asks for a pass, which also takes the targets it is given.
Starter = Callable[[Sequence[CleanupVersion]], Awaitable[None]]
_starter: Starter | None = None


def set_gateway_cleanup_starter(starter: Starter | None) -> None:
    """Name how this process asks for cleanup; with none its commits ask for nothing."""
    global _starter
    _starter = starter


def request_gateway_cleanup(session: AsyncSession) -> None:
    """Ask for the cleanup once this session's outermost commit succeeds."""
    session.sync_session.info[CLEANUP_KEY] = True


async def end_refinement_routes(
    session: AsyncSession, *which: sa.ColumnElement[bool]
) -> None:
    """End the refinement jobs' keys that *which* selects; the cleanup revokes them."""
    ended = await session.execute(
        sa.update(PluginRunGatewayRoute)
        .where(open_refinement_route(), *which)
        .values(ended_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )
    if cast(sa.CursorResult[Any], ended).rowcount:
        request_gateway_cleanup(session)


def discard_secret(session: AsyncSession, ref: str) -> None:
    """Have the cleanup delete *ref* once this session's outermost commit succeeds,
    unless a row still names it."""
    session.sync_session.info.setdefault(DISCARD_KEY, []).append(ref)


async def destroy_secret(store: SecretStore, ref: str) -> None:
    """Delete a secret whose row gave it up; the cleanup retries a refused delete."""
    try:
        await store.delete(ref)
    except Exception:
        logger.exception("secret cleanup pending for %s", ref)
        start_gateway_cleanup([ref])


def start_gateway_cleanup(discarded: Iterable[str] = ()) -> None:
    """Ask in the background, naming the secret refs given up; a failed ask is logged,
    never raised, and its retry asks again."""
    starter = _starter
    versions = tuple(CleanupVersion("secret", ref) for ref in discarded)
    # Review (no starter loses the ask) does not hold: the API and every worker scope
    # name one at start; a CLI with none leaves it to the workers' start and reconcile.
    if starter is not None:
        run_beside(partial(_start, starter, versions), "gateway cleanup ask")


async def _start(starter: Starter, versions: tuple[CleanupVersion, ...]) -> bool:
    """Ask once, True when it went out; a failure is logged and arms the retry."""
    try:
        await starter(versions)
    except Exception as exc:  # noqa: BLE001 -- the work stays for the retry
        logger.warning("gateway cleanup ask failed: %s: %s", type(exc).__name__, exc)
        # Review (a failed ask in the retry re-arms it) does not hold: `_retry` clears
        # that ask before each attempt, and `_ask_once` raising is the attempt's own
        # failure, which doubles the wait and is logged as in `score_drain._start`.
        # One retry per set of targets: a shared one would drop the second ask's.
        retry_beside(partial(_ask_once, versions), START_PASS, (START_PASS, versions))
        return False
    return True


async def _ask_once(versions: tuple[CleanupVersion, ...]) -> None:
    """Ask for one pass; a failed ask raises, so the retry waits twice as long."""
    starter = _starter
    if starter is not None and not await _start(starter, versions):
        raise RuntimeError("gateway cleanup ask failed")


def ask_cleanup_beside(*versions: CleanupVersion) -> None:
    """Ask once in the background as this process starts, for a commit whose process
    died before its ask went out; a failed ask is retried."""
    run_beside(partial(_ask_once, versions), START_PASS)


__all__ = [
    "CLEANUP_KEY",
    "DISCARD_KEY",
    "START_PASS",
    "ask_cleanup_beside",
    "destroy_secret",
    "discard_secret",
    "end_refinement_routes",
    "request_gateway_cleanup",
    "set_gateway_cleanup_starter",
    "start_gateway_cleanup",
]
