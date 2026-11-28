"""`look_at` marks for the live plugin runs and Task QA chats that lose access."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import current_deployment
from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import Analysis, AnalysisRolePick, UserCredential
from ge_api.db.tables.task_qa import TaskQaSession

UserIds = Collection[str] | sa.Select[tuple[str]]


def live_runs() -> tuple[sa.ColumnElement[bool], ...]:
    """This stack's launched plugin runs, whose workflows poll access. Only its
    dispatcher is signalled, and its sweep skips a row that already has a look."""
    return (
        Analysis.deployment == current_deployment(),
        Analysis.status == AnalysisStatus.QUEUED,
        Analysis.execution.is_not(None),
    )


def live_chats() -> tuple[sa.ColumnElement[bool], ...]:
    """This stack's started Task QA chats, which their workflows poll the same way."""
    return (
        TaskQaSession.deployment == current_deployment(),
        TaskQaSession.status.in_(("starting", "running")),
        TaskQaSession.execution.is_not(None),
    )


def _credentials_of(user_ids: UserIds) -> sa.Select[tuple[Any]]:
    """The credentials *user_ids* own, which a run or chat they pay for spends."""
    return sa.select(UserCredential.credential_id).where(
        UserCredential.user_id.in_(user_ids)
    )


def runs_spending(
    credential_ids: Collection[UUID] | sa.Select[tuple[Any]],
) -> sa.ColumnElement[bool]:
    """Runs spending any of *credential_ids*, directly or through a later role."""
    later_roles = sa.select(AnalysisRolePick.analysis_id).where(
        AnalysisRolePick.credential_id.in_(credential_ids)
    )
    return sa.or_(
        Analysis.credential_id.in_(credential_ids),
        Analysis.analysis_id.in_(later_roles),
    )


def run_parties(user_ids: UserIds) -> sa.ColumnElement[bool]:
    """Runs *user_ids* submitted, or pay for through the credential of any role."""
    return sa.or_(
        Analysis.submitted_by.in_(user_ids),
        runs_spending(_credentials_of(user_ids)),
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
) -> bool:
    """Set `look_at` on live runs and chats matching *runs* and *chats*, in the caller's
    transaction, with a dispatcher pass on commit; True when any row was marked."""
    # Review finding shown invalid: no lock timeout, as only short transactions lock a
    # chat row and a bound would be a cap with no incident.
    marked = 0
    for model, live, match in (
        (Analysis, live_runs(), runs),
        (TaskQaSession, live_chats(), chats),
    ):
        if match is not None:
            result = await session.execute(
                sa.update(model).where(*live, match).values(look_at=sa.func.now())
            )
            marked += cast(CursorResult[Any], result).rowcount
    if marked:
        wake_dispatcher_on_commit(session.sync_session)
    return bool(marked)
