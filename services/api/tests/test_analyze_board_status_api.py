"""HTTP route and schema-parity tests for `/analyze/status` (`AnalyzeBoardStatus`)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from ge_api.deps import get_current_user, get_session
from ge_api.routers import custom_benchmarks, datasets
from ge_api.schemas import AnalyzeBoardStatus
from ge_api.services import analyze_stats
from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id="user-admin", role=Role.ADMIN)
USER = Principal(user_id="user-contrib", role=Role.CONTRIBUTOR)

SAMPLE_INVENTED_CLAIMS: dict[str, Any] = {
    "configs": [
        {
            "config": "cfg-a",
            "invented": 2,
            "assessed": 10,
            "unknown": 4,
            "rate": 0.2,
        }
    ],
    "total": {"invented": 2, "assessed": 10, "unknown": 4, "rate": 0.2},
}

SAMPLE_JUDGING: dict[str, Any] = {
    "judges": [],
    "pairs": [],
    "retest": [],
    "fleiss": None,
    "groups": [],
    "reference_agreement": [],
}


def _status_payload(*, replicated: bool) -> dict[str, Any]:
    """One full status dict shaped like `read_group_status` / `read_dataset_status`."""
    return {
        "board_id": str(uuid4()),
        "judge_board_id": str(uuid4()),
        "computed_at": datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC).isoformat(),
        "scores_updating": False,
        "scores_stale": False,
        "run_in_progress": False,
        "building": False,
        "regrades": {"regraded": 1, "graded": 14},
        "judging": SAMPLE_JUDGING,
        "invented_claims": SAMPLE_INVENTED_CLAIMS,
        "replicated": replicated,
    }


def _make_app(principal: Principal, session: Any) -> FastAPI:
    """Mount the real custom-benchmark and dataset routers with mocked deps."""
    app = FastAPI()
    app.include_router(custom_benchmarks.router)
    app.include_router(datasets.router)

    async def _user() -> Principal:
        """Return the test principal."""
        return principal

    async def _db():
        """Yield the mocked session."""
        yield session

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_session] = _db
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "replicated"),
    [(ADMIN, True), (USER, False)],
)
async def test_custom_benchmark_analyze_status_serializes_invented_claims(
    monkeypatch: pytest.MonkeyPatch, principal: Principal, replicated: bool
) -> None:
    """`GET /custom-benchmarks/{id}/analyze/status` preserves `invented_claims`."""
    benchmark_id, group_id = uuid4(), uuid4()
    payload = _status_payload(replicated=replicated)
    monkeypatch.setattr(
        custom_benchmarks,
        "owned_detail",
        AsyncMock(return_value=SimpleNamespace(benchmark=SimpleNamespace())),
    )
    monkeypatch.setattr(
        custom_benchmarks,
        "read_group_status",
        AsyncMock(return_value=payload),
    )
    app = _make_app(principal, SimpleNamespace())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/custom-benchmarks/{benchmark_id}/analyze/status",
            params={"group_id": str(group_id)},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["replicated"] is replicated
    assert body["invented_claims"] == SAMPLE_INVENTED_CLAIMS
    assert body["judging"] == SAMPLE_JUDGING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "replicated"),
    [(ADMIN, True), (USER, False)],
)
async def test_dataset_analyze_status_serializes_invented_claims(
    monkeypatch: pytest.MonkeyPatch, principal: Principal, replicated: bool
) -> None:
    """`GET /datasets/{id}/analyze/status` preserves `invented_claims`."""
    dataset_id, group_id = uuid4(), uuid4()
    payload = _status_payload(replicated=replicated)
    session = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(
        datasets,
        "read_dataset_status",
        AsyncMock(return_value=payload),
    )
    app = _make_app(principal, session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/datasets/{dataset_id}/analyze/status",
            params={"group_id": str(group_id)},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["replicated"] is replicated
    assert body["invented_claims"] == SAMPLE_INVENTED_CLAIMS
    assert body["judging"] == SAMPLE_JUDGING


@pytest.mark.asyncio
async def test_analyze_board_status_schema_covers_every_status_and_replication_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every key returned by `_status` + `_replication` is declared on the schema."""
    board_id, judge_board_id, trial_id = uuid4(), uuid4(), uuid4()
    stored = SimpleNamespace(
        board_id=board_id,
        computed_at=datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC),
        trial_ids=[trial_id],
    )
    judge = SimpleNamespace(board_id=judge_board_id, trial_ids=[trial_id])
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[uuid4()], [board_id, judge_board_id]])
    )
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "_building", AsyncMock(return_value=False))
    monkeypatch.setattr(
        analyze_stats,
        "_regrades",
        AsyncMock(return_value={"regraded": 0, "graded": 1}),
    )
    monkeypatch.setattr(
        analyze_stats, "board_judging", AsyncMock(return_value=SAMPLE_JUDGING)
    )
    monkeypatch.setattr(
        analyze_stats,
        "board_invented_claims",
        AsyncMock(return_value=SAMPLE_INVENTED_CLAIMS),
    )
    monkeypatch.setattr(
        analyze_stats, "viewer_run_keys", AsyncMock(return_value=["audience:signed_in"])
    )
    raw = await analyze_stats._status(
        session, ADMIN, stored, judge, sa.select(sa.literal(uuid4())), False
    )
    result = await analyze_stats._replication(session, ADMIN, raw)
    missing = set(result) - set(AnalyzeBoardStatus.model_fields)
    assert missing == set(), f"AnalyzeBoardStatus drops keys: {sorted(missing)}"
    validated = AnalyzeBoardStatus.model_validate(result).model_dump(mode="json")
    assert validated["invented_claims"] == SAMPLE_INVENTED_CLAIMS
    assert validated["replicated"] is True


def test_analyze_board_status_defaults_absent_invented_claims_to_none() -> None:
    """Older or partial status payloads without `invented_claims` validate to None."""
    payload = _status_payload(replicated=False)
    payload.pop("invented_claims")
    parsed = AnalyzeBoardStatus.model_validate(payload)
    assert parsed.invented_claims is None
