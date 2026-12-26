"""The deployment's credential choices and safe display facts."""

from __future__ import annotations

from typing import Any, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import CredentialVaultOptions
from ge_api.schemas import CredentialOptionRead
from ge_api.services.user_cli_models import listing_groups
from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    PROXY_PROVIDERS,
    DeliveryMode,
)
from ge_core.adapters.factory import Services
from ge_core.credentials.usage import ADMIN_KEY_PROVIDERS
from ge_core.models.compute_providers import COMPUTE_DELIVERY, COMPUTE_PROVIDERS
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    credential_source_for,
    provider_display_name,
    subscription_max_concurrency_default,
)
from ge_core.models.saved_key_routes import saved_key_route
from ge_core.models.service_providers import SERVICE_DELIVERY, SERVICE_PROVIDERS
from ge_core.models.task_secrets import TASK_SECRET_DELIVERY, TASK_SECRETS

SE_KEY_PLACEHOLDER = "<your SE key>"
_CREDENTIAL_NAME_TEMPLATE = "{credential_name}"


class CredentialDisplayFact(TypedDict):
    """The allowlisted format facts for one provider and credential kind."""

    credential_source: str
    default_max_concurrency: int | None
    lists_models: bool
    gateway_env: dict[str, str] | None


def _credential_option_sort_key(option: CredentialOptionRead) -> str:
    """Sort the Settings options by their case-insensitive display label."""
    return option.label.lower()


def build_credential_options(
    *, cheaperinference_byok_enabled: bool
) -> list[CredentialOptionRead]:
    """Build the existing Settings options wire payload from provider registries."""
    by_provider: dict[str, CredentialOptionRead] = {}
    for provider in MODEL_PROVIDERS.values():
        if not provider.credential_kinds:
            continue
        if (
            provider.delivery is DeliveryMode.LITELLM_BYOK
            and not cheaperinference_byok_enabled
        ):
            continue
        current = by_provider.get(provider.credential_provider.value)
        kinds = list(
            dict.fromkeys(
                (*((current.kinds) if current else ()), *provider.credential_kinds)
            )
        )
        delivery = provider.delivery.value
        if current is not None and current.delivery != delivery:
            delivery = "multiple"
        by_provider[provider.credential_provider.value] = CredentialOptionRead(
            provider=provider.credential_provider,
            label=provider_display_name(provider.credential_provider),
            kinds=kinds,
            delivery=delivery,
        )
    for compute in COMPUTE_PROVIDERS.values():
        by_provider[compute.credential_provider.value] = CredentialOptionRead(
            provider=compute.credential_provider,
            label=provider_display_name(compute.credential_provider),
            kinds=list(compute.credential_kinds),
            delivery=COMPUTE_DELIVERY,
        )
    for service in SERVICE_PROVIDERS.values():
        by_provider[service.credential_provider.value] = CredentialOptionRead(
            provider=service.credential_provider,
            label=provider_display_name(service.credential_provider),
            kinds=list(service.credential_kinds),
            delivery=SERVICE_DELIVERY,
        )
    for row in TASK_SECRETS.values():
        current = by_provider.get(row.credential_provider.value)
        if current is None:
            by_provider[row.credential_provider.value] = CredentialOptionRead(
                provider=row.credential_provider,
                label=provider_display_name(row.credential_provider),
                kinds=list(row.kinds),
                delivery=TASK_SECRET_DELIVERY,
            )
        else:
            current.kinds = list(dict.fromkeys((*current.kinds, *row.kinds)))
    # Admin keys are offered only where Check usage has a reader for them.
    for admin_provider in ADMIN_KEY_PROVIDERS:
        offered = by_provider.get(admin_provider.value)
        if offered is not None:
            offered.kinds = list(
                dict.fromkeys((*offered.kinds, CredentialKind.ADMIN_KEY))
            )
    for family in PROXY_PROVIDERS:
        if family not in by_provider:
            by_provider[family.value] = CredentialOptionRead(
                provider=family,
                label=provider_display_name(family),
                kinds=[],
                delivery="multiple",
            )
        by_provider[family.value].kinds.append(CredentialKind.API_PROXY)
    for option in by_provider.values():
        option.task_secret_env = [
            name
            for row in TASK_SECRETS.values()
            if row.credential_provider is option.provider
            for name in row.env_names
        ]
    return sorted(by_provider.values(), key=_credential_option_sort_key)


def credential_gateway_base_url(services: Services) -> str | None:
    """The safe public gateway address Settings can show for saved API keys."""
    if (
        services.gateway_route_lifecycle is None
        or not services.settings.cheaperinference_byok_enabled
    ):
        return None
    meter = services.settings.meter
    base_url = meter.litellm_public_base_url or meter.litellm_runtime_base_url
    if base_url is None or "?" in base_url or "#" in base_url:
        return None
    try:
        parsed = urlsplit(base_url)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return base_url


def build_credential_display_facts(
    *, gateway_base_url: str | None
) -> dict[str, CredentialDisplayFact]:
    """Build safe credential format facts for every provider and legacy kind."""
    facts: dict[str, CredentialDisplayFact] = {}
    for provider in CredentialProvider:
        for kind in CredentialKind:
            route = (
                saved_key_route(UUID(int=0), provider)
                if gateway_base_url is not None and kind is CredentialKind.API_KEY
                else None
            )
            gateway_env = (
                route.client_env(
                    base_url=gateway_base_url,
                    name=_CREDENTIAL_NAME_TEMPLATE,
                    key=SE_KEY_PLACEHOLDER,
                )
                if route is not None and gateway_base_url is not None
                else None
            )
            facts[f"{provider.value}:{kind.value}"] = {
                "credential_source": credential_source_for(kind).value,
                "default_max_concurrency": (
                    subscription_max_concurrency_default(provider, kind)
                    if kind is CredentialKind.OAUTH_SUBSCRIPTION
                    else None
                ),
                "lists_models": kind is CredentialKind.API_PROXY
                or bool(listing_groups(provider, kind)),
                "gateway_env": gateway_env,
            }
    return facts


def _deployment_options_upsert(
    options: list[dict[str, Any]],
    display_facts: dict[str, CredentialDisplayFact],
) -> sa.sql.dml.Insert:
    """Build the atomic singleton upsert, updating only changed JSON values."""
    statement = pg_insert(CredentialVaultOptions).values(
        id="deployment", options=options, display_facts=display_facts
    )
    return statement.on_conflict_do_update(
        index_elements=[CredentialVaultOptions.id],
        set_={
            "options": statement.excluded.options,
            "display_facts": statement.excluded.display_facts,
        },
        where=sa.or_(
            CredentialVaultOptions.options.is_distinct_from(statement.excluded.options),
            CredentialVaultOptions.display_facts.is_distinct_from(
                statement.excluded.display_facts
            ),
        ),
    )


async def persist_deployment_credential_options(
    sessions: async_sessionmaker[AsyncSession], services: Services
) -> None:
    """Store this deployment's current option and display facts at startup."""
    options = [
        option.model_dump(mode="json")
        for option in build_credential_options(
            cheaperinference_byok_enabled=services.settings.cheaperinference_byok_enabled
        )
    ]
    display_facts = build_credential_display_facts(
        gateway_base_url=credential_gateway_base_url(services)
    )
    statement = _deployment_options_upsert(options, display_facts)
    async with sessions() as session, session.begin():
        await session.execute(statement)
