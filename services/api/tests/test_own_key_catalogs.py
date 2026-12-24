"""Which own API keys a roster read offers once its listing awaits end (#1784)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_api.services.jobs import (
    JobSubmissionRefused,
    OwnKeyCatalogUnreadable,
    admit_own_key_price,
)
from ge_api.services.model_catalogs import (
    StoredAccountCatalogs,
    credential_live_account_catalog,
    credential_models_catalog,
    credential_ref,
)
from ge_api.services.own_key_catalogs import own_key_catalogs
from ge_api.services.user_cli_models import _entry
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, litellm_byok_provider
from ge_core.adapters.model_catalogs import GatewayCatalogSource, ModelCatalogService
from ge_core.cli_listing import model_to_json
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelPrice,
)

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


@pytest.mark.parametrize("cancelled", [False, True])
async def test_every_keys_list_has_ended_when_one_fails(cancelled: bool) -> None:
    """STA-1547: the lists share the request's session, so a failure or a cancelled
    request is raised once no key's read runs on."""
    row = litellm_byok_provider(CredentialProvider.OPENAI)
    assert row is not None
    ended: list[UUID] = []

    class FailingCatalogs:
        """Fails the default key's list at once and the other's five steps later."""

        providers = {row.id: row}

        def reading(self, stored_account):
            """The service binding a stored reader; this fake lists without one."""
            return self

        async def own_key_catalog(
            self, provider_id, *, credential=None, freshness=None
        ):
            """Wait, then fail as a statement does."""
            del provider_id, freshness
            try:
                if cancelled:
                    await asyncio.Event().wait()
            finally:
                for _ in range(1 if credential.credential_id == LISTED else 5):
                    await asyncio.sleep(0)
                ended.append(credential.credential_id)
            raise ConnectionError(credential.credential_id)

    reading = asyncio.create_task(
        own_key_catalogs(
            SimpleNamespace(),
            FailingCatalogs(),
            [_key(UNLISTED, default=False), _key(LISTED, default=True)],
            frozenset({LISTED, UNLISTED}),
        )
    )
    if cancelled:
        await asyncio.sleep(0.01)
        reading.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else ConnectionError):
        await reading

    assert ended == [LISTED, UNLISTED]


async def test_openrouter_key_without_list_stays_on_roster_as_pending() -> None:
    """A pending account key stays offered without a live or public fetch."""

    key = _key(LISTED, default=True)
    key.provider = CredentialProvider.OPENROUTER
    row = MODEL_PROVIDERS["openrouter"]
    gateway = SimpleNamespace(
        list_models=AsyncMock(side_effect=AssertionError("display fetched live"))
    )
    service = ModelCatalogService({"openrouter": GatewayCatalogSource(row, gateway)})
    session = SimpleNamespace(
        info={},
        get=AsyncMock(return_value=key),
        scalar=AsyncMock(return_value=None),
        refresh=AsyncMock(),
    )

    offered = await own_key_catalogs(session, service, [key], frozenset({LISTED}))
    assert len(offered) == 1
    credential, catalog = offered[0]
    assert credential is key
    assert catalog is not None
    assert catalog.credential_id == LISTED
    assert catalog.reason is CatalogUnavailableReason.LISTING
    assert catalog.freshness is CatalogFreshness.UNAVAILABLE
    assert await credential_models_catalog(session, service, key) == catalog
    assert not credential_live_account_catalog(session, service, key)
    gateway.list_models.assert_not_awaited()


