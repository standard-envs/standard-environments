"""Shared fixtures for the stored-verdict tests (STA-224)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from ge_api.db.tables import (
    EndpointModel,
    ModelEndpoint,
    UserCredential,
)
from ge_api.services.agent_verdict_rows import VerdictReads
from ge_api.testing import InertOpenRouterGateway
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.config import IdentityBackend
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

DEFINITIONS = Path(__file__).parent / "fixtures/native_agent_definitions.json"
NOW = datetime(2026, 12, 3, 18, tzinfo=UTC)


def _settings(*, local: bool = False) -> Any:
    """The core settings fields a verdict reads, outside a local dev-header stack."""
    return SimpleNamespace(
        cheaperinference_byok_enabled=True,
        harness_versions_enabled=True,
        is_local_environment=local,
        identity=SimpleNamespace(backend=IdentityBackend.OIDC),
    )


def _reads() -> VerdictReads:
    """Deployment reads with no network: an inert OpenRouter gateway, no registry."""
    return VerdictReads(
        catalogs=build_model_catalog_service(InertOpenRouterGateway()),
        registry=HarnessRegistryView.unavailable("not built in tests"),
        settings=_settings(),
        model_catalogs=(),
        gateway_available=True,
    )


def _credential(provider: CredentialProvider, kind: CredentialKind, age: int) -> Any:
    """A live credential row as the vault stores it."""
    return UserCredential(
        credential_id=uuid4(),
        user_id="viewer",
        provider=provider,
        kind=kind,
        label=f"{provider.value} {kind.value}",
        secret_ref=f"ref-{age}",
        fingerprint="fp",
        hint="…abcd",
        is_default=False,
        created_at=NOW - timedelta(days=age),
        last_used_at=None,
        expires_at=None,
        revoked_at=None,
    )


def _endpoint(
    access: EndpointAccess, probed: timedelta, *, at: datetime = NOW, **overrides: Any
) -> Any:
    """A connected endpoint probed *probed* before *at*, holding one listed model."""
    endpoint = ModelEndpoint(
        **{
            "endpoint_id": uuid4(),
            "user_id": "viewer",
            "label": "box",
            "access": access,
            "status": EndpointStatus.CONNECTED,
            "last_probe_at": at - probed,
            "last_seen_at": at,
            "revoked_at": None,
            **overrides,
        }
    )
    endpoint.models = [
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id="m",
            gateway_alias="self-hosted/m",
            display_name="M",
            disappeared_at=None,
        )
    ]
    return endpoint


def _native_definitions() -> tuple[NativeAgentDefinition, ...]:
    """Every native harness as Harbor discovery listed it on 2026-12-04, without
    its opaque model connection, so the test needs no Harbor import."""
    return tuple(
        NativeAgentDefinition(
            name=row["name"],
            credential_provider=(
                CredentialProvider(row["credential_provider"])
                if row["credential_provider"]
                else None
            ),
            credential_kinds=tuple(CredentialKind(k) for k in row["credential_kinds"]),
            model_catalog_state=ModelCatalogState(row["model_catalog_state"]),
            error=row["error"],
            discovery_fallback=row["discovery_fallback"],
        )
        for row in json.loads(DEFINITIONS.read_text())
    )
