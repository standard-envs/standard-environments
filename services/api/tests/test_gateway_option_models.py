"""A gateway route admits an effort against its model's tiers on every provider."""

from uuid import uuid4

import pytest

from ge_api.services.jobs import JobSubmissionRefused, gateway_option_models
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelCredentialRef,
)

_MODEL = "deepseek/deepseek-flash"


def _listing(freshness: CatalogFreshness) -> ModelCatalog:
    """A DeepSeek key's listing, shaped as the provider catalog writes it."""
    return ModelCatalog(
        provider=CredentialProvider.DEEPSEEK,
        credential_id=None,
        endpoint="https://api.deepseek.com/models",
        freshness=freshness,
        models=(
            CatalogModel(
                provider_model_id="deepseek-flash",
                harbor_model_name=_MODEL,
                display_name="DeepSeek Flash",
                efforts=("high", "low", "max"),
            ),
        ),
        observed_at=None,
        fresh_until=None,
        stale_until=None,
    )


class _Catalogs:
    """Serves one own-key listing and fails any credential-less read."""

    def __init__(self, listing: ModelCatalog) -> None:
        """Hold the listing and record each key it is asked for."""
        self.listing = listing
        self.asked: list[ModelCredentialRef | None] = []

    async def own_key_listing(self, provider_id, *, credential, freshness):
        """The key's listing; a public read would miss an own-key model."""
        assert provider_id == "deepseek"
        self.asked.append(credential)
        return self.listing

    def stored_provider_ids(self):
        """No stored public list, as for an own-key provider."""
        raise AssertionError("an own-key route reads its key's listing")


def _ref() -> ModelCredentialRef:
    """A runnable DeepSeek API key."""
    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="user-1",
        provider=CredentialProvider.DEEPSEEK,
        kind=CredentialKind.API_KEY,
        secret_ref="vault://deepseek",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


async def test_an_own_key_route_admits_effort_against_its_keys_listing() -> None:
    """codex on a DeepSeek key gets the model's tiers from that key's listing."""
    catalogs = _Catalogs(_listing(CatalogFreshness.FRESH))
    ref = _ref()

    served = await gateway_option_models(
        catalogs, "codex", _MODEL, session=object(), credential=ref
    )

    assert [m.efforts for m in served] == [("high", "low", "max")]
    assert catalogs.asked == [ref]


async def test_a_stale_own_key_listing_refuses_the_options() -> None:
    """A listing that cannot vouch for the tiers refuses, as a public one does."""
    catalogs = _Catalogs(_listing(CatalogFreshness.STALE))

    with pytest.raises(JobSubmissionRefused, match="capabilities are unavailable"):
        await gateway_option_models(
            catalogs, "codex", _MODEL, session=object(), credential=_ref()
        )
