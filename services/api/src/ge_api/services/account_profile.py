"""The one writer of an account's owner-only profile projection row."""

from __future__ import annotations

from typing import cast

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import AccountProfileRow
from ge_api.profile_schemas import OnboardingAnswers, profile_complete


#: A column a write does not name, so the projection keeps its stored value.
class _Unset:
    """The type of the unnamed-column sentinel, apart from every profile value."""


_UNSET = _Unset()


def account_profile_values(
    *,
    first_name: str | None | _Unset = _UNSET,
    last_name: str | None | _Unset = _UNSET,
    github_username: str | None | _Unset = _UNSET,
    linkedin_url: str | None | _Unset = _UNSET,
    website_url: str | None | _Unset = _UNSET,
) -> dict[str, object]:
    """Only the named profile columns, with the API rule when its inputs are named."""
    values: dict[str, object] = {
        key: value
        for key, value in {
            "first_name": first_name,
            "last_name": last_name,
            "github_username": github_username,
            "linkedin_url": linkedin_url,
            "website_url": website_url,
        }.items()
        if value is not _UNSET
    }
    if {"first_name", "last_name", "linkedin_url"} <= values.keys():
        values["profile_complete"] = profile_complete(
            _named(first_name), _named(last_name), _named(linkedin_url)
        )
    return values


def _named(value: str | None | _Unset) -> str | None:
    """A named profile value, or None when the column is unnamed."""
    return None if value is _UNSET else cast(str | None, value)


async def write_account_profile(
    session: AsyncSession,
    user_id: str,
    *,
    first_name: str | None | _Unset = _UNSET,
    last_name: str | None | _Unset = _UNSET,
    github_username: str | None | _Unset = _UNSET,
    linkedin_url: str | None | _Unset = _UNSET,
    website_url: str | None | _Unset = _UNSET,
    record_gateway_calls: bool | _Unset = _UNSET,
    onboarding: OnboardingAnswers | None = None,
) -> None:
    """Project the named changes in the same transaction as the account write."""
    values = account_profile_values(
        first_name=first_name,
        last_name=last_name,
        github_username=github_username,
        linkedin_url=linkedin_url,
        website_url=website_url,
    )
    if onboarding is not None:
        values.update(onboarding.model_dump(), onboarding_pending=False)
    if record_gateway_calls is not _UNSET:
        values["record_gateway_calls"] = record_gateway_calls
    if not values:
        return
    insert_values = {"profile_complete": False, "record_gateway_calls": True, **values}
    statement = pg_insert(AccountProfileRow).values(user_id=user_id, **insert_values)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[AccountProfileRow.user_id],
            set_={key: getattr(statement.excluded, key) for key in values},
        )
    )


async def ensure_account_profile(
    session: AsyncSession, user_id: str, *, onboarding_pending: bool = False
) -> None:
    """Create the owner row once, marking new sign-ins for the questions."""
    statement = pg_insert(AccountProfileRow).values(user_id=user_id)
    if onboarding_pending:
        statement = statement.values(onboarding_pending=True)
    await session.execute(
        statement.on_conflict_do_nothing(index_elements=[AccountProfileRow.user_id])
    )
