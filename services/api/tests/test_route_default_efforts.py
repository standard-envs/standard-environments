"""A run that named no reasoning level records the default its route froze with."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services.evaluation_config import PROVIDER_DEFAULT, UnrecordedReason
from ge_api.services.results import _route_default_efforts


def _session(default: str | None) -> AsyncMock:
    """A session whose route lookup answers *default*."""
    session = AsyncMock()
    session.scalar.return_value = default
    return session


@pytest.mark.asyncio
async def test_a_default_request_takes_the_routes_stated_default() -> None:
    session = _session("max")
    evaluated = ({"reasoning_effort": PROVIDER_DEFAULT, "harness": "pi"}, "sha256:x")

    assert await _route_default_efforts(session, evaluated, uuid4()) == ("max",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evaluated", "default", "job"),
    [
        (({"reasoning_effort": "low"}, "sha256:x"), "max", uuid4()),
        (({"reasoning_effort": PROVIDER_DEFAULT}, "sha256:x"), None, uuid4()),
        (({"reasoning_effort": PROVIDER_DEFAULT}, "sha256:x"), "max", None),
        (UnrecordedReason.REGRADE_SOURCE_UNPROVEN, "max", uuid4()),
    ],
)
async def test_a_named_level_a_silent_route_or_no_configuration_records_nothing(
    evaluated: object, default: str | None, job: object
) -> None:
    assert await _route_default_efforts(_session(default), evaluated, job) == ()  # type: ignore[arg-type]
