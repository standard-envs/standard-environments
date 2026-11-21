"""Which own API keys a roster read offers once its listing awaits end (#1784)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

from ge_api.services.own_key_catalogs import own_key_catalogs
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import litellm_byok_provider
from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

OBSERVED = datetime(2026, 11, 14, 18, tzinfo=UTC)
LISTED = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
UNLISTED = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


def _key(credential_id: UUID, *, default: bool) -> SimpleNamespace:
    """A runnable OpenAI API key as the roster loads it."""
    return SimpleNamespace(
        credential_id=credential_id,
        label=str(credential_id)[:4],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        user_id="contributor",
        secret_ref=f"vault://{credential_id}",
        is_default=default,
        expires_at=None,
        revoked_at=None,
    )


async def test_a_key_revoked_during_the_read_is_not_offered_unlisted() -> None:
    """PR 1851 review: unlisted keys are rechecked after the read's awaits in one
    query, as a listed key is, so a key revoked meanwhile is no route."""
    row = litellm_byok_provider(CredentialProvider.OPENAI)
    assert row is not None
    listed, unlisted = _key(LISTED, default=True), _key(UNLISTED, default=False)

    class FakeCatalogs:
        """Lists the default key with one model."""

        providers = {row.id: row}

        def reading(self, stored_account):
            """The service binding a stored reader; this fake lists without one."""
            return self

        async def own_key_catalog(
            self, provider_id, *, credential=None, freshness=None
        ):
            """The key's fresh listing."""
            return ModelCatalog(
                provider=CredentialProvider.OPENAI,
                credential_id=credential.credential_id,
                endpoint="https://api.openai.example/v1",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="gpt-x",
                        harbor_model_name="openai/gpt-x",
                        display_name="gpt-x",
                        context_length=1,
                        input_modalities=("text",),
                        output_modalities=("text",),
                        supported_parameters=(),
                        price=None,
                    ),
                ),
                observed_at=OBSERVED,
                fresh_until=OBSERVED + timedelta(seconds=300),
                stale_until=OBSERVED + timedelta(seconds=1800),
                provider_total=1,
            )

    class RevokingSession:
        """The unlisted key is revoked while the listing was in flight."""

        rechecks = 0

        async def refresh(self, target) -> None:
            """Reload one listed key, which stays live."""

        async def execute(self, statement) -> None:
            """Reload the unlisted keys in one query, finding the revocation."""
            self.rechecks += 1
            unlisted.revoked_at = OBSERVED

    session = RevokingSession()
    offered = await own_key_catalogs(
        session, FakeCatalogs(), [listed, unlisted], frozenset()
    )

    assert [(key.credential_id, catalog is not None) for key, catalog in offered] == [
        (LISTED, True)
    ]
    assert session.rechecks == 1
