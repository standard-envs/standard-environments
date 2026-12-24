"""Any provider's profile source can fill and refresh accounts."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables.identity import Identity, IdentityDeletion, User
from ge_api.services import identity as identity_service
from ge_api.services.identity import DatabasePrincipalRepository, ProfileRefreshOutcome
from ge_core.ports.identity import ProfileUnavailable, SignInProfile

PROVIDER = "oidc:https://login.example.com/:client"


class DirectorySource:
    """A profile source that is down for `ann` and has never heard of `cat`."""

    provider = PROVIDER

    async def get(
        self, provider: str, subject: str, *, raise_on_error: bool = False
    ) -> SignInProfile | None:
        """Answer for every other subject, as the port asks of a failed lookup."""
        assert provider == PROVIDER
        if subject == "ann" and raise_on_error:
            raise ProfileUnavailable("directory is down")
        if subject in ("ann", "cat"):
            return None
        return SimpleNamespace(
            first_name="Bob", last_name="Example", verified_email="bob@example.com"
        )


def _sessions(session: MagicMock) -> MagicMock:
    """A session factory whose every session and transaction is *session*."""
    opened = MagicMock()
    opened.__aenter__ = AsyncMock(return_value=session)
    opened.__aexit__ = AsyncMock(return_value=None)
    session.begin = lambda: opened
    return MagicMock(return_value=opened)


async def test_a_down_source_releases_its_claim_and_the_pass_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failed lookup is retried soon, an unknown account keeps its cooldown, and
    the next account is still filled with the source's own values."""
    session = MagicMock()
    session.scalars = AsyncMock(return_value=["ann", "cat", "bob"])
    written = MagicMock()
    written.one_or_none.return_value = ("Bob", "Example", None, True, False)
    session.execute = AsyncMock(return_value=written)

    async def get(model, key, **_kwargs):
        """The stored identity and its account, which has no name yet."""
        if model is Identity:
            return SimpleNamespace(user_id=f"ge-{key[1]}")
        if model is User:
            return SimpleNamespace(
                user_id=key, email=None, first_name=None, last_name=None
            )
        return None

    session.get = AsyncMock(side_effect=get)
    monkeypatch.setattr(identity_service, "write_account_profile", AsyncMock())
    monkeypatch.setattr(
        identity_service, "claim_profile_lookup", AsyncMock(return_value=True)
    )
    repository = DatabasePrincipalRepository(
        _sessions(session), profiles=DirectorySource()
    )

    with pytest.raises(ProfileUnavailable, match="directory is down"):
        await repository.recover_missing_profiles()

    released, filled = [
        call.args[0].compile().params for call in session.execute.await_args_list
    ]
    assert "ann" in released.values()
    assert "bob@example.com" in filled.values()


def _account(monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, MagicMock]:
    """One stored account, and a session that reads it and records each write."""
    stored = SimpleNamespace(
        identity=SimpleNamespace(user_id="ge-bob"),
        user=SimpleNamespace(user_id="ge-bob", email="old@example.com"),
        deletion=None,
    )
    rows = {Identity: "identity", User: "user", IdentityDeletion: "deletion"}
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=lambda model, _key, **_kwargs: getattr(stored, rows[model])
    )
    session.execute = AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: None))
    monkeypatch.setattr(identity_service, "identity_lock", AsyncMock())
    return stored, session


def _answering(
    verified_email: str | None, during: Callable[[], None] = lambda: None
) -> MagicMock:
    """A source that runs *during* while the lookup is in flight, then answers."""

    async def get(*_args, **_kwargs) -> SimpleNamespace:
        """Let another writer in before the answer arrives."""
        during()
        return SimpleNamespace(
            first_name="Bob",
            last_name="Example",
            email="typed@example.com",
            verified_email=verified_email,
        )

    return MagicMock(provider=PROVIDER, get=AsyncMock(side_effect=get))


@pytest.mark.parametrize(
    ("verified", "at_write", "outcome"),
    [
        ("new@example.com", "old@example.com", ProfileRefreshOutcome.APPLIED),
        ("new@example.com", "new@example.com", ProfileRefreshOutcome.APPLIED),
        ("new@example.com", "moved@example.com", ProfileRefreshOutcome.STALE_EMAIL),
        (None, "old@example.com", ProfileRefreshOutcome.APPLIED),
        (None, None, ProfileRefreshOutcome.APPLIED),
        (None, "moved@example.com", ProfileRefreshOutcome.STALE_EMAIL),
    ],
)
async def test_a_refresh_replaces_only_the_email_it_read_before_the_lookup(
    monkeypatch: pytest.MonkeyPatch,
    verified: str | None,
    at_write: str | None,
    outcome: ProfileRefreshOutcome,
) -> None:
    """An email another writer moved during the lookup stands and nothing is written;
    an unverified answer clears the old one."""
    stored, session = _account(monkeypatch)
    source = _answering(verified, lambda: setattr(stored.user, "email", at_write))
    repository = DatabasePrincipalRepository(_sessions(session), profiles=source)

    assert await repository.refresh_existing_profile(PROVIDER, "bob") is outcome

    if outcome is ProfileRefreshOutcome.STALE_EMAIL:
        session.execute.assert_not_awaited()
        return
    session.execute.assert_awaited_once()
    update = str(
        session.execute.await_args.args[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "users.email IS NOT DISTINCT FROM 'old@example.com'" in update
    written = f"'{verified}'" if verified else "NULL"
    assert f"THEN {written} ELSE users.email END" in update
    assert "typed@example.com" not in update


@pytest.mark.parametrize("missing", ["identity", "user", "deletion"])
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_refresh_never_creates_or_resurrects_an_account(
    monkeypatch: pytest.MonkeyPatch, missing: str, when: str
) -> None:
    """An unmapped or deleted subject is skipped, and one that becomes so while the
    lookup is in flight gets no write."""
    stored, session = _account(monkeypatch)

    def lose() -> None:
        """Record the deletion, or drop the mapping or the account."""
        setattr(stored, missing, object() if missing == "deletion" else None)

    if when == "before":
        lose()
    source = _answering("new@example.com", lose)
    repository = DatabasePrincipalRepository(_sessions(session), profiles=source)

    outcome = await repository.refresh_existing_profile(PROVIDER, "bob")

    assert outcome is ProfileRefreshOutcome.SKIPPED
    assert source.get.await_count == int(when == "during")
    session.execute.assert_not_awaited()
    session.add.assert_not_called()


async def test_a_refresh_of_an_unknown_subject_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider no longer has the person, so their stored profile stands."""
    _, session = _account(monkeypatch)
    repository = DatabasePrincipalRepository(
        _sessions(session), profiles=DirectorySource()
    )

    outcome = await repository.refresh_existing_profile(PROVIDER, "cat")

    assert outcome is ProfileRefreshOutcome.SKIPPED
    session.execute.assert_not_awaited()


async def test_a_refresh_reports_a_source_that_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller hears about the failure, so it can ask for the event again."""
    _, session = _account(monkeypatch)
    repository = DatabasePrincipalRepository(
        _sessions(session), profiles=DirectorySource()
    )

    with pytest.raises(ProfileUnavailable, match="directory is down"):
        await repository.refresh_existing_profile(PROVIDER, "ann")

    session.execute.assert_not_awaited()
