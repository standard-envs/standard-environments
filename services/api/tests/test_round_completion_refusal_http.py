"""Completion preview refusal HTTP contracts."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ge_api.deps import get_api_config, get_current_user, get_services, get_session
from ge_api.routers import (
    custom_benchmarks,
    datasets,
    leaderboard_model_groups,
    round_completion_http,
)
from ge_api.schemas import (
    DatasetLeaderboardProgressConfigurationRead,
    DatasetLeaderboardProgressJudgeConfigurationRead,
    DatasetLeaderboardProgressRead,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.regrade import RegradeEligibilityUnavailable
from ge_api.services.round_completion import (
    CampaignHoldsRound,
    JudgeRouteRefused,
    RoundCompletion,
    RoundCompletionRefused,
    RoundRegrade,
)

ID = str(UUID(int=1))
ROUTES = [
    (f"/datasets/{ID}/leaderboard/completion", {"config_digest": "digest"}, "dataset"),
    (
        f"/custom-benchmarks/{ID}/leaderboard/completion",
        {"configuration_id": "digest", "round_number": "1"},
        "standard",
    ),
    (
        f"/custom-benchmarks/{ID}/leaderboard/model-groups/completion",
        {"model_group_id": ID, "round_number": "1"},
        "model",
    ),
    (
        f"/datasets/{ID}/leaderboard/model-groups/completion",
        {"model_group_id": ID, "round_number": "1"},
        "model",
    ),
]


def _app() -> FastAPI:
    """Mount the completion routes with isolated dependency doubles."""
    app = FastAPI()
    for router in (
        datasets.router,
        custom_benchmarks.router,
        leaderboard_model_groups.router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: object()
    app.dependency_overrides[get_session] = lambda: object()
    app.dependency_overrides[get_api_config] = lambda: SimpleNamespace(max_page_size=20)
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=SimpleNamespace(harness_versions_enabled=True), storage=None
    )
    return app


def _refuse(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    error: Exception | Callable[..., Awaitable[None]],
) -> None:
    """Raise from the first read inside the selected route's planning function."""
    monkeypatch.setattr(datasets, "publication_exists", AsyncMock(return_value=True))
    module, name = {
        "dataset": (datasets, "round_completion"),
        "standard": (custom_benchmarks, "owned_detail"),
        "model": (leaderboard_model_groups, "_owner"),
    }[target]
    monkeypatch.setattr(module, name, AsyncMock(side_effect=error))


@pytest.mark.asyncio
async def test_judge_refusal_opt_in_preserves_detail_and_default_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opt-in returns the same judge refusal as a normal response."""
    app = _app()
    _refuse(monkeypatch, "dataset", JudgeRouteRefused("no judge key"))
    path = f"/datasets/{UUID(int=1)}/leaderboard/completion"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        old = await client.get(path, params={"config_digest": "digest"})
        opted = await client.get(
            path, params={"config_digest": "digest", "include_refusal": "true"}
        )
    detail = {"reason": "no judge key", "judge_replaceable": True}
    assert old.status_code == 409
    assert old.json() == {"detail": detail}
    assert opted.status_code == 200
    assert opted.json() == {"kind": "refused", "detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "target"), ROUTES)
@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (RoundCompletionRefused("no agent key"), "no agent key"),
        (BenchmarkRevisionNotFound("revision missing"), "revision missing"),
        (
            JudgeRouteRefused("no judge key"),
            {"reason": "no judge key", "judge_replaceable": True},
        ),
        (
            CampaignHoldsRound(UUID(int=2), "held"),
            {"reason": "held", "campaign_id": str(UUID(int=2))},
        ),
    ],
)
async def test_all_completion_routes_preserve_mapped_refusals(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    params: dict[str, str],
    target: str,
    error: Exception,
    detail: object,
) -> None:
    """Every target returns unchanged details in opted-in and legacy forms."""
    _refuse(monkeypatch, target, error)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        default = await client.get(path, params=params)
        opted = await client.get(path, params={**params, "include_refusal": "true"})
    assert (default.status_code, default.json()) == (409, {"detail": detail})
    assert (opted.status_code, opted.json()) == (
        200,
        {"kind": "refused", "detail": detail},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "target"), ROUTES)
@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (HTTPException(403, "grant denied"), 403, "grant denied"),
        (HTTPException(404, "not found"), 404, "not found"),
        (HTTPException(409, "unrelated conflict"), 409, "unrelated conflict"),
        (RegradeEligibilityUnavailable("unavailable"), 503, "unavailable"),
        (TimeoutError(), 503, "round completion query exceeded its deadline"),
    ],
)
async def test_opt_in_does_not_relabel_other_errors(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    params: dict[str, str],
    target: str,
    error: Exception,
    status: int,
    detail: str,
) -> None:
    """Grant, absence, unrelated conflict and availability errors keep their status."""
    _refuse(monkeypatch, target, error)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(path, params={**params, "include_refusal": "true"})
    assert (response.status_code, response.json()) == (status, {"detail": detail})


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "target"), ROUTES)
async def test_invalid_judge_probe_remains_422(
    path: str,
    params: dict[str, str],
    target: str,
) -> None:
    """Malformed judge selectors remain validation errors on every completion route."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(
            path, params={**params, "include_refusal": "true", "judge": "invalid"}
        )
    assert response.status_code == 422
    assert response.json() == {
        "detail": "judge selector 'invalid' is not one NAME=value"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "target"), ROUTES)
