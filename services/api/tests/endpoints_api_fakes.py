"""Shared in-memory fakes and factories for self-hosted endpoint router unit tests."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from starlette.requests import Request

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.routers import endpoints
from ge_api.schemas import EndpointModelRead, EndpointRead
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, gateway_alias
from ge_core.ports.identity import Principal, Role


class _FakeSession:
    """In-memory AsyncSession recording commit/rollback order and failures."""

    def __init__(self, *, commit_error: BaseException | None = None) -> None:
        """Initialize an empty commit/rollback recorder."""
        self.events: list[str] = []
        self._commit_error = commit_error

    async def commit(self) -> None:
        """Record commit or raise the injected failure."""
        self.events.append("commit")
        if self._commit_error is not None:
            raise self._commit_error

    async def rollback(self) -> None:
        """Record rollback."""
        self.events.append("rollback")


class _FakeSecrets:
    """In-memory secret store recording deletions and optional delete errors."""

    def __init__(self, *, fail_refs: set[str] | None = None) -> None:
        """Initialize the deleted-refs log and optional failing sentinel set."""
        self.deleted: list[str] = []
        self._fail_refs = fail_refs or set()

    async def delete(self, ref: str) -> None:
        """Delete a secret ref or fail for configured sentinel refs."""
        if ref in self._fail_refs:
            raise RuntimeError(f"boom deleting {ref}")
        self.deleted.append(ref)


def _principal(user_id: str = "contrib-1") -> Principal:
    """Return a contributor principal for router handler calls."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def _request(**state: object) -> Request:
    """Build a minimal Starlette Request whose app.state exposes *state*."""
    app = SimpleNamespace(state=SimpleNamespace(**state))
    return Request({"type": "http", "app": app})


def _services(
    *,
    secrets: _FakeSecrets | None = None,
    proxy: object | None = None,
    settings: object | None = None,
) -> SimpleNamespace:
    """Build a lightweight CoreServices stand-in with endpoint attrs."""
    return SimpleNamespace(
        secrets=secrets or _FakeSecrets(),
        settings=settings or SimpleNamespace(name="cfg"),
        litellm_proxy=proxy or SimpleNamespace(base_url="http://proxy.test"),
    )


def _endpoint_row(
    *,
    endpoint_id: UUID | None = None,
    user_id: str = "contrib-1",
    label: str = "Local Box",
    access: EndpointAccess = EndpointAccess.RELAY,
    status_value: EndpointStatus = EndpointStatus.CONNECTED,
    public_url: str | None = None,
    connector_secret_ref: str | None = "secret-conn",
    upstream_key_secret_ref: str | None = "secret-up",
) -> ModelEndpoint:
    """Build a detached ModelEndpoint ORM row without database state."""
    return ModelEndpoint(
        endpoint_id=endpoint_id or uuid4(),
        user_id=user_id,
        label=label,
        access=access,
        public_url=public_url,
        status=status_value,
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        last_seen_at=datetime(2026, 11, 1, 1, tzinfo=UTC),
        anthropic_dialect=False,
        connector_secret_ref=connector_secret_ref,
        upstream_key_secret_ref=upstream_key_secret_ref,
        models=[],
        slot=None,
    )


def _model_row(endpoint: ModelEndpoint, *, alias: str | None = None) -> EndpointModel:
    """Build a detached EndpointModel ORM row with a production-shaped alias."""
    row = EndpointModel(
        model_id="qwen-coder",
        display_name="Qwen Coder",
        gateway_alias=alias or gateway_alias(endpoint.endpoint_id, "qwen-coder"),
        seen_at=endpoint.created_at,
        loaded=True,
        quantization_unrecognized=True,
    )
    endpoint.models = [row]
    return row


def _spy_endpoint_read(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[ModelEndpoint, str | None, EndpointRead]]:
    """Patch `endpoints._read` to capture serialized rows and secret refs."""
    captured: list[tuple[ModelEndpoint, str | None, EndpointRead]] = []

    def fake_read(row: ModelEndpoint) -> EndpointRead:
        """Record *row* plus its upstream ref and return a distinct EndpointRead."""
        serialized = EndpointRead(
            endpoint_id=uuid4(),
            label=f"serialized-{len(captured)}",
            access=EndpointAccess.RELAY,
            server_kind=None,
            public_url=None,
            relay_port=None,
            has_upstream_key=row.upstream_key_secret_ref is not None,
            anthropic_dialect=False,
            status=EndpointStatus.CONNECTED,
            created_at=datetime(2026, 11, 1, tzinfo=UTC),
            last_seen_at=None,
            last_probe_at=None,
            revoked_at=None,
        )
        captured.append((row, row.upstream_key_secret_ref, serialized))
        return serialized

    monkeypatch.setattr(endpoints, "_read", fake_read)
    return captured


def _spy_model_read(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[EndpointModel, ModelEndpoint, EndpointModelRead]]:
    """Patch `endpoints.endpoint_model_read` to record args and return sentinels."""
    captured: list[tuple[EndpointModel, ModelEndpoint, EndpointModelRead]] = []

    def fake_model_read(
        row: EndpointModel, endpoint: ModelEndpoint
    ) -> EndpointModelRead:
        """Record (*row*, *endpoint*) and return a distinct EndpointModelRead."""
        serialized = EndpointModelRead(
            model_id=f"model-{len(captured)}",
            display_name=f"Model {len(captured)}",
            gateway_alias=f"alias-{len(captured)}",
            harbor_model_name=f"openai/alias-{len(captured)}",
            seen_at=datetime(2026, 11, 1, tzinfo=UTC),
            loaded=False,
            supports_tools=None,
            supports_vision=None,
            supports_reasoning=None,
            model_format=None,
            context_length=None,
            training_context_length=None,
            native_context_length=None,
            parallel_slots=None,
            parameter_count=None,
            size_bytes=None,
            quantization=None,
            declared_quantization=None,
            quantization_unrecognized=False,
            speculative_decoding=None,
            server_build=None,
            judge_certified=False,
            judge_certified_at=None,
            judge_certification_reason=None,
            judge_error=None,
            disappeared_at=None,
        )
        captured.append((row, endpoint, serialized))
        return serialized

    monkeypatch.setattr(endpoints, "endpoint_model_read", fake_model_read)
    return captured


async def _ret(value):
    """Awaitable helper returning *value* for terse monkeypatches."""
    return value


async def _raise(exc: BaseException):
    """Awaitable helper raising *exc* for terse monkeypatches."""
    raise exc