async def test_pending_openrouter_display_does_not_gate_saved_pick_admission() -> None:
    """Launch checks the key's live price and refuses a model its list lacks."""

    key = _key(LISTED, default=True)
    key.provider = CredentialProvider.OPENROUTER
    row = MODEL_PROVIDERS["openrouter"]
    now = datetime.now(UTC)
    model = CatalogModel(
        "vendor/model",
        "openrouter/vendor/model",
        "Model",
        price=ModelPrice(Decimal("0.000001"), Decimal("0.000002"), now),
    )
    catalog = ModelCatalog(
        provider=key.provider,
        credential_id=LISTED,
        endpoint="openrouter",
        freshness=CatalogFreshness.FRESH,
        models=(model,),
        observed_at=now,
        fresh_until=now + timedelta(minutes=5),
        stale_until=now + timedelta(minutes=30),
        provider_total=1,
    )
    gateway = SimpleNamespace(list_models=AsyncMock(return_value=catalog))
    session = SimpleNamespace(
        info={},
        get=AsyncMock(return_value=key),
        scalar=AsyncMock(return_value=None),
        refresh=AsyncMock(),
    )
    service = ModelCatalogService(
        {"openrouter": GatewayCatalogSource(row, gateway)}
    ).reading(StoredAccountCatalogs(session))

    pending = await credential_models_catalog(session, service, key)
    assert pending.reason is CatalogUnavailableReason.LISTING
    gateway.list_models.assert_not_awaited()
    price = await admit_own_key_price(
        session, service, row, key, model_id=model.provider_model_id
    )
    assert price.model == model
    assert price.credential_secret_ref == key.secret_ref
    ref, freshness = gateway.list_models.await_args.args
    assert ref.credential_id == LISTED
    assert freshness is FreshnessRequirement.ADMISSION_FRESH
    # A page's cut card list lets a gone pick through to here (STA-872).
    with pytest.raises(
        JobSubmissionRefused, match="model is unavailable for this credential"
    ):
        await admit_own_key_price(session, service, row, key, model_id="vendor/gone")


async def test_a_rejected_key_is_refused_rather_than_read_as_an_unreadable_list() -> (
    None
):
    """A key the provider rejects ends a retry, which keeps an old quote only when
    the list cannot be read, so the refusal is no unreadable-list error."""
    key = _key(LISTED, default=True)
    key.provider = CredentialProvider.OPENROUTER
    row = MODEL_PROVIDERS["openrouter"]
    now = datetime.now(UTC)
    rejected = ModelCatalog(
        provider=key.provider,
        credential_id=LISTED,
        endpoint="openrouter",
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        observed_at=now,
        fresh_until=now,
        stale_until=now,
        provider_total=0,
        reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
    )
    gateway = SimpleNamespace(list_models=AsyncMock(return_value=rejected))
    session = SimpleNamespace(
        info={},
        get=AsyncMock(return_value=key),
        scalar=AsyncMock(return_value=None),
        refresh=AsyncMock(),
    )
    service = ModelCatalogService(
        {"openrouter": GatewayCatalogSource(row, gateway)}
    ).reading(StoredAccountCatalogs(session))

    with pytest.raises(JobSubmissionRefused, match="rejected this API key") as refused:
        await admit_own_key_price(session, service, row, key, model_id="vendor/model")
    assert not isinstance(refused.value, OwnKeyCatalogUnreadable)


async def test_old_openrouter_stored_prices_leave_model_selectable_on_both_reads() -> (
    None
):
    """Display preserves last account prices and model availability at any age."""

    key = _key(LISTED, default=True)
    key.provider = CredentialProvider.OPENROUTER
    row = MODEL_PROVIDERS["openrouter"]
    old = datetime.now(UTC) - timedelta(hours=25)
    model = CatalogModel(
        "vendor/model",
        "openrouter/vendor/model",
        "Model",
        price=ModelPrice(Decimal("0.000001"), Decimal("0.000002"), old),
        provider="openrouter",
    )
    entry = _entry(
        models=[model_to_json(model)],
        reason=None,
        reported_version=None,
        listed_at=old,
        listed_with=str(LISTED),
    )
    held = SimpleNamespace(versions={"*": {str(LISTED): entry}}, requested=[])
    gateway = SimpleNamespace(
        list_models=AsyncMock(side_effect=AssertionError("display fetched live"))
    )
    service = ModelCatalogService({"openrouter": GatewayCatalogSource(row, gateway)})
    session = SimpleNamespace(
        info={},
        get=AsyncMock(return_value=key),
        scalar=AsyncMock(return_value=held),
        refresh=AsyncMock(),
    )

    offered = await own_key_catalogs(session, service, [key], frozenset({LISTED}))
    assert len(offered) == 1
    _, listing = offered[0]
    assert listing is not None and listing.freshness is CatalogFreshness.FRESH
    assert listing.models == (model,) and listing.models[0].available
    assert await credential_models_catalog(session, service, key) == listing
    gateway.list_models.assert_not_awaited()


