"""`look_at` marks for the live plugin runs and Task QA chats that lose access."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import Analysis, AnalysisRolePick, UserCredential
from ge_api.db.tables.task_qa import TaskQaSession

#: A launched plugin run: the rows whose workflow polls access while its execution runs.
LIVE_RUNS = (Analysis.status == AnalysisStatus.QUEUED, Analysis.execution.is_not(None))
#: A started Task QA chat with an execution, which its workflow polls the same way.
LIVE_CHATS = (
    TaskQaSession.status.in_(("starting", "running")),
    TaskQaSession.execution.is_not(None),
)

UserIds = Collection[str] | sa.Select[tuple[str]]


def _credentials_of(user_ids: UserIds) -> sa.Select[tuple[Any]]:
    """The credentials *user_ids* own, which a run or chat they pay for spends."""
    return sa.select(UserCredential.credential_id).where(
        UserCredential.user_id.in_(user_ids)
    )


def run_parties(user_ids: UserIds) -> sa.ColumnElement[bool]:
    """Runs *user_ids* submitted, or pay for through the credential of any role."""
    paid = _credentials_of(user_ids)
    later_roles = sa.select(AnalysisRolePick.analysis_id).where(
        AnalysisRolePick.credential_id.in_(paid)
    )
    return sa.or_(
        Analysis.submitted_by.in_(user_ids),
        Analysis.credential_id.in_(paid),
        Analysis.analysis_id.in_(later_roles),
    )


def chat_parties(user_ids: UserIds) -> sa.ColumnElement[bool]:
    """Chats *user_ids* own or pay for."""
    return sa.or_(
        TaskQaSession.owner_id.in_(user_ids),
        TaskQaSession.credential_id.in_(_credentials_of(user_ids)),
    )


async def mark_access_looks(
    session: AsyncSession,
    *,
    runs: sa.ColumnElement[bool] | None = None,
    chats: sa.ColumnElement[bool] | None = None,
) -> None:
    """Set `look_at` on the live runs and chats matching *runs* and *chats*, in the
    caller's transaction, and ask for a dispatcher pass when it commits."""
    # Review findings shown invalid: no lock timeout, as only short transactions lock a
    # chat row and a bound would be a cap with no incident; no deployment filter, as the
    # loss is global and each stack's dispatcher takes its own rows.
    marked = 0
    for model, live, match in (
        (Analysis, LIVE_RUNS, runs),
        (TaskQaSession, LIVE_CHATS, chats),
    ):
        if match is not None:
            result = await session.execute(
                sa.update(model).where(*live, match).values(look_at=sa.func.now())
            )
            marked += cast(CursorResult[Any], result).rowcount
    if marked:
        wake_dispatcher_on_commit(session.sync_session)
