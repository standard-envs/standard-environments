"""Every write path to an account's profile fields also writes its projection row."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.cli import _ensure_user
from ge_api.db.tables.identity import User
from ge_api.profile_schemas import ProfileWrite
from ge_api.routers.settings import write_gateway_calls
from ge_api.schemas import GatewayCallsSetting
from ge_api.services.account_profile import ensure_account_profile
from ge_api.services.identity import (
    DatabasePrincipalRepository,
    _create_identity,
    _session_revoked,
    apply_workos_profile,
)
from ge_api.services.profile import save_profile
from ge_core.ports.identity import Role

LINKEDIN = "https://www.linkedin.com/in/ada"


def _profile(
    email: str,
    *,
    verified: bool = True,
    first: str | None = None,
    last: str | None = None,
) -> SimpleNamespace:
    """A provider's answer. `email` is present even when unverified, so SQL built
    from the wrong field shows the address."""
    return SimpleNamespace(
        first_name=first,
        last_name=last,
        email=email,
        verified_email=email if verified else None,
    )


async def test_save_profile_writes_all_five_saved_fields() -> None:
    """The saved names and links reach the projection through the caller's session."""
    session = AsyncMock()
    profile = ProfileWrite(
        first_name="Ada",
        last_name="Lovelace",
        github_username="ada",
        linkedin_url=LINKEDIN,
        website_url="https://ada.example",
    )

    session.scalar.side_effect = [
        "Ada Lovelace",
        User(
            user_id="user-1",
            role=Role.CONTRIBUTOR,
            first_name="Ada",
            last_name="Lovelace",
            github_username="ada",
            linkedin_url=LINKEDIN,
            website_url="https://ada.example",
        ),
    ]
    with patch("ge_api.services.profile.write_account_profile", AsyncMock()) as write:
        await save_profile(session, "user-1", profile)

    params = (
        session.scalar.await_args.args[0].compile(dialect=postgresql.dialect()).params
    )
    assert (
        not {"building", "heard_about", "onboarding_pending", "onboarding"}
        & params.keys()
    )
    assert params["github_username"] == "ada"
    write.assert_awaited_once_with(
        session,
        "user-1",
        first_name=profile.first_name,
        last_name=profile.last_name,
        github_username=profile.github_username,
        linkedin_url=profile.linkedin_url,
        website_url=profile.website_url,
        onboarding=None,
    )


async def test_a_provider_name_fill_writes_the_stored_names_and_link() -> None:
    """Project the stored names and link while preserving the signed email."""
    session = AsyncMock()
    written = MagicMock()
    written.one_or_none.return_value = ("Ada", "Lovelace", LINKEDIN, True, False)
    session.execute.return_value = written
    signed_email = "signed@example.com"
    fetched = _profile("fetched@example.com", first="Ada", last="Lovelace")

    with patch("ge_api.services.identity.write_account_profile", AsyncMock()) as write:
        changed = await apply_workos_profile(
            session,
            "user-1",
            fetched,
            token_email=signed_email,
            lookup_email=signed_email,
            session_revoked=_session_revoked("oidc:x", "session-a"),
        )

    assert changed
    session.execute.assert_awaited_once()
    update = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "email=" not in str(update).partition(" WHERE ")[0]
    write.assert_awaited_once_with(
        session,
        "user-1",
        first_name="Ada",
        last_name="Lovelace",
        linkedin_url=LINKEDIN,
    )


@pytest.mark.parametrize(
    ("lookup_email", "lookup_sql"),
    [(None, "NULL"), ("lookup@example.com", "'lookup@example.com'")],
)
async def test_email_recovery_keeps_an_email_changed_after_lookup(
    lookup_email: str | None, lookup_sql: str
) -> None:
    """Recover email on its own when the stored value still matches the lookup."""
    session = AsyncMock()
    result = MagicMock()
    result.one_or_none.return_value = ("Ada", "Lovelace", LINKEDIN, False, False)
    session.execute.return_value = result
    profile = _profile("provider@example.com")

    assert await apply_workos_profile(
        session,
        "user-1",
        profile,
        token_email=None,
        lookup_email=lookup_email,
        session_revoked=_session_revoked("oidc:x", "session-a"),
    )

    session.execute.assert_awaited_once()
    query = session.execute.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(query).split())
    email_change = (
        f"users.email IS NOT DISTINCT FROM {lookup_sql} "
        "AND users.email IS DISTINCT FROM 'provider@example.com'"
    )
    assert (
        f"email=CASE WHEN ({email_change}) THEN 'provider@example.com' "
        "ELSE users.email END"
    ) in sql
    assert f"OR {email_change}) RETURNING" in sql


@pytest.mark.parametrize(
    ("lookup_email", "lookup_sql"),
    [(None, "NULL"), ("old@example.com", "'old@example.com'")],
)
async def test_unverified_email_writes_null_never_the_unverified_address(
    lookup_email: str | None, lookup_sql: str
) -> None:
    """An unverified profile writes NULL, never its `email`, when applied."""
    session = AsyncMock()
    result = MagicMock()
    result.one_or_none.return_value = None
    session.execute.return_value = result
    profile = _profile("unverified@example.com", verified=False)

    changed = await apply_workos_profile(
        session,
        "user-1",
        profile,
        token_email=None,
        lookup_email=lookup_email,
    )

    assert not changed
    session.execute.assert_awaited_once()
    query = session.execute.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(query).split())
    assert "unverified@example.com" not in sql
    email_change = (
        f"users.email IS NOT DISTINCT FROM {lookup_sql} "
        "AND users.email IS DISTINCT FROM NULL"
    )
    assert (f"email=CASE WHEN ({email_change}) THEN NULL ELSE users.email END") in sql


