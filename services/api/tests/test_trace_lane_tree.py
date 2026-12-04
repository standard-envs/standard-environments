"""Trace group JSON preserves parent links without a nesting-depth limit."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from ge_api.db.tables import TraceGroupStatus, TraceLane, TraceSource
from ge_api.routers import traces
from ge_core.ports.identity import Principal, Role

GROUP_ID = UUID(int=10001)
FOLDER_ID = UUID(int=10002)
NOW = datetime(2026, 12, 4, 12, 34, 56, tzinfo=UTC)
PRINCIPAL = Principal(user_id="reader", role=Role.CONTRIBUTOR)


def _lane(lane_id: int, parent_id: int | None, depth: int) -> TraceLane:
    """Supply stored lane fields without constructing database rows."""
    return cast(
        TraceLane,
        SimpleNamespace(
            lane_id=UUID(int=lane_id),
            group_id=GROUP_ID,
            parent_lane_id=UUID(int=parent_id) if parent_id is not None else None,
            agent_id='agent "é"\\\n',
            harness="codex",
            event_count=depth + 1,
            started_at=NOW,
            ended_at=None,
            depth=depth,
            native_digest="sha256:" + "a" * 64,
            atif_digest="sha256:" + "b" * 64,
        ),
    )


async def _group_bytes(
    monkeypatch: pytest.MonkeyPatch, lanes: list[TraceLane]
) -> bytes:
    """Render a direct handler result through its normal JSON response path."""
    group = SimpleNamespace(
        group_id=GROUP_ID,
        folder_id=FOLDER_ID,
        label='Team "é"\\\n',
        source=TraceSource.CODEX,
        status=TraceGroupStatus.READY,
        failure=None,
        uploaded_at=NOW,
        byte_count=180,
        lane_count=len(lanes),
        upload_manifest_digest="sha256:" + "c" * 64,
    )
    read = AsyncMock(return_value=(group, lanes))
    monkeypatch.setattr(traces.trace_service, "read_trace_group", read)
    session = AsyncMock(spec=AsyncSession)

    result = await traces.get_trace_group(
        principal=PRINCIPAL, session=session, group_id=GROUP_ID
    )

    read.assert_awaited_once_with(session, PRINCIPAL, GROUP_ID)
    response = (
        result
        if isinstance(result, Response)
        else JSONResponse(jsonable_encoder(result))
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    return bytes(response.body)


def _group_fields(lane_count: int) -> dict[str, Any]:
    """Spell out the public group fields independently of production projection."""
    return {
        "group_id": str(GROUP_ID),
        "folder_id": str(FOLDER_ID),
        "label": 'Team "é"\\\n',
        "source": "codex",
        "status": "ready",
        "failure": None,
        "uploaded_at": "2026-12-04T12:34:56Z",
        "byte_count": 180,
        "lane_count": lane_count,
    }


def _lane_fields(lane_id: int, parent_id: int | None, depth: int) -> dict[str, Any]:
    """Spell out every public scalar field and its JSON representation."""
    return {
        "lane_id": str(UUID(int=lane_id)),
        "group_id": str(GROUP_ID),
        "parent_lane_id": str(UUID(int=parent_id)) if parent_id is not None else None,
        "agent_id": 'agent "é"\\\n',
        "harness": "codex",
        "event_count": depth + 1,
        "started_at": "2026-12-04T12:34:56Z",
        "ended_at": None,
        "depth": depth,
    }


async def test_deep_trace_group_serializes_and_decodes_every_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5,000-lane chain survives projection, JSON writing and independent decoding."""
    levels = 5000
    lanes = [_lane(index + 1, index or None, index) for index in range(levels)]

    body = await _group_bytes(monkeypatch, list(reversed(lanes)))

    text = body.decode("utf-8")
    decoder = json.JSONDecoder()
    root_marker = ',"lanes":['
    position = text.index(root_marker)
    group, end = decoder.raw_decode(text[:position] + "}")
    assert end == position + 1
    assert group == _group_fields(levels)
    position += len(root_marker)
    child_marker = ',"children":['
    for depth in range(levels):
        child_position = text.index(child_marker, position)
        header = text[position:child_position] + "}"
        lane, end = decoder.raw_decode(header)
        assert end == len(header)
        assert lane == _lane_fields(depth + 1, depth or None, depth)
        position = child_position + len(child_marker)
    assert text[position:] == "]}" * (levels + 1)


async def test_branched_trace_group_preserves_json_fields_order_and_reachable_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep sorted roots and siblings in JSON and omit orphaned cycles."""
    lanes = [
        _lane(5, 3, 2),
        _lane(4, 1, 1),
        _lane(2, None, 0),
        _lane(3, 1, 1),
        _lane(1, None, 0),
        _lane(6, 99, 1),
        _lane(7, 8, 1),
        _lane(8, 7, 2),
        _lane(9, 7, 2),
        _lane(10, 10, 1),
    ]
    lanes[1].agent_id = None
    lanes[1].started_at = None
    lanes[1].ended_at = NOW
    leaf = {**_lane_fields(5, 3, 2), "children": []}
    child = {**_lane_fields(3, 1, 1), "children": [leaf]}
    sibling = {
        **_lane_fields(4, 1, 1),
        "agent_id": None,
        "started_at": None,
        "ended_at": "2026-12-04T12:34:56Z",
        "children": [],
    }
    expected = {
        **_group_fields(10),
        "lanes": [
            {**_lane_fields(1, None, 0), "children": [child, sibling]},
            {**_lane_fields(2, None, 0), "children": []},
        ],
    }

    body = await _group_bytes(monkeypatch, lanes)

    assert json.loads(body) == expected
    assert body == JSONResponse(expected).body
