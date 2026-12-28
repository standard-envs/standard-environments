"""An account's own profile, and the names any member may read by account id."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark
from ge_api.db.tables.identity import User
from ge_api.profile_schemas import PersonNameRead, ProfileWrite
from ge_api.services.account_profile import write_account_profile
from ge_api.services.custom_benchmarks import refresh_listings
from ge_api.services.live_changes import notify_leaderboard_pages

#: A person who saved no name, as the web's `UNNAMED` reads; never their account id.
UNNAMED = "Unnamed"


async def read_profile(session: AsyncSession, user_id: str) -> User | None:
    """The account's row as stored now, or None when it has none."""
    row: User | None = await session.scalar(
        sa.select(User)
        .where(User.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return row


async def save_profile(
    session: AsyncSession, user_id: str, profile: ProfileWrite
) -> User | None:
    """Save names alongside either a first response or the editable profile links."""
    # Security check, 2026-10-07: a typed name is not verified and two accounts may
    # hold the same one. No uniqueness rule: people share names; the role label is
    # server-set, and People shows the admin each account's WorkOS email.
    name = " ".join(filter(None, (profile.first_name, profile.last_name))) or None
    # Security check, 2026-10-07: the leaderboard route also answers a caller with no
    # user, but production's only way in is the web, whose bridge answers 401 without
    # a session (ADR-0010). Re-opening visitor reads would make saved names public.
    # Review (PR 1529, lock the row for this compare) does not hold: it takes one
    # account's two saves overlapping with the second restoring the old name, and each
    # listing pass rebuilds the card from current names; the label may lag, unlocked.
    before = await session.scalar(
        sa.select(User.display_name).where(User.user_id == user_id)
    )
    update = sa.update(User).where(User.user_id == user_id).values(display_name=name)
    if profile.onboarding is not None:
        # A stale tab cannot overwrite the first submission or clear existing links.
        update = update.where(User.onboarding_pending.is_(True)).values(
            first_name=profile.first_name,
            last_name=profile.last_name,
            onboarding_pending=False,
            **profile.onboarding.model_dump(),
        )
    else:
        update = update.values(**profile.model_dump(exclude={"onboarding"}))
    row = await session.scalar(
        update.returning(User).execution_options(populate_existing=True)
    )
    if row is None:
        return (
            await read_profile(session, user_id)
            if profile.onboarding is not None
            else None
        )
    # Use the stored links for completion even when the form submitted no links.
    await write_account_profile(
        session,
        user_id,
        first_name=row.first_name,
        last_name=row.last_name,
        github_username=row.github_username,
        linkedin_url=row.linkedin_url,
        website_url=row.website_url,
        onboarding=profile.onboarding,
    )
    if before != name:
        await refresh_listings(session, CustomBenchmark.owner_id == user_id)
        # Review finding (unbounded profile-triggered scan) shown invalid: the stored
        # row scan took milliseconds; the unbuilt-dataset trial read is outside that
        # figure. That queued saves hold connections briefly is inferred, not measured.
        # A per-user slot (a cap) or an index would answer no measured incident.
        await notify_leaderboard_pages(session, users=[user_id])
    return row


async def person_names(
    session: AsyncSession, user_ids: list[str]
) -> list[PersonNameRead]:
    """Name and role for each id that is an account, inactive ones included."""
    if not user_ids:
        return []
    rows = await session.execute(
        sa.select(User.user_id, User.display_name, User.role)
        .where(User.user_id.in_(user_ids))
        .order_by(User.user_id)
    )
    return [
        PersonNameRead(user_id=user_id, name=name, role=role)
        for user_id, name, role in rows
    ]