async def test_a_stored_list_from_before_the_provider_field_names_its_provider() -> (
    None
):
    """The page offers a key's model no launch option without a provider, and lists
    stored before 2026-12-19 hold none."""
    key = _key(LISTED, default=True)
    row = litellm_byok_provider(CredentialProvider.OPENAI)
    assert row is not None
    now = datetime.now(UTC)
    stored = model_to_json(
        CatalogModel("gpt-6-luna", "openai/gpt-6-luna", "GPT 6 Luna")
    )
    assert "provider" not in stored
    entry = _entry(
        models=[stored],
        reason=None,
        reported_version=None,
        listed_at=now,
        listed_with=str(LISTED),
    )
    session = SimpleNamespace(
        info={},
        get=AsyncMock(return_value=key),
        scalar=AsyncMock(
            return_value=SimpleNamespace(
                versions={"*": {str(LISTED): entry}}, requested=[]
            )
        ),
    )

    listing = await StoredAccountCatalogs(session).read(row, credential_ref(key))

    assert listing is not None
    assert [model.provider for model in listing.models] == ["openai"]


@pytest.mark.parametrize("days", [None, 0, 10])
async def test_account_admission_needs_no_current_price(days: int | None) -> None:
    """Price age cannot refuse a model the account still lists."""
    key = _key(LISTED, default=True)
    key.provider = CredentialProvider.OPENROUTER
    observed = datetime.now(UTC) - timedelta(days=days or 0)
    rate = (
        ModelPrice(Decimal("0.000001"), Decimal("0.000002"), observed)
        if days is not None
        else None
    )
    listing = ModelCatalog(
        provider=key.provider,
        credential_id=key.credential_id,
        endpoint="https://openrouter.ai/api/v1",
        freshness=CatalogFreshness.FRESH,
        observed_at=datetime.now(UTC),
        fresh_until=None,
        stale_until=None,
        models=(
            CatalogModel(
                "vendor/model", "openrouter/vendor/model", "Model", price=rate
            ),
        ),
    )
    service = SimpleNamespace(own_key_catalog=AsyncMock(return_value=listing))
    quote = await admit_own_key_price(
        AsyncMock(),
        service,
        MODEL_PROVIDERS["openrouter"],
        key,
        model_id="vendor/model",
    )
    if days == 0:
        assert quote.catalog_observed_at == observed
        assert quote.input_cost_per_token == 1e-6
    else:
        assert quote.model.price is None
        assert (
            quote.input_cost_per_token is None and quote.output_cost_per_token is None
        )


async def test_admission_keeps_a_keys_row_rate_past_the_rows_window() -> None:
    """A DeepSeek key's route stores the row's rate and the day it was checked,
    never OpenRouter's (2026-12-24)."""
    key = _key(LISTED, default=True)
    key.provider = CredentialProvider.DEEPSEEK
    now = datetime.now(UTC)
    checked = (now - timedelta(days=31)).date()
    row = MODEL_PROVIDERS["deepseek"]
    row = replace(
        row,
        static_prices=tuple(
            replace(price, verified_on=checked) for price in row.static_prices
        ),
    )

    def listing(provider, credential_id, model_id, price=None):
        """A source answering with one fresh model."""
        catalog = ModelCatalog(
            provider=provider,
            credential_id=credential_id,
            endpoint=provider.value,
            freshness=CatalogFreshness.FRESH,
            models=(
                CatalogModel(model_id, f"deepseek/{model_id}", model_id, price=price),
            ),
            observed_at=now,
            fresh_until=now + timedelta(minutes=5),
            stale_until=None,
        )
        return SimpleNamespace(list_models=AsyncMock(return_value=catalog))

    other_seller = ModelPrice(Decimal("0.000000756"), Decimal("0.000001586"), now)
    service = ModelCatalogService(
        {
            "deepseek": listing(key.provider, LISTED, "deepseek-v4-pro"),
            "openrouter": listing(
                CredentialProvider.OPENROUTER,
                None,
                "deepseek/deepseek-v4-pro",
                other_seller,
            ),
        },
        {**MODEL_PROVIDERS, "deepseek": row},
    )

    quote = await admit_own_key_price(
        AsyncMock(), service, row, key, model_id="deepseek-v4-pro"
    )

    assert (quote.input_cost_per_token, quote.output_cost_per_token) == (
        1.32e-6,
        3.96e-6,
    )
    assert quote.catalog_observed_at.date() == checked
