"""Who may see a task, as one predicate (D17, SPEC 7.1, R1).

**The rule is a SQL expression, not a route guard.** `visible_to()` returns a
`ColumnElement[bool]` that composes into the `WHERE` of any query returning
tasks, which is what makes a forgotten filter fail safe: a read path that omits
it is visible in review as a missing argument, and a read path that applies it
to the page but not to the `count()` produces a total that disagrees with the
rows -- a loud bug rather than a silent leak. Filtering in Python after the
fetch would produce the opposite failure: pagination would count rows the
caller cannot see and skip over them at the offset.

**Two axes, ANDed (R1).** `state` says how far through review a task is;
`visibility` says who its author opened it to. The rule this replaces derived
one from the other -- `state == accepted` *meant* world-readable -- so a
contributor published by being reviewed rather than by choosing to. The two are
now independent, with one deliberate junction: `listed` additionally requires
`state = accepted`, because a marketplace listing genuinely is a review
outcome.

**`benchmark` is public regardless of state (R25).** The imported corpus never
travels the contributor review pipeline, so gating it on `accepted` would hide
the entire task explorer behind 480 review transitions that are not going to
happen. It is public because it was curated, and being openable and forkable is
the point of it (SPEC 8.4a, 8.5).

**Admins bypass; `can_review` does not.** Reviewing is not browsing. A reviewer
reaches a task through `get_submission`, which is gated on the submission, and
granting visibility to the capability instead would quietly make every
reviewer's `list_tasks` a view of the whole estate.

The narrow "these three values are not a user's write" invariant lives in the
database (`TASK_VISIBILITY_TRIGGER`), not here, for the reason
`LISTING_PROVENANCE_TRIGGER` gives: it is a rule about what may exist in the
table. `assert_user_settable` restates it at the edge only so the caller gets a
422 with a sentence in it instead of a raised `IntegrityError`.
"""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ge_api.db.tables import Task, TaskShare, Trial
from ge_api.services.task_share_invalidation import (
    publish_task_share_invalidation,
)
from ge_api.services.trial_stream_auth_cache import (
    invalidate_trial_stream_authorization,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import NOT_USER_SETTABLE, SHARE_SCOPED, TaskVisibility
from ge_core.ports.identity import Principal


class VisibilityForbidden(PermissionError):
    """A visibility value the caller may not set, or a task they may not share.

    Carries the offending value and the legal alternatives, because a
    contributor reads this message and "forbidden" with no alternatives is a
    support ticket.
    """


_TRIAL_STREAM_INVALIDATION_PENDING = "trial_stream_invalidation_pending"


@event.listens_for(Session, "after_commit")
def _invalidate_trial_stream_authorization_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    for key in session.info.pop(_TRIAL_STREAM_INVALIDATION_PENDING, set()):
        invalidate_trial_stream_authorization(key)


@event.listens_for(Session, "after_rollback")
def _discard_trial_stream_authorization_after_rollback(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_TRIAL_STREAM_INVALIDATION_PENDING, None)


def _invalidate_trial_stream_authorization_for_write(
    session: AsyncSession, *, task_id: UUID, user_id: str
) -> None:
    key = (user_id, task_id)
    invalidate_trial_stream_authorization(key)
    pending = session.sync_session.info.setdefault(
        _TRIAL_STREAM_INVALIDATION_PENDING, set()
    )
    pending.add(key)


def visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """The `WHERE` clause that decides what *principal* may read.

    Four disjuncts, in the order a reader should think about them:

    1. **Your own work**, at any state and any visibility. A contributor never
       loses sight of a draft they wrote.
    2. **`benchmark`** -- the curated corpus, public by construction (R25).
    3. **`listed`** -- published to the catalog, and therefore also accepted.
    4. **Shared with you**, for the three share-scoped values, via a real
       `EXISTS` rather than a join: a join would multiply rows when a task has
       several shares and quietly break `count()`.
    """
    if principal.is_admin:
        # Stated once, here, rather than as a fourth branch at every call site.
        # An admin who cannot see an unreviewed task cannot moderate one.
        return sa.true()

    own = Task.contributor_id == principal.user_id
    curated = Task.visibility == TaskVisibility.BENCHMARK
    published = sa.and_(
        Task.visibility == TaskVisibility.LISTED,
        Task.state == ReviewState.ACCEPTED,
    )
    shared = sa.and_(
        Task.visibility.in_(sorted(SHARE_SCOPED)),
        sa.exists().where(
            sa.and_(
                TaskShare.task_id == Task.task_id,
                TaskShare.user_id == principal.user_id,
            )
        ),
    )
    return sa.or_(own, curated, published, shared)


def trial_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """The `WHERE` clause that decides which trials *principal* may read.

    Two disjuncts:

    1. **Trials you submitted**, always. This was the whole rule until now, and
       `routers/trials.py` said so in a standing comment: "Cached public trials
       for the task explorer (SPEC 8.5) will need a broader rule; the narrow one
       is the safe default to start from."
    2. **Trials of a `benchmark` task.** The curated corpus is public by
       construction (R25), and a benchmark whose runs nobody may see cannot be
       ranked, compared, or trusted -- "how often has this been run and how did
       it score" is the question the task explorer exists to answer.

    An `EXISTS` on `tasks` rather than a join, for the reason the share clause
    above gives: a join that matched more than once would multiply rows and
    quietly break `count()`. `Trial.task_id` is nullable -- a trial can run a
    bundle we never indexed -- and `EXISTS` handles that correctly by matching
    nothing, which is the safe direction.

    **This widens who may read a trial, not what a trial says.** A trial the
    caller did not submit is projected through
    `services.trial_projection.trial_read`, which nulls the fields named in
    `REDACTED_FIELDS` -- `trial_uri` and `submitted_by` -- and sets
    `redacted`. `harbor_payload` is withheld separately, by `get_trial`
    declining to attach it when `redacted` is set, because it is a field of
    `TrialDetail` rather than of the `TrialRead` the projection returns.

    Two mechanisms rather than one, and the split is worth knowing: the
    projection covers every route returning a trial, while the payload guard
    covers only the detail route that has a payload to return. `trial_uri`
    carries the operator's absolute filesystem path and `harbor_payload`
    embeds it alongside the full run configuration; neither is part of what
    makes a benchmark result meaningful.
    """
    if principal.is_admin:
        return sa.true()
    own = Trial.submitted_by == principal.user_id
    return sa.or_(own, public_task_trial_clause())


def public_task_trial_clause() -> sa.ColumnElement[bool]:
    """THE public-task set (benchmark, or listed+accepted) for Trial rows;
    shared so trials/traces/runs cannot drift apart again (PR 102)."""
    return sa.exists().where(
        sa.and_(
            Task.task_id == Trial.task_id,
            sa.or_(
                Task.visibility == TaskVisibility.BENCHMARK,
                sa.and_(
                    Task.visibility == TaskVisibility.LISTED,
                    Task.state == ReviewState.ACCEPTED,
                ),
            ),
        )
    )


async def may_edit(session: AsyncSession, task: Task, principal: Principal) -> bool:
    """Whether *principal* may write to *task*.

    Separate from `visible_to` because editability is a per-share fact and
    cannot be expressed as a column predicate over `tasks` alone -- and because
    the two questions have different answers for the same row: a `shared` user
    reads and cannot write.

    Authoring uses this predicate for both the immutable workspace projection
    and every base-backed draft operation, so a share downgrade or revocation
    changes read/write capability without copying authorization state into the
    draft row.
    """
    if principal.is_admin or task.contributor_id == principal.user_id:
        return True
    if task.visibility is not TaskVisibility.COLLABORATIVE:
        # `shared` grants reading only. `can_edit` on a share row under any
        # other visibility is dormant, not effective -- the ladder rung and the
        # grant must agree, so downgrading the task revokes every write without
        # touching a share row.
        return False
    can_edit = await session.scalar(
        sa.select(TaskShare.can_edit).where(
            TaskShare.task_id == task.task_id,
            TaskShare.user_id == principal.user_id,
        )
    )
    return bool(can_edit)


async def _locked_task(session: AsyncSession, task: Task) -> Task:
    locked = await session.scalar(
        sa.select(Task)
        .where(Task.task_id == task.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise RuntimeError(f"task {task.task_id} disappeared during visibility update")
    return locked


def assert_user_settable(value: TaskVisibility) -> None:
    """Refuse the three values that record something other than a preference.

    `benchmark`, `listed`, and `rfq_submitted` are outcomes -- of curation, of
    an accepted review, of an RFQ submission -- so accepting one from a request
    body would let any contributor publish to the catalog with a PATCH. The
    database refuses the same write; this exists so the caller sees a sentence
    rather than a constraint violation.
    """
    if value in NOT_USER_SETTABLE:
        legal = sorted(v.value for v in TaskVisibility if v not in NOT_USER_SETTABLE)
        raise VisibilityForbidden(
            f"{value.value!r} is not a value a user may set: it records an "
            f"outcome (curation, an accepted review, or an RFQ submission) "
            f"rather than a preference. Settable values are {legal}."
        )


async def set_visibility(
    session: AsyncSession,
    task: Task,
    principal: Principal,
    visibility: TaskVisibility,
) -> Task:
    """Move a task along the ladder. The author's decision, or an admin's.

    Not a collaborator's, even one holding `can_edit`: editing the contents of
    a task and deciding who else may see it are different rights, and conflating
    them would let a single collaborator publish work with several authors.
    """
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may change its visibility"
        )
    assert_user_settable(visibility)
    task.visibility = visibility
    await session.flush()
    return task


async def grant_share(
    session: AsyncSession,
    task: Task,
    principal: Principal,
    user_id: str,
    *,
    can_edit: bool = False,
) -> TaskShare:
    """Share one task version with one user.

    Idempotent on `(task_id, user_id)`: re-granting updates `can_edit` rather
    than raising, because "share with Sam, as an editor this time" is the same
    intent expressed twice and a 409 there is an obstacle, not a safeguard.

    Granting does *not* move the task's visibility for you. The ladder rung is
    an explicit decision (`set_visibility`) -- a share row that silently
    published a private task would be exactly the accident R1 exists to
    prevent.
    """
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may share it"
        )
    if user_id == task.contributor_id:
        raise VisibilityForbidden(
            "the author already has full access; sharing with them is a no-op "
            "that would make the grant list misleading"
        )

    share = await session.get(TaskShare, (task.task_id, user_id))
    if share is None:
        share = TaskShare(
            task_id=task.task_id,
            user_id=user_id,
            can_edit=can_edit,
            granted_by=principal.user_id,
        )
        session.add(share)
    else:
        share.can_edit = can_edit
        share.granted_by = principal.user_id
    await session.flush()
    _invalidate_trial_stream_authorization_for_write(
        session, task_id=task.task_id, user_id=user_id
    )
    await publish_task_share_invalidation(
        session, task_id=task.task_id, user_id=user_id
    )
    return share


async def revoke_share(
    session: AsyncSession, task: Task, principal: Principal, user_id: str
) -> bool:
    """Withdraw a share. Returns False when there was nothing to withdraw."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may revoke a share of it"
        )
    result = await session.execute(
        sa.delete(TaskShare).where(
            TaskShare.task_id == task.task_id, TaskShare.user_id == user_id
        )
    )
    await session.flush()
    removed = bool(cast(CursorResult[Any], result).rowcount)
    if removed:
        _invalidate_trial_stream_authorization_for_write(
            session, task_id=task.task_id, user_id=user_id
        )
        await publish_task_share_invalidation(
            session, task_id=task.task_id, user_id=user_id
        )
    return removed
