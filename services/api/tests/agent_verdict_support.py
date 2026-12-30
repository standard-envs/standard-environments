"""Shared fixtures for the stored-verdict tests (STA-224)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    EndpointModel,
    ModelEndpoint,
    UserCredential,
)
from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services.agent_verdict_rows import VerdictRow
from ge_api.services.agents import ViewerRosterReads
from ge_api.services.judge_catalogs import JudgeCatalogProjection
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


def _reads() -> ViewerRosterReads:
    """Deployment reads with no network: an inert OpenRouter gateway, no registry."""
    return ViewerRosterReads(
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


def _statements(session: Any) -> list[Any]:
    """Every statement the fake session ran, in order."""
    return [call.args[0] for call in session.execute.await_args_list]


def _params(statement: Any) -> dict[str, Any]:
    """A statement's bound values as PostgreSQL would receive them."""
    return statement.compile(dialect=postgresql.dialect()).params


def _sql(statement: Any) -> str:
    """A statement as PostgreSQL would receive it."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _rebuild_session(
    role: str | None,
    held: object,
    stored: list[tuple],
    *,
    account: bool = True,
    heartbeats: Sequence[tuple[Any, datetime | None]] = (),
    held_cards: object = None,
    picks: Sequence[tuple[str | None, Any]] = (),
    cards: Sequence[tuple[str, dict[str, Any]]] = (),
    judges: Sequence[tuple] = (),
) -> Any:
    """A session answering the role, the account's key-share lock (gone unless
    *account*), the relays' locked *heartbeats*, the held marks and the stored rows."""
    ran: list[str] = []
    answers: dict[str, Sequence[tuple]] = {
        "FROM model_endpoints": heartbeats,
        "FROM agent_verdict_viewers": [(held, held_cards)],
        "FROM user_plugin_picks": picks,
        "FROM agent_pick_cards": cards,
        "FROM judge_sources": judges,
    }

    async def scalar(statement: Any) -> object:
        """Answer the role, or the account's lock."""
        sql = _sql(statement)
        ran.append(sql)
        if "FOR KEY SHARE" in sql:
            return "viewer" if account else None
        return role

    async def execute(statement: Any) -> Any:
        """Answer each read by the table it reads, else the stored verdicts."""
        sql = _sql(statement)
        ran.append(sql)
        rows = next((rows for table, rows in answers.items() if table in sql), stored)
        result = MagicMock()
        result.all.return_value = list(rows)
        result.one_or_none.return_value = next(iter(rows), None)
        return result

    session = MagicMock()
    session.ran = ran
    session.scalar = AsyncMock(side_effect=scalar)
    session.execute = AsyncMock(side_effect=execute)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.refresh = AsyncMock()
    return session


def _built_rows(
    monkeypatch, rows: list[VerdictRow], *, stub_judges: bool = True
) -> None:
    """Serve *rows* as the viewer's verdicts and an empty vault."""

    async def built(_session, _reads, _user_id, _role, **_options):
        """The rows this rebuild built."""
        return rows

    async def nothing(_session, *, user_id):
        """No credentials or endpoints."""
        return []

    monkeypatch.setattr(rows_service, "viewer_verdicts", built)
    monkeypatch.setattr(rows_service, "list_credentials", nothing)
    monkeypatch.setattr(rows_service, "list_endpoints", nothing)
    if stub_judges:
        monkeypatch.setattr(
            rows_service,
            "build_judge_catalogs",
            AsyncMock(return_value=JudgeCatalogProjection({}, {}, frozenset())),
        )
