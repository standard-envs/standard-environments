"""Per-user upload slots: one user's keys cannot hold every upload reader."""

from __future__ import annotations

from typing import get_type_hints

import pytest
from fastapi import HTTPException

from ge_api.deps import upload_slot
from ge_api.routers import analyses, bundles, rounds, skill2env, skill_overlays, task_qa
from ge_core.ports.identity import Principal, Role


def _principal(user_id: str) -> Principal:
    """A contributor with only an id, which is all the slot reads."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


async def test_a_user_holds_at_most_two_uploads_whatever_the_key():
    """The cap is per user id, so several keys of one user share it."""
    alice, bob = _principal("alice"), _principal("bob")
    first, second = upload_slot(alice), upload_slot(alice)
    await anext(first)
    await anext(second)
    with pytest.raises(HTTPException) as refused:
        await anext(upload_slot(alice))
    assert refused.value.status_code == 429
    other = upload_slot(bob)
    await anext(other)
    for held in (first, second, other):
        await held.aclose()
    again = upload_slot(alice)
    await anext(again)
    await again.aclose()


@pytest.mark.parametrize(
    "endpoint",
    [
        bundles.ingest,
        analyses.publish_analysis,
        rounds.publish_round_analysis,
        skill2env.uploaded_source,
        skill_overlays.upload_skill_overlay,
        task_qa.prepare_refinement,
        task_qa.refinement_decision,
    ],
    ids=[
        "bundles",
        "analyses",
        "round-analyses",
        "skill2env-sources",
        "skill-overlays",
        "skill-refinement-prepare",
        "skill-refinement-decision",
    ],
)
def test_every_streaming_upload_route_takes_a_slot(endpoint):
    """Every route that streams a large body holds a slot while it does."""
    hints = get_type_hints(endpoint, include_extras=True)
    calls = [
        getattr(meta, "dependency", None)
        for hint in hints.values()
        for meta in getattr(hint, "__metadata__", ())
    ]
    assert upload_slot in calls
