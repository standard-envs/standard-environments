"""Mocked unit tests for registering one endpoint: no per-user count refuses it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.db.tables import ModelEndpoint
from ge_api.services import endpoints
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

_PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"


def _session(live_rows: int) -> Mock:
    """A session that would answer a count of the owner's live rows with *live_rows*."""
    session = Mock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.scalar = AsyncMock(return_value=live_rows)
    return session


def _settings(tmp_path) -> Any:
    """Relay settings that pass every relay precondition of the insert."""
    ca = tmp_path / "ca.pem"
    ca.write_text(_PEM, encoding="utf-8")
    return SimpleNamespace(
        relay=SimpleNamespace(
            enabled=True,
            public_host="relay.example.com",
            public_port=7000,
            tls_ca_file=str(ca),
            port_range="20000-20010",
        )
    )


@pytest.mark.parametrize("access", list(EndpointAccess))
async def test_an_owner_holding_sixteen_live_endpoints_can_register_another(
    access: EndpointAccess, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 17th live endpoint of one owner is inserted, relay and public alike."""
    monkeypatch.setattr(endpoints, "allocate_slot", AsyncMock(return_value=20001))
    store = SimpleNamespace(put=AsyncMock(return_value="secret-ref"))
    session = _session(live_rows=16)
    row = ModelEndpoint(
        endpoint_id=uuid4(),
        user_id="owner-1",
        label="seventeenth",
        access=access,
        status=EndpointStatus.PENDING,
    )

    inserted, bundle = await endpoints._insert_endpoint(
        session,
        store,
        _settings(tmp_path),
        row,
        access=access,
        local_port=8080,
        public_url="https://models.example.com/v1",
    )

    assert inserted is row
    session.add.assert_called_once_with(row)
    assert (bundle is not None) is (access is EndpointAccess.RELAY)
    session.scalar.assert_not_called()
    assert not any(
        "advisory" in str(call.args[0]) for call in session.execute.call_args_list
    )
