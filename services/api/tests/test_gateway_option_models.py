"""A gateway route admits an effort against its model's tiers on every provider."""

from dataclasses import replace
from uuid import uuid4

import pytest

from ge_api.services.jobs import (
    JobSubmissionRefused,
    ModelAdmission,
    gateway_option_models,
)
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    ModelCatalog,
    ModelCredentialRef,
)

_MODEL = "deepseek/deepseek-flash"


def _listing(freshness: CatalogFreshness, *efforts: str) -> ModelCatalog:
    """A DeepSeek list, shaped as the provider catalog writes it."""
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
                efforts=efforts,
                provider="deepseek",
            ),
        ),
        observed_at=None,
        fresh_until=None,
        stale_until=None,
    )


_NO_PUBLIC = replace(
    _listing(CatalogFreshness.UNAVAILABLE),
    models=(),
    reason=CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
)


class _Catalogs:
    """Serves a public list (none by default) and one key's listing, counting reads."""

    def __init__(self, listing: ModelCatalog, public: ModelCatalog = _NO_PUBLIC):
        """Hold both lists and record each key the listing is read for."""
        self.listing, self.public = listing, public
        self.asked: list[ModelCredentialRef | None] = []

    def stored_provider_ids(self) -> tuple[str, ...]:
        """No stored public list, as for DeepSeek."""
        return ()

    async def catalog(self, provider_id, *, credential, freshness):
        """The platform's credential-less list."""
        assert credential is None
        return self.public

    async def own_key_listing(self, provider_id, *, credential, freshness):
        """The key's live listing."""
        assert provider_id == "deepseek"
        self.asked.append(credential)
        return self.listing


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
    catalogs = _Catalogs(_listing(CatalogFreshness.FRESH, "high", "low", "max"))
    ref = _ref()

    served = await gateway_option_models(
        catalogs, "codex", _MODEL, session=object(), credential=ref
    )

    assert [m.efforts for m in served] == [("high", "low", "max")]
    assert catalogs.asked == [ref]


async def test_the_listing_pricing_read_is_not_listed_again() -> None:
    """Pricing's kept listing answers option admission without a second read."""
    catalogs = _Catalogs(_listing(CatalogFreshness.FRESH, "high"))
    ref, admission = _ref(), ModelAdmission()
    admission.keep_own_key_listing(
        "deepseek", ref, _listing(CatalogFreshness.FRESH, "low", "max")
    )

    served = await gateway_option_models(
        catalogs, "codex", _MODEL, session=object(), credential=ref, admission=admission
    )

    assert [m.efforts for m in served] == [("low", "max")]
    assert catalogs.asked == []


async def test_a_fresh_public_list_still_rules_an_own_key_route() -> None:
    """A provider with a public list (OpenRouter's case) reads it, never the key's."""
    catalogs = _Catalogs(
        _listing(CatalogFreshness.FRESH, "high"),
        public=_listing(CatalogFreshness.FRESH, "low"),
    )

    served = await gateway_option_models(
        catalogs, "codex", _MODEL, session=object(), credential=_ref()
    )

    assert [m.efforts for m in served] == [("low",)]
    assert catalogs.asked == []


async def test_a_stale_own_key_listing_refuses_the_options() -> None:
    """A listing that cannot vouch for the tiers refuses, as a public one does."""
    catalogs = _Catalogs(_listing(CatalogFreshness.STALE, "high"))

    with pytest.raises(JobSubmissionRefused, match="capabilities are unavailable"):
        await gateway_option_models(
            catalogs, "codex", _MODEL, session=object(), credential=_ref()
        )
