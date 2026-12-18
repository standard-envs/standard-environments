"""The route the gateway's call-record callback asks when it holds no switch."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.routers import internal_gateway

TOKEN = "hook-token"
USER = "user-7"
RETIRED = "https://retired.test"


class _Lifecycle:
    """Keeps each switch written to the gateway."""

    gateway_id = "https://gateway.test"
    gateway_ids = frozenset({gateway_id, RETIRED})

    def __init__(self) -> None:
        """Start with no writes."""
        self.writes: list[tuple[str, str, bool]] = []

    async def set_record_switch(
        self, user_id: str, *, on: bool, gateway_id: str
    ) -> None:
        """Record one switch write on *gateway_id*."""
        self.writes.append((gateway_id, user_id, on))


def _services(lifecycle: Any) -> Any:
    """Core services holding the hook token, with *lifecycle* as the gateway."""
    meter = SimpleNamespace(gateway_hook_token=TOKEN)
    return SimpleNamespace(
        settings=SimpleNamespace(meter=meter), gateway_route_lifecycle=lifecycle
    )


def _session(stored: bool) -> Any:
    """A session whose user row holds *stored* as `record_gateway_calls`."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = stored
    return session


async def _ask(session: Any, lifecycle: Any, token: str) -> Any:
    """Call the route once for USER."""
    return await internal_gateway.write_record_switch(
        internal_gateway.RecordSwitchAsk(user_id=USER),
        session,
        _services(lifecycle),
        token=token,
    )


@pytest.mark.parametrize("stored", [False, True])
async def test_the_switch_is_written_as_the_owners_row_holds_it(stored: bool) -> None:
    """A gateway that lacks the switch gets the owner's stored choice, opt-out too."""
    lifecycle = _Lifecycle()

    response = await _ask(_session(stored), lifecycle, TOKEN)

    assert response.status_code == 204
    assert lifecycle.writes == [(lifecycle.gateway_id, USER, stored)]


@pytest.mark.parametrize(
    ("token", "gateway", "status"), [("wrong", True, 401), (TOKEN, False, 503)]
)
async def test_a_wrong_token_or_no_gateway_writes_nothing(
    token: str, gateway: bool, status: int
) -> None:
    """Only the gateway's token is let in, and with no gateway nothing is written."""
    lifecycle = _Lifecycle()
    session = _session(False)

    with pytest.raises(HTTPException) as refused:
        await _ask(session, lifecycle if gateway else None, token)

    assert refused.value.status_code == status
    assert lifecycle.writes == []
    session.scalar.assert_not_awaited()