async def test_opt_in_keeps_successful_plan_shape(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    params: dict[str, str],
    target: str,
) -> None:
    """An opted-in success keeps the same plan and regrade fields as the default."""
    progress = DatasetLeaderboardProgressRead(
        configuration=DatasetLeaderboardProgressConfigurationRead(
            digest="sha256:" + "a" * 64,
            model_provider="openai",
            model_name="model",
            harness="codex",
            harness_version="1.0",
            reasoning_effort="high",
            judges=[
                DatasetLeaderboardProgressJudgeConfigurationRead(
                    backend="task_default",
                    model="task_default",
                    effort="provider_default",
                    trial_count=1,
                )
            ],
        ),
        contributors=[],
        round_number=1,
        covered_task_count=1,
        older_version_task_count=0,
        task_count=2,
        latest_completed_at=datetime(2026, 12, 12, tzinfo=UTC),
        missing_task_total=1,
        missing_task_limit=20,
        missing_task_offset=0,
        missing_tasks=[],
    )
    plan = RoundCompletion(
        progress=progress,
        requests=[],
        regrades=[RoundRegrade(UUID(int=2), UUID(int=3))],
    )
    monkeypatch.setattr(datasets, "publication_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(datasets, "round_completion", AsyncMock(return_value=plan))
    monkeypatch.setattr(
        custom_benchmarks,
        "owned_detail",
        AsyncMock(
            return_value=SimpleNamespace(benchmark=object(), launch_granted=True)
        ),
    )
    monkeypatch.setattr(
        custom_benchmarks, "require_launchable", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        custom_benchmarks, "private_round_gap", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(custom_benchmarks, "complete_gap", AsyncMock(return_value=plan))
    monkeypatch.setattr(
        leaderboard_model_groups,
        "_owner",
        AsyncMock(return_value=SimpleNamespace(benchmark=None)),
    )
    monkeypatch.setattr(
        leaderboard_model_groups,
        "model_group_round_gap",
        AsyncMock(return_value=object()),
    )
    monkeypatch.setattr(
        leaderboard_model_groups, "complete_gap", AsyncMock(return_value=plan)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        default = await client.get(path, params=params)
        opted = await client.get(path, params={**params, "include_refusal": "true"})
    assert default.status_code == opted.status_code == 200
    assert default.json() == opted.json()
    assert opted.json()["progress"]["missing_task_total"] == 1
    assert opted.json()["regrades"] == [
        {"task_id": str(UUID(int=2)), "trial_id": str(UUID(int=3))}
    ]
    assert "kind" not in opted.json()


async def _ping_hides_its_cancel(*_: object, **__: object) -> None:
    """Wait until cancelled, then fail to roll back, as SQLAlchemy's ping does when the
    driver cannot send its cancel."""
    try:
        await asyncio.Event().wait()
    finally:
        raise ConnectionError("lost 10.0.0.1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "target"), ROUTES)
async def test_a_deadline_hidden_by_a_failed_rollback_answers_503(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
    params: dict[str, str],
    target: str,
) -> None:
    """The reader is told to retry, and the log names the hidden error's type alone."""
    monkeypatch.setattr(round_completion_http, "ROUND_COMPLETION_DEADLINE_SECONDS", 0)
    _refuse(monkeypatch, target, _ping_hides_its_cancel)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(path, params=params)
    assert response.status_code == 503
    assert response.json() == {"detail": "round completion query exceeded its deadline"}
    assert response.headers["Retry-After"] == "1"
    (warning,) = [r for r in caplog.records if r.name == round_completion_http.__name__]
    assert "type=ConnectionError" in warning.getMessage()
    assert "10.0.0.1" not in caplog.text


@pytest.mark.asyncio
async def test_an_error_before_the_deadline_stays_an_error() -> None:
    """A connection that breaks with time left is a fault, not a slow query."""

    async def read() -> None:
        """Lose the connection at once."""
        raise ConnectionError("lost")

    with pytest.raises(ConnectionError):
        await round_completion_http.round_read(read)


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline", [30.0, 0], ids=["time left", "deadline fired"])
async def test_a_cancel_from_outside_stays_a_cancel(
    monkeypatch: pytest.MonkeyPatch, deadline: float
) -> None:
    """A read its caller gave up on is never answered as a slow query."""
    monkeypatch.setattr(
        round_completion_http, "ROUND_COMPLETION_DEADLINE_SECONDS", deadline
    )
    waiting = asyncio.Event()

    async def read() -> None:
        """Wait, and go on waiting in the clean-up once the deadline fires."""
        try:
            if deadline:
                waiting.set()
            await asyncio.Event().wait()
        finally:
            if not deadline:
                waiting.set()
                await asyncio.Event().wait()

    asked = asyncio.create_task(round_completion_http.round_read(read))
    await asyncio.wait_for(waiting.wait(), 1)
    asked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asked
