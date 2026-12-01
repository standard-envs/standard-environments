"""The one writer of an account's owner-only profile projection row."""

from __future__ import annotations

from typing import cast

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import AccountProfileRow
from ge_api.profile_schemas import profile_complete

#: A column a write does not name, so the projection keeps its stored value.
_UNSET: object = object()
#: The profile columns the projection carries; `profile_complete` is derived from three.
_PROFILE_COLUMNS = (
    "first_name",
    "last_name",
    "github_username",
    "linkedin_url",
    "website_url",
)


def account_profile_columns(
    first_name: str | None,
    last_name: str | None,
    github_username: str | None,
    linkedin_url: str | None,
    website_url: str | None,
) -> dict[str, object]:
    """The projection's profile columns, with the API's own completion rule."""
    return {
        "first_name": first_name,
        "last_name": last_name,
        "github_username": github_username,
        "linkedin_url": linkedin_url,
        "website_url": website_url,
        "profile_complete": profile_complete(first_name, last_name, linkedin_url),
    }


def account_profile_values(
    *,
    first_name: str | None | object = _UNSET,
    last_name: str | None | object = _UNSET,
    github_username: str | None | object = _UNSET,
    linkedin_url: str | None | object = _UNSET,
    website_url: str | None | object = _UNSET,
) -> dict[str, object]:
    """Only the named profile columns, with the API rule when its inputs are named."""
    values = {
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
    if "first_name" in values or "last_name" in values or "linkedin_url" in values:
        values["profile_complete"] = profile_complete(
            _named(first_name), _named(last_name), _named(linkedin_url)
        )
    return values


def _named(value: str | None | object) -> str | None:
    """A named profile value, or None when the column is unnamed."""
    return None if value is _UNSET else cast(str | None, value)


async def write_account_profile(
    session: AsyncSession,
    user_id: str,
    *,
    first_name: str | None | object = _UNSET,
    last_name: str | None | object = _UNSET,
    github_username: str | None | object = _UNSET,
    linkedin_url: str | None | object = _UNSET,
    website_url: str | None | object = _UNSET,
    record_gateway_calls: bool | object = _UNSET,
    create: bool = False,
) -> None:
    """Upsert the owner's projection row in the caller's transaction; the one writer.

    `create` inserts an empty row; a later call names only the columns it changes, so
    the profile fields and their completion always come from the API rule above.
    """
    if create:
        await session.execute(
            pg_insert(AccountProfileRow)
            .values(user_id=user_id)
            .on_conflict_do_nothing(index_elements=[AccountProfileRow.user_id])
        )
        return
    values = account_profile_values(
        first_name=first_name,
        last_name=last_name,
        github_username=github_username,
        linkedin_url=linkedin_url,
        website_url=website_url,
    )
    if record_gateway_calls is not _UNSET:
        values["record_gateway_calls"] = record_gateway_calls
    if not values:
        return
    insert_values: dict[str, object] = {"user_id": user_id}
    for key in _PROFILE_COLUMNS:
        insert_values[key] = values.get(key)
    insert_values["profile_complete"] = values.get("profile_complete", False)
    insert_values["record_gateway_calls"] = values.get("record_gateway_calls", True)
    statement = pg_insert(AccountProfileRow).values(**insert_values)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[AccountProfileRow.user_id],
            set_={key: getattr(statement.excluded, key) for key in values},
        )
    )
