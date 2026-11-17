"""The one rule for a run or session that lost its access: a write applies it to the
rows it touched, a starting worker to all; the look it sets commits with the write."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import Analysis, AnalysisRolePick, UserCredential
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.plugin_runs import extra_role_payers, parties_active
from ge_api.services.task_qa import session_revoked

#: The start pass that looks at what lost its access with no write to say so, in logs
#: and as the key of its one retry, in the API and in the worker.
LOST_ACCESS_PASS = "lost access start pass"


@dataclass(frozen=True)
class Scope:
    """What a write changed: only rows touching these are checked. `expired` adds the
    sessions whose credential's `expires_at` has passed, a time and no write."""

    # A plugin run reads only its accounts, so only `users` reaches one; a credential
    # revoke cancels its own runs, so `credentials` reaches only sessions.
    users: frozenset[str] = frozenset()
    credentials: frozenset[UUID] = frozenset()
    plugins: frozenset[str] = frozenset()
    expired: bool = False


async def mark_lost_access(
    session: AsyncSession, *, deployment: str | None = None, scope: Scope | None = None
) -> tuple[list[UUID], list[UUID]]:
    """Set `look_at` on the launched runs and live sessions that lost access, within
    *scope* and *deployment* (all with none); returns run ids, then session ids."""
    # Each write names what it touched, since the rule needs the account, credential or
    # plugin that changed; a write nobody marked is found by a starting worker's pass.
    runs = await _lost_runs(session, deployment, scope)
    conversations = await _lost_sessions(session, deployment, scope)
    for model, key, ids in (
        (Analysis, Analysis.analysis_id, runs),
        (TaskQaSession, TaskQaSession.session_id, conversations),
    ):
        if ids:
            await session.execute(
                sa.update(model).where(key.in_(ids)).values(look_at=sa.func.now())
            )
    # The caller commits; the commit asks for a dispatcher pass, which sends a nudge a
    # lost process never did.
    if runs or conversations:
        wake_dispatcher_on_commit(session.sync_session)
    return runs, conversations


async def mark_lost_access_at_start(sessions: async_sessionmaker[AsyncSession]) -> None:
    """The start pass for a write whose mark a dead process lost: look at every run and
    session that lost access, in every deployment."""
    async with sessions() as session:
        await mark_lost_access(session)
        await session.commit()


async def _lost_runs(
    session: AsyncSession, deployment: str | None, scope: Scope | None
) -> list[UUID]:
    """Launched plugin runs with an account that no longer resolves as a principal."""
    # A row already carrying a look is marked again: the dispatcher may have read the
    # old look and clears it only while it is unchanged.
    where: list[sa.ColumnElement[bool]] = [
        Analysis.status == AnalysisStatus.QUEUED,
        Analysis.execution.is_not(None),
    ]
    if deployment is not None:
        where.append(Analysis.deployment == deployment)
    if scope is not None:
        if not scope.users:
            return []
        where.append(
            sa.or_(
                Analysis.submitted_by.in_(scope.users),
                UserCredential.user_id.in_(scope.users),
                Analysis.analysis_id.in_(_payers_among(scope.users)),
            )
        )
    # Review note: one access check per candidate row, and *scope* limits the rows to
    # those touching the write's subject. Production has held 86 plugin runs and 15 Task
    # QA sessions ever (read 2026-10-30), so batching saves nothing.
    launched = await session.execute(
        sa.select(Analysis.analysis_id, Analysis.submitted_by, UserCredential.user_id)
        .outerjoin(
            UserCredential, UserCredential.credential_id == Analysis.credential_id
        )
        .where(*where)
    )
    return [
        row.analysis_id
        for row in launched.all()
        if not await parties_active(
            session,
            row.submitted_by,
            row.user_id,
            *await extra_role_payers(session, row.analysis_id),
        )
    ]


def _payers_among(users: frozenset[str]) -> sa.Select[tuple[UUID]]:
    """The runs a later role of which is paid with a credential of one of *users*."""
    payer = aliased(UserCredential)
    return (
        sa.select(AnalysisRolePick.analysis_id)
        .join(payer, payer.credential_id == AnalysisRolePick.credential_id)
        .where(payer.user_id.in_(users))
    )


async def _lost_sessions(
    session: AsyncSession, deployment: str | None, scope: Scope | None
) -> list[UUID]:
    """Live Task QA sessions their owner, credential or plugin no longer allow."""
    where: list[sa.ColumnElement[bool]] = [
        TaskQaSession.status.in_(("starting", "running")),
        TaskQaSession.execution.is_not(None),
    ]
    if deployment is not None:
        where.append(TaskQaSession.deployment == deployment)
    if scope is not None:
        touches = [
            *((TaskQaSession.owner_id.in_(scope.users),) if scope.users else ()),
            *((UserCredential.user_id.in_(scope.users),) if scope.users else ()),
            *(
                (TaskQaSession.credential_id.in_(scope.credentials),)
                if scope.credentials
                else ()
            ),
            *((TaskQaSession.plugin.in_(scope.plugins),) if scope.plugins else ()),
            *((UserCredential.expires_at <= sa.func.now(),) if scope.expired else ()),
        ]
        if not touches:
            return []
        where.append(sa.or_(*touches))
    # One check per candidate row, as `_lost_runs` explains in its review note.
    live = await session.scalars(
        sa.select(TaskQaSession)
        .outerjoin(
            UserCredential, UserCredential.credential_id == TaskQaSession.credential_id
        )
        .where(*where)
    )
    return [row.session_id for row in live.all() if await session_revoked(session, row)]
