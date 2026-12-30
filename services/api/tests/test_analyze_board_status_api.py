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
from fastapi import FastAPI, HTTPException

from ge_api.deps import get_current_user, get_session
from ge_api.routers import custom_benchmarks, datasets
from ge_api.schemas import AnalyzeBoardStatus
from ge_api.services import analyze_stats, observability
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


@pytest.fixture(params=["custom-benchmarks", "datasets"])
def saved_setup(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Mount a visible saved setup with mocked rows and SQL visibility."""
    source = request.param
    owner_id, setup_id, trial_id, run_id = uuid4(), uuid4(), uuid4(), uuid4()
    dataset = source == "datasets"
    settings = SimpleNamespace(
        custom_benchmark_id=None if dataset else owner_id,
        dataset_id=owner_id if dataset else None,
        kind="public" if dataset else "custom",
        created_by=ADMIN.user_id,
    )
    stored = SimpleNamespace(trial_ids=[trial_id], run_group_ids=[run_id], task_ids=[])
    rows = {
        datasets.CanonicalDatasetPublication: SimpleNamespace(),
        analyze_stats.LeaderboardModelSettings: settings,
        analyze_stats.SETUP_KINDS["dataset" if dataset else "benchmark"].table: stored,
    }

    def get(table: type, key: object) -> object:
        """Return only the publication, this setup and its matching board."""
        expected = (
            owner_id if table is datasets.CanonicalDatasetPublication else setup_id
        )
        return rows.get(table) if key == expected else None

    session = SimpleNamespace(
        get=AsyncMock(side_effect=get), scalars=AsyncMock(return_value=[run_id])
    )
    benchmark = SimpleNamespace(
        benchmark_id=owner_id,
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
    )
    monkeypatch.setattr(
        custom_benchmarks, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(
        custom_benchmarks,
        "owned_detail",
        AsyncMock(return_value=SimpleNamespace(benchmark=benchmark)),
    )
    # A private benchmark has no stored grant here, so both reads take the checked path.
    monkeypatch.setattr(
        analyze_stats, "_public_status", AsyncMock(return_value=(None, False))
    )
    monkeypatch.setattr(analyze_stats, "_public_document", AsyncMock(return_value=None))
    monkeypatch.setattr(
        analyze_stats,
        "_authorized_status",
        AsyncMock(return_value=(None, False, [])),
    )
    monkeypatch.setattr(
        analyze_stats, "_authorized_document", AsyncMock(return_value=None)
    )
    invisible = AsyncMock(return_value=True)
    monkeypatch.setattr(observability, "_any_inaccessible", invisible)
    read_status = AsyncMock(
        return_value={**_status_payload(replicated=False), "judge_board_id": None}
    )
    monkeypatch.setattr(analyze_stats, "_status", read_status)
    monkeypatch.setattr(
        analyze_stats,
        "_replication",
        AsyncMock(side_effect=lambda _session, _principal, status, **_kw: status),
    )
    return SimpleNamespace(
        app=_make_app(USER, session),
        source=source,
        path=f"/{source}/{owner_id}/analyze",
        params={"settings_id": str(setup_id)},
        session=session,
        invisible=invisible,
        trial_id=trial_id,
        settings=settings,
        read_status=read_status,
    )


@pytest.mark.asyncio
async def test_visible_setup_trial_denial_can_be_read_as_a_refusal(
    saved_setup: SimpleNamespace,
) -> None:
    """Only opt-in status reads can carry the existing trial refusal in HTTP 200."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        legacy = await client.get(
            f"{saved_setup.path}/status", params=saved_setup.params
        )
        opt_in = await client.get(
            f"{saved_setup.path}/status",
            params={**saved_setup.params, "include_refusal": "true"},
        )
    assert legacy.status_code == 404
    assert legacy.json() == {"detail": "Trials unavailable"}
    assert opt_in.status_code == 200
    assert opt_in.json() == {"kind": "refused", "detail": "Trials unavailable"}
    assert saved_setup.invisible.await_count == 2
    for check in saved_setup.invisible.await_args_list:
        session, principal, members = check.args
        assert session is saved_setup.session
        assert principal == USER
        assert members == {saved_setup.trial_id}
    saved_setup.read_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_setup_board_and_new_trials_keep_the_legacy_refusal(
    saved_setup: SimpleNamespace,
) -> None:
    """The other setup reads keep their 404 even if given the status flag."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        for suffix in ("", "/new-trials"):
            response = await client.get(
                f"{saved_setup.path}{suffix}",
                params={**saved_setup.params, "include_refusal": "true"},
            )
            assert response.status_code == 404
            assert response.json() == {"detail": "Trials unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_setup", ["custom-benchmarks"], indirect=True)
async def test_visible_custom_setup_can_report_a_hidden_covered_run(
    saved_setup: SimpleNamespace,
) -> None:
    """A readable trial still leaves the setup refused if its run is hidden."""
    saved_setup.invisible.return_value = False
    saved_setup.session.scalars.return_value = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"{saved_setup.path}/status",
            params={**saved_setup.params, "include_refusal": "true"},
        )
    assert response.status_code == 200
    assert response.json() == {"kind": "refused", "detail": "Trials unavailable"}
    saved_setup.session.scalars.assert_awaited_once()
    saved_setup.read_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_opt_in_does_not_change_a_readable_setup_status(
    saved_setup: SimpleNamespace,
) -> None:
    """Allowed setup statuses carry the same board fields with either query."""
    saved_setup.invisible.return_value = False
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        default = await client.get(
            f"{saved_setup.path}/status", params=saved_setup.params
        )
        opted_in = await client.get(
            f"{saved_setup.path}/status",
            params={**saved_setup.params, "include_refusal": "true"},
        )
    assert default.status_code == opted_in.status_code == 200
    assert default.json() == opted_in.json()
    assert (
        opted_in.json()["board_id"] == saved_setup.read_status.return_value["board_id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404, 503])
async def test_saved_setup_status_leaves_independent_http_errors_alone(
    saved_setup: SimpleNamespace, status_code: int
) -> None:
    """An independent error keeps its status even if it has the same detail."""
    saved_setup.invisible.return_value = False
    saved_setup.read_status.side_effect = HTTPException(
        status_code, "Trials unavailable"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"{saved_setup.path}/status",
            params={**saved_setup.params, "include_refusal": "true"},
        )
    assert response.status_code == status_code
    assert response.json() == {"detail": "Trials unavailable"}


@pytest.mark.asyncio
async def test_opt_in_cannot_disclose_hidden_or_missing_setup(
    saved_setup: SimpleNamespace,
) -> None:
    """The setup read rule still runs before a stored board enters authorization."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        missing = await client.get(
            f"{saved_setup.path}/status",
            params={"settings_id": str(uuid4()), "include_refusal": "true"},
        )
        if saved_setup.source == "datasets":
            saved_setup.settings.kind = "custom"
        else:
            saved_setup.settings.custom_benchmark_id = uuid4()
        hidden = await client.get(
            f"{saved_setup.path}/status",
            params={**saved_setup.params, "include_refusal": "true"},
        )
    for response in (missing, hidden):
        assert response.status_code == 404
        assert response.json() == {"detail": "no such model setup"}
    saved_setup.invisible.assert_not_awaited()