@pytest.mark.parametrize(
    ("email_verified", "expected_written_email"),
    [(True, "'alice@example.com'"), (False, "NULL")],
)
async def test_resolve_without_email_claim_falls_back_to_a_verified_email_only(
    email_verified: bool, expected_written_email: str
) -> None:
    """When the token has no email, only the provider's verified one is written."""
    user = User(user_id="user-1", role=Role.CONTRIBUTOR, is_active=True, email=None)
    session = MagicMock()
    session.get = AsyncMock(return_value=user)
    session.begin.return_value.__aenter__.return_value = None
    session.begin.return_value.__aexit__.return_value = False
    sessions = MagicMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=session)
    sessions.return_value.__aexit__ = AsyncMock(return_value=False)
    update_sqls: list[str] = []

    async def execute(stmt):
        """Capture `apply_workos_profile` UPDATE SQL and mock reads."""
        sql = " ".join(
            str(
                stmt.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            ).split()
        )
        if sql.startswith("UPDATE users SET"):
            update_sqls.append(sql)
            return SimpleNamespace(one_or_none=lambda: None)
        return MagicMock(one=lambda: ("user-1", False), all=lambda: [(user, None)])

    session.execute = AsyncMock(side_effect=execute)
    profile = _profile("alice@example.com", verified=email_verified)
    source = MagicMock(get=AsyncMock(return_value=profile))
    repo = DatabasePrincipalRepository(sessions, profiles=source)

    with (
        patch("ge_api.services.identity.lock_user_identities", AsyncMock()),
        patch(
            "ge_api.services.identity.claim_profile_lookup",
            AsyncMock(return_value=True),
        ),
        patch.object(
            repo, "locked_principal", AsyncMock(return_value=SimpleNamespace())
        ),
    ):
        await repo.resolve("oidc:workos", "user_alice", email=None)

    source.get.assert_awaited_once_with("oidc:workos", "user_alice")
    assert len(update_sqls) == 1
    assert f"THEN {expected_written_email} ELSE users.email END" in update_sqls[0]
    if not email_verified:
        assert "alice@example.com" not in update_sqls[0].lower()


async def test_resolve_without_email_claim_preserves_existing_saved_email() -> None:
    """Existing account with saved email and names keeps email without JWT claim."""
    user = User(
        user_id="user-1",
        role=Role.CONTRIBUTOR,
        is_active=True,
        email="alice@example.com",
        first_name="Alice",
        last_name="Example",
    )
    session = MagicMock()
    session.begin.return_value.__aenter__.return_value = None
    session.begin.return_value.__aexit__.return_value = False
    session.execute = AsyncMock(
        return_value=MagicMock(
            one=lambda: ("user-1", False), all=lambda: [(user, None)]
        )
    )
    sessions = MagicMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=session)
    sessions.return_value.__aexit__ = AsyncMock(return_value=False)
    source = MagicMock(get=AsyncMock())
    repo = DatabasePrincipalRepository(sessions, profiles=source)

    with patch("ge_api.services.identity.lock_user_identities", AsyncMock()):
        principal = await repo.resolve("oidc:workos", "user_alice", email=None)

    assert principal is not None
    assert principal.user_id == "user-1"
    source.get.assert_not_awaited()
    assert session.execute.await_count == 2


async def test_the_record_switch_writes_its_row_before_the_commit() -> None:
    """The projection joins the commit that saves the switch, so a replica sees both."""
    order: list[str] = []
    session = AsyncMock()
    session.scalar.return_value = "user-1"
    session.commit.side_effect = lambda: order.append("commit")
    write = AsyncMock(side_effect=lambda *_a, **_k: order.append("write"))

    with patch("ge_api.routers.settings.write_account_profile", write):
        await write_gateway_calls(
            SimpleNamespace(user_id="user-1"),  # type: ignore[arg-type]
            session,
            GatewayCallsSetting(record=False),
        )

    write.assert_awaited_once_with(session, "user-1", record_gateway_calls=False)
    assert order == ["write", "commit"]


async def test_a_new_identity_gets_its_projection_row() -> None:
    """First sign-in marks both the account and its owner row for the questions."""
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.flush = AsyncMock()
    stored = User(
        user_id="user-1", role=Role.CONTRIBUTOR, is_active=True, email="a@b.c"
    )
    session.execute.return_value.scalar_one_or_none.return_value = stored

    with patch(
        "ge_api.services.identity.ensure_account_profile", wraps=ensure_account_profile
    ) as ensure:
        user = await _create_identity(session, "oidc:x", "subject", "a@b.c")

    assert user is stored
    ensure.assert_awaited_once_with(session, "user-1", onboarding_pending=True)
    insert = session.execute.await_args_list[0].args[0]
    values = dict(
        zip(insert._select_names, insert.select.selected_columns, strict=True)
    )
    assert str(values["onboarding_pending"]) == "true"
    owner = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert owner.params["onboarding_pending"] is True


async def test_the_cli_user_gets_its_projection_row() -> None:
    """The owner row the CLI creates has its empty projection row."""
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.flush = AsyncMock()
    ensure = AsyncMock()

    with patch("ge_api.services.account_profile.ensure_account_profile", ensure):
        await _ensure_user(session, "dev-admin")

    ensure.assert_awaited_once_with(session, "dev-admin")
