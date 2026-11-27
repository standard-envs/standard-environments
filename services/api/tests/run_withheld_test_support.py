"""Shared setup for run-withholding and preference-withholding tests."""

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from test_run_audience_keys import VIEWERS

from ge_api.db.tables import RunListAsk, ScoreRefreshQueue, User
from ge_api.services import run_list_rows as stored
from ge_api.services.run_visibility import (
    viewer_run_extras,
    viewer_run_keys,
    withheld_runs,
)
from ge_api.services.score_projection import drain_queued
from ge_api.services.sync_reads import (
    RunListSelection,
    SyncAuthorizationRequest,
    authorize,
)
from ge_api.testing import worker_sessions

NON_OWNER = VIEWERS["grant-less account"]
#: `_graded_trial` submits as the benchmark owner.
SUBMITTER = VIEWERS["benchmark owner"]
#: `_corpus` shares its benchmark with this reader.
GRANTEE = VIEWERS["benchmark grantee"]
OPERATOR = VIEWERS["operator"]


async def _answer_asks(session) -> None:
    """The consumer's pass after a worker commit: queued grades first, then each ask."""
    # That commit leaves its queued rows under its own xid, never the consumer's, so a
    # consumer commit projects none of them inline (`xact_id` 0, as other tests seed).
    await session.execute(
        sa.update(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.xact_id == sa.func.txid_current_if_assigned())
        .values(xact_id=0)
    )
    await drain_queued(worker_sessions(session))
    await stored.drain_run_asks(worker_sessions(session))


async def _asked(session) -> set[UUID]:
    """The runs with an outstanding ask."""
    return set(await session.scalars(sa.select(RunListAsk.job_id)))


async def _withheld(
    session, principal, live: Sequence[UUID] | None = None
) -> set[UUID]:
    """The runs `withheld_runs` names for *principal*, its keys and *live*, by default
    the live shares `viewer_run_extras` names, as the authorize answer passes them."""
    keys = await viewer_run_keys(session, principal)
    if live is None:
        live = await viewer_run_extras(session, principal)
    return set(await session.scalars(withheld_runs(principal, keys, live)))


async def _floors(session, principal) -> dict[str, int]:
    """The release floors (`run_floors`) the authorize answer for a runs ask gives
    *principal*: each run's id and the epoch milliseconds its replica row must reach."""
    if await session.get(User, principal.user_id) is None:
        session.add(User(user_id=principal.user_id, role=principal.role))
        await session.flush()
    answer = await authorize(
        session,
        principal.user_id,
        SyncAuthorizationRequest(run_lists=[RunListSelection()]),
    )
    assert answer is not None
    return {floor["id"]: floor["at"] for floor in answer["run_floors"]}
