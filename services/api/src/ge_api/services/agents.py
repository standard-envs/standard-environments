"""Resolve Harbor's native roster against one caller's credential metadata."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.adapters.harbor_roster import native_agent_definitions
from ge_api.schemas import AgentModelCatalogRead, AgentRosterRead
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    unusable_reason,
)
from ge_api.settings import CredentialModelCatalog
from ge_core.models.agent_roster import (
    CREDENTIALLESS_NATIVE_AGENTS,
    AgentAvailability,
    ModelCatalogState,
)
from ge_core.models.credential import RUNNABLE_HEALTH, credential_source_for

__all__ = ["list_agent_roster"]


async def list_agent_roster(
    session: AsyncSession,
    *,
    user_id: str,
    model_catalogs: Sequence[CredentialModelCatalog] = (),
) -> list[AgentRosterRead]:
    credentials = await list_credentials(session, user_id=user_id)
    catalog_by_credential_path = {
        (catalog.provider, catalog.kind): catalog for catalog in model_catalogs
    }
    rows: list[AgentRosterRead] = []

    for definition in native_agent_definitions():
        provider = definition.credential_provider
        candidates = [
            credential
            for credential in credentials
            if provider is not None
            and credential.provider is provider
            and credential.kind in definition.credential_kinds
        ]
        runnable = [
            credential
            for credential in candidates
            if credential_health(credential) in RUNNABLE_HEALTH
        ]

        state = AgentAvailability.UNAVAILABLE
        reason: str | None
        satisfying_id: UUID | None = None
        satisfying_source = None
        model_catalog_state = definition.model_catalog_state
        # Selectable names are credential-derived, never inferred from the
        # runtime definition or historical trials. Until exactly one runnable
        # credential proves a catalog key, the public list stays empty.
        model_choices: list[str] = []

        if definition.error is not None:
            reason = f"Pinned Harbor cannot load this agent ({definition.error})."
        elif definition.name in CREDENTIALLESS_NATIVE_AGENTS:
            state = AgentAvailability.AVAILABLE
            reason = None
        elif provider is None or not definition.credential_kinds:
            reason = (
                "Pinned Harbor does not declare one supported credential provider "
                "for this agent; provider-selectable models are not offered until "
                "their credential path can be proven."
            )
        elif len(runnable) == 1:
            selected = runnable[0]
            state = AgentAvailability.AVAILABLE
            reason = None
            satisfying_id = selected.credential_id
            satisfying_source = credential_source_for(selected.kind)
            catalog = catalog_by_credential_path.get((selected.provider, selected.kind))
            if catalog is not None:
                model_catalog_state = ModelCatalogState.CREDENTIAL_DERIVED
                model_choices = list(catalog.choices)
        elif len(runnable) > 1:
            reason = (
                f"More than one usable {provider.value} credential can run this "
                "agent; choose one explicitly when submitting."
            )
        elif len(candidates) == 1:
            credential = candidates[0]
            reason = unusable_reason(credential, credential_health(credential))
        else:
            kinds = " or ".join(kind.value for kind in definition.credential_kinds)
            reason = (
                f"Add a usable {provider.value} {kinds} credential to run this agent."
            )

        rows.append(
            AgentRosterRead(
                name=definition.name,
                state=state,
                credential_provider=provider,
                credential_kinds=list(definition.credential_kinds),
                satisfying_credential_id=satisfying_id,
                satisfying_credential_source=satisfying_source,
                reason=reason,
                model_catalog=AgentModelCatalogRead(
                    state=model_catalog_state,
                    choices=model_choices,
                ),
            )
        )
    return rows
