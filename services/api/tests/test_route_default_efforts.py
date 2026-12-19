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
    """A default request with no log takes the level its route froze with."""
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
    """A named level, a route stating none, or no configuration records no level."""
    assert await _route_default_efforts(_session(default), evaluated, job) == ()  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "expected"),
    [(["medium"], ("medium",)), ([], ("max",)), (None, ("max",))],
)
async def test_a_regrade_takes_its_source_runs_logged_level_before_the_route(
    source: list[str] | None, expected: tuple[str, ...]
) -> None:
    """A regrade records the level its source trial logged; with none, its route's."""
    session = AsyncMock()
    session.scalar.side_effect = [source, "max"]
    evaluated = ({"reasoning_effort": PROVIDER_DEFAULT}, "sha256:x")

    assert (
        await _route_default_efforts(session, evaluated, uuid4(), uuid4()) == expected
    )