@pytest.mark.asyncio
async def test_analyze_status_opt_in_leaves_an_ordinary_group_error(
    saved_setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Group statistics keep their legacy error even with the same reason."""
    if saved_setup.source == "datasets":
        monkeypatch.setattr(
            datasets,
            "read_dataset_status",
            AsyncMock(side_effect=HTTPException(404, "Trials unavailable")),
        )
    else:
        monkeypatch.setattr(
            custom_benchmarks,
            "read_group_status",
            AsyncMock(
                side_effect=analyze_stats.AnalyzeStatsUnavailable("Trials unavailable")
            ),
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=saved_setup.app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"{saved_setup.path}/status",
            params={"group_id": str(uuid4()), "include_refusal": "true"},
        )
    assert response.status_code == 404
    assert response.json() == {"detail": "Trials unavailable"}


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
        custom_benchmarks, "load_owned", AsyncMock(return_value=SimpleNamespace())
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
        "view_parts_digest",
        AsyncMock(return_value='v1:b:["board"]=abc'),
    )
    monkeypatch.setattr(analyze_stats, "visible_grades", AsyncMock(return_value=[]))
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
    assert validated["parts_digest"] == 'v1:b:["board"]=abc'


def test_format_parts_digest_covers_first_view_deferred_and_whole_board_cells() -> None:
    """First-view `v1:` changes whenever `["board"]`, `["tasks"]` or judge moves;
    legacy `w1:` hashes every document part so a cells-only edit moves it too."""
    from ge_api.services import analyze_parts

    base = {
        "tasks": [{"task": "a/t1", "org": "a", "name": "t1", "case": None}],
        "cells": [
            {
                "config": "c0",
                "task": "a/t1",
                "key": "wall_seconds",
                "mean": 10.0,
                "n": 1,
                "lo": 10.0,
                "hi": 10.0,
                "sd": 0.0,
            }
        ],
        "task_field": [{"key": "wall_seconds", "task": "a/t1", "median": 10.0}],
        "tool_names": [{"config": "c0", "kind": "tool", "name": "bash", "calls": 1}],
        "stats": {"pairs": []},
    }
    p1 = [(p.part, p.digest) for p in analyze_parts.split(base)]
    changed_deferred = {
        **base,
        "tool_names": [{"config": "c0", "kind": "tool", "name": "bash", "calls": 2}],
    }
    p2 = [(p.part, p.digest) for p in analyze_parts.split(changed_deferred)]
    v1 = analyze_parts.format_parts_digest(p1, [('["board"]', "j1")], whole=False)
    v2 = analyze_parts.format_parts_digest(p2, [('["board"]', "j1")], whole=False)
    v1_j2 = analyze_parts.format_parts_digest(p1, [('["board"]', "j2")], whole=False)
    assert v1 is not None and v1.startswith("v1:") and v2 != v1 and v1_j2 != v1

    w1 = analyze_parts.format_parts_digest(
        [('["board"]', "b1"), ('["cells","c0","a/t1"]', "c1"), ('["stale"]', "m1")],
        [('["board"]', "j1")],
        whole=True,
    )
    w1_same = analyze_parts.format_parts_digest(
        [('["board"]', "b1"), ('["cells","c0","a/t1"]', "c1"), ('["stale"]', "m2")],
        [('["board"]', "j1")],
        whole=True,
    )
    w2_cell = analyze_parts.format_parts_digest(
        [('["board"]', "b1"), ('["cells","c0","a/t1"]', "c2")],
        [('["board"]', "j1")],
        whole=True,
    )
    assert w1 is not None and w1.startswith("w1:") and w1 == w1_same and w2_cell != w1
    assert analyze_parts.format_parts_digest([], whole=False) is None


@pytest.mark.asyncio
async def test_view_parts_digest_fast_path_for_first_view_and_whole_for_legacy() -> (
    None
):
    """Modern boards with `first_view` take one query (`v1:`); legacy boards without
    `first_view` fall back to hashing all document parts (`w1:`)."""
    from ge_api.services import analyze_parts

    board_id, judge_id = uuid4(), uuid4()
    modern = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [
                    SimpleNamespace(
                        board_id=board_id,
                        part='["board"]',
                        digest="bd1",
                        has_first_view=True,
                    ),
                    SimpleNamespace(
                        board_id=board_id,
                        part='["tasks"]',
                        digest="td1",
                        has_first_view=False,
                    ),
                    SimpleNamespace(
                        board_id=judge_id,
                        part='["board"]',
                        digest="jd1",
                        has_first_view=False,
                    ),
                ]
            )
        )
    )
    got = await analyze_parts.view_parts_digest(modern, board_id, judge_id)
    assert got == 'v1:b:["board"]=bd1|b:["tasks"]=td1|j:["board"]=jd1'
    modern.execute.assert_awaited_once()

    legacy = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    all=lambda: [
                        SimpleNamespace(
                            board_id=board_id,
                            part='["board"]',
                            digest="bd1",
                            has_first_view=False,
                        )
                    ]
                ),
                SimpleNamespace(
                    all=lambda: [
                        SimpleNamespace(part='["board"]', digest="bd1"),
                        SimpleNamespace(part='["cells","c0","a/t1"]', digest="cd1"),
                    ]
                ),
            ]
        )
    )
    got_whole = await analyze_parts.view_parts_digest(legacy, board_id, None)
    assert got_whole == analyze_parts.format_parts_digest(
        [('["board"]', "bd1"), ('["cells","c0","a/t1"]', "cd1")], whole=True
    )
    assert legacy.execute.await_count == 2


def test_analyze_board_status_defaults_absent_invented_claims_to_none() -> None:
    """Older or partial status payloads without `invented_claims` validate to None."""
    payload = _status_payload(replicated=False)
    payload.pop("invented_claims")
    parsed = AnalyzeBoardStatus.model_validate(payload)
    assert parsed.invented_claims is None
