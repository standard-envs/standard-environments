"""The one profile-projection writer uses the API's completion rule, not SQL."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.account_profile import (
    account_profile_values,
    ensure_account_profile,
    write_account_profile,
)


def test_a_name_of_non_breaking_spaces_is_incomplete() -> None:
    """Python strips NBSP; the one rule stays in Python."""
    values = account_profile_values(
        first_name="\u00a0",
        last_name="Lovelace",
        github_username=None,
        linkedin_url=None,
        website_url=None,
    )
    assert values["profile_complete"] is False


def test_a_name_with_a_format_character_is_incomplete() -> None:
    """The one rule refuses Unicode format characters, as the validator does."""
    values = account_profile_values(
        first_name="Ada\u200b",
        last_name="Lovelace",
        github_username=None,
        linkedin_url=None,
        website_url=None,
    )
    assert values["profile_complete"] is False


def test_a_valid_profile_is_complete() -> None:
    """Names and a normal LinkedIn link make the banner stop."""
    values = account_profile_values(
        first_name="Ada",
        last_name="Lovelace",
        github_username="ada",
        linkedin_url="https://www.linkedin.com/in/ada/?trk=x",
        website_url=None,
    )
    assert values["profile_complete"] is True
    assert values["first_name"] == "Ada"


def test_a_partial_write_names_only_its_columns() -> None:
    """A WorkOS name adoption must not null the links it did not name."""
    values = account_profile_values(
        first_name="Ada", last_name="Lovelace", linkedin_url=None
    )
    assert set(values) == {
        "first_name",
        "last_name",
        "linkedin_url",
        "profile_complete",
    }
    assert values["profile_complete"] is True


def test_a_partial_write_without_linkedin_leaves_completion_to_the_stored_row() -> None:
    """Completion needs all three inputs; a names-only partial keeps the stored flag."""
    values = account_profile_values(first_name="Ada", last_name="Lovelace")
    assert "profile_complete" not in values


@pytest.mark.anyio
async def test_write_account_profile_skips_empty_writes() -> None:
    """An unnamed write skips executing SQL."""
    noop_session = AsyncMock(spec=AsyncSession)
    await write_account_profile(cast(AsyncSession, noop_session), "u-1")
    noop_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_write_account_profile_upserts_only_named_columns() -> None:
    """Partial writes update only named columns on conflict."""
    session = AsyncMock(spec=AsyncSession)
    await write_account_profile(
        cast(AsyncSession, session),
        "u-1",
        first_name="Ada",
        last_name="Lovelace",
        linkedin_url=None,
        record_gateway_calls=False,
    )
    session.execute.assert_awaited_once()
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    assert "INSERT INTO account_profile_rows" in sql
    assert "ON CONFLICT (user_id) DO UPDATE SET" in sql
    update_clause = sql.split("DO UPDATE SET", 1)[1]
    assert "first_name = excluded.first_name" in update_clause
    assert "last_name = excluded.last_name" in update_clause
    assert "linkedin_url = excluded.linkedin_url" in update_clause
    assert "record_gateway_calls = excluded.record_gateway_calls" in update_clause
    assert "profile_complete = excluded.profile_complete" in update_clause
    assert "website_url =" not in update_clause
    assert compiled.params["user_id"] == "u-1"
    assert compiled.params["first_name"] == "Ada"
    assert compiled.params["last_name"] == "Lovelace"
    assert compiled.params["linkedin_url"] is None
    assert compiled.params["profile_complete"] is True
    assert compiled.params["record_gateway_calls"] is False


@pytest.mark.anyio
async def test_write_account_profile_updates_gateway_recording_flag() -> None:
    """Naming record_gateway_calls alone toggles the flag on conflict."""
    toggle_session = AsyncMock(spec=AsyncSession)
    await write_account_profile(
        cast(AsyncSession, toggle_session),
        "u-2",
        record_gateway_calls=True,
    )
    toggle_compiled = toggle_session.execute.await_args.args[0].compile(
        dialect=postgresql.dialect()
    )
    toggle_sql = " ".join(str(toggle_compiled).split())
    assert (
        toggle_sql.split("DO UPDATE SET ", 1)[1]
        == "record_gateway_calls = excluded.record_gateway_calls"
    )
    assert toggle_compiled.params["profile_complete"] is False
    assert toggle_compiled.params["record_gateway_calls"] is True


@pytest.mark.anyio
async def test_write_account_profile_defaults_gateway_recording_to_true() -> None:
    """Omitting record_gateway_calls keeps it out of UPDATE while inserting True."""
    default_session = AsyncMock(spec=AsyncSession)
    await write_account_profile(
        cast(AsyncSession, default_session),
        "u-3",
        github_username="ada",
    )
    default_compiled = default_session.execute.await_args.args[0].compile(
        dialect=postgresql.dialect()
    )
    default_sql = " ".join(str(default_compiled).split())
    assert (
        default_sql.split("DO UPDATE SET ", 1)[1]
        == "github_username = excluded.github_username"
    )
    assert default_compiled.params["record_gateway_calls"] is True


@pytest.mark.anyio
async def test_ensure_account_profile_inserts_empty_row_on_conflict() -> None:
    """ensure_account_profile emits INSERT ... ON CONFLICT DO NOTHING on user_id."""
    session = AsyncMock(spec=AsyncSession)
    await ensure_account_profile(cast(AsyncSession, session), "u-new")
    session.execute.assert_awaited_once()
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    assert "INSERT INTO account_profile_rows (user_id)" in sql
    assert "ON CONFLICT (user_id) DO NOTHING" in sql
    assert compiled.params["user_id"] == "u-new"
