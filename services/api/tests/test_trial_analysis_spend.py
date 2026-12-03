"""The spend ceiling on queueing a trial analysis: checked on every route, and
required of every caller."""

from __future__ import annotations

from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from trial_analysis_enqueue_support import (
    ESTIMATE,
    _admission,
    _enqueue,
    _gateway_scene,
    _proof,
    _registry,
    _scene,
)
from trial_analysis_support import USER

from ge_api.services.trial_analysis import enqueue_trial_analysis
from ge_core.ports.meter import CeilingDecision, SpendRefused


@pytest.mark.parametrize(
    "make_scene",
    [
        pytest.param(_scene, id="no-gateway"),
        pytest.param(lambda: _gateway_scene(credential_id=uuid4()), id="byok"),
        pytest.param(lambda: _gateway_scene(), id="platform"),
    ],
)
async def test_a_meter_checks_the_estimate_and_a_refusal_queues_nothing(
    monkeypatch, make_scene
) -> None:
    """On every route the spend ceiling is checked on the estimate before the route is
    admitted or any row is added, and its refusal reaches the caller."""
    admission = _admission(monkeypatch)
    meter = object()
    admission.ceiling.side_effect = SpendRefused(
        CeilingDecision(allowed=False, estimated_usd=ESTIMATE, reason="over budget")
    )
    scene = make_scene()

    with pytest.raises(SpendRefused, match="over budget"):
        await _enqueue(
            scene,
            meter=meter,
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
            catalogs=object(),
        )

    admission.ceiling.assert_awaited_once_with(
        meter, user_id=USER, estimated_usd=ESTIMATE
    )
    admission.byok.assert_not_called()
    admission.retry.assert_not_called()
    assert scene.events == []


async def test_an_analysis_cannot_be_queued_without_a_meter(monkeypatch) -> None:
    """A call without a meter is a TypeError, so no analysis is queued unmetered."""
    admission = _admission(monkeypatch)
    scene = _scene()

    with pytest.raises(TypeError, match="meter"):
        await enqueue_trial_analysis(  # type: ignore[call-arg]
            cast(AsyncSession, scene.session),
            scene.trial,
            agent=None,
            model=None,
            credential_id=None,
            submitted_by=USER,
            environment="gcpbatch",
        )

    admission.ceiling.assert_not_called()
    assert scene.events == []
