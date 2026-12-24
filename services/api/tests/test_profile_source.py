"""Any provider's profile source can fill accounts, not only the WorkOS client."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ge_api.db.tables.identity import Identity, User
from ge_api.services import identity as identity_service
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.ports.identity import ProfileUnavailable, SignInProfile

PROVIDER = "oidc:https://login.example.com/:client"


class DirectorySource:
    """A profile source with no WorkOS code behind it; it is down for `ann`."""

    provider = PROVIDER

    async def get(
        self, provider: str, subject: str, *, raise_on_error: bool = False
    ) -> SignInProfile | None:
        """Answer for every subject but `ann`, as the port asks of a failed lookup."""
        assert provider == PROVIDER
        if subject == "ann":
            if raise_on_error:
                raise ProfileUnavailable("directory is down")
            return None
        return SimpleNamespace(
            first_name="Bob", last_name="Example", verified_email="bob@example.com"
        )


@pytest.mark.parametrize("keyword", ["profiles", "workos_users"])
async def test_a_down_source_releases_its_claim_and_the_pass_goes_on(
    monkeypatch: pytest.MonkeyPatch, keyword: str
) -> None:
    """Under either argument name, one failed lookup is retried soon and the next
    account is still filled with the source's own values."""
    session = MagicMock()
    session.scalars = AsyncMock(return_value=["ann", "bob"])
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
    opened = MagicMock()
    opened.__aenter__ = AsyncMock(return_value=session)
    opened.__aexit__ = AsyncMock(return_value=None)
    session.begin = lambda: opened
    monkeypatch.setattr(identity_service, "write_account_profile", AsyncMock())
    monkeypatch.setattr(
        identity_service, "claim_profile_lookup", AsyncMock(return_value=True)
    )
    repository = DatabasePrincipalRepository(
        MagicMock(return_value=opened), **{keyword: DirectorySource()}
    )

    with pytest.raises(ProfileUnavailable, match="directory is down"):
        await repository.recover_missing_profiles()

    released, filled = [
        call.args[0].compile().params for call in session.execute.await_args_list
    ]
    assert "ann" in released.values()
    assert "bob@example.com" in filled.values()
