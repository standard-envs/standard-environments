"""Uploaded trace playback uses the shared projection slot after authorization."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceLane
from ge_api.services import traces
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

LANE_ID = UUID(int=1)
READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)


async def test_verified_trace_parsing_and_playback_run_inside_projection_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parsing, credential masking and fragmentation all belong to the slot work."""
    secret = "sk-proj-" + "A7b8C9d0E1f2G3h4" * 4
    data = json.dumps({"steps": [{"message": f"ready {secret}"}]}).encode()
    digest = digest_bytes(data)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = TraceLane(lane_id=LANE_ID, atif_digest=digest)
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(data)
    storage.get_prefix.return_value = data
    loads = json.loads
    playback = traces.playback_chunks
    scrub = traces.scrub
    inside_slot = False

    def parse_in_slot(content: bytes) -> object:
        """Catch JSON decoding left on the event-loop path."""
        assert inside_slot
        return loads(content)

    def playback_in_slot(document, scrubber):
        """Exercise the real fragmenter only as projection work."""
        assert inside_slot
        return playback(document, scrubber)

    def scrub_in_slot(value: str) -> str:
        """Exercise credential masking within the same projection work."""
        assert inside_slot
        return scrub(value)

    async def projection_slot(work: Callable[[], object]) -> object:
        """Run deferred work after the authorized, verified storage read."""
        nonlocal inside_slot
        session.scalar.assert_awaited_once()
        storage.stat.assert_awaited_once_with(digest)
        storage.get_prefix.assert_awaited_once_with(digest, len(data) + 1)
        inside_slot = True
        try:
            return work()
        finally:
            inside_slot = False

    slot = AsyncMock(side_effect=projection_slot)
    parser = Mock(side_effect=parse_in_slot)
    fragmenter = Mock(side_effect=playback_in_slot)
    masker = Mock(side_effect=scrub_in_slot)
    monkeypatch.setattr(traces, "run_in_projection_slot", slot, raising=False)
    monkeypatch.setattr(traces, "json", SimpleNamespace(loads=parser))
    monkeypatch.setattr(traces, "playback_chunks", fragmenter)
    monkeypatch.setattr(traces, "scrub", masker)

    metadata, chunks, _ = await traces.read_trace_lane_display(
        session, READER, storage, LANE_ID
    )

    slot.assert_awaited_once()
    parser.assert_called_once_with(data)
    fragmenter.assert_called_once()
    assert masker.call_count > 0
    assert metadata["step_count"] == 1
    assert loads(chunks[0]["content"])["message"].startswith("ready [redacted:")
    assert secret not in chunks[0]["content"]


@pytest.mark.parametrize("access", ["denied", "operator", "no_atif"])
async def test_refused_trace_never_uses_storage_or_projection_slot(
    monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    """A rejected caller or absent ATIF cannot schedule any projection work."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = (
        None
        if access == "denied"
        else TraceLane(
            lane_id=LANE_ID,
            atif_digest=None if access == "no_atif" else "sha256:" + "a" * 64,
        )
    )
    principal = (
        Principal(user_id="operator", role=Role.ADMIN)
        if access == "operator"
        else READER
    )
    storage = AsyncMock(spec=ObjectStorage)
    slot = AsyncMock()
    monkeypatch.setattr(traces, "run_in_projection_slot", slot, raising=False)

    with pytest.raises(traces.TraceNotFound):
        await traces.read_trace_lane_display(session, principal, storage, LANE_ID)

    storage.stat.assert_not_awaited()
    storage.get_prefix.assert_not_awaited()
    slot.assert_not_awaited()
    if access == "operator":
        session.scalar.assert_not_awaited()
    else:
        session.scalar.assert_awaited_once()
