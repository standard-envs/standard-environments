"""Completion previews name their outcome and stage times on the api_request line."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api import performance
from ge_api.deps import (
    get_api_config,
    get_current_user,
    get_services,
    get_session,
)
from ge_api.performance import TimedFastAPI
from ge_api.routers import (
    custom_benchmarks,
    datasets,
    leaderboard_model_groups,
    round_completion_http,
)
from ge_api.routers.round_completion_http import completion_preview
from ge_api.schemas import (
    DatasetLeaderboardProgressConfigurationRead,
    DatasetLeaderboardProgressJudgeConfigurationRead,
    DatasetLeaderboardProgressRead,
)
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
COMPLETION_FIELDS = (
    "completion_outcome",
    "completion_stored_page_ms",
    "completion_gap_ms",
    "completion_source_job_ms",
    "completion_agent_credential_ms",
)


def _app() -> FastAPI:
    """Mount the completion routes with isolated dependency doubles."""
    app = TimedFastAPI()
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


def _plan() -> RoundCompletion:
    """A ready completion plan."""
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
    return RoundCompletion(
        progress=progress,
        requests=[],
        regrades=[RoundRegrade(UUID(int=2), UUID(int=3))],
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch, target: str, failure: Exception | None
) -> None:
    """Make one route's planning return a ready plan or raise *failure*."""
    plan = _plan()
    monkeypatch.setattr(datasets, "publication_exists", AsyncMock(return_value=True))
    if target == "dataset":
        if failure is not None:
            monkeypatch.setattr(
                datasets, "round_completion", AsyncMock(side_effect=failure)
            )
        else:
            monkeypatch.setattr(
                datasets, "round_completion", AsyncMock(return_value=plan)
            )
        return
    if target == "standard":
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
        if failure is not None:
            monkeypatch.setattr(
                custom_benchmarks, "complete_gap", AsyncMock(side_effect=failure)
            )
        else:
            monkeypatch.setattr(
                custom_benchmarks, "complete_gap", AsyncMock(return_value=plan)
            )
        return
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
    if failure is not None:
        monkeypatch.setattr(
            leaderboard_model_groups, "complete_gap", AsyncMock(side_effect=failure)
        )
    else:
        monkeypatch.setattr(
            leaderboard_model_groups, "complete_gap", AsyncMock(return_value=plan)
        )


def _line(caplog) -> dict:
    """The one api_request JSON line emitted in this test."""
    (record,) = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error.ge_api.performance"
        and record.message.startswith("api_request ")
    ]
    return json.loads(record.message.removeprefix("api_request "))


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "target"), ROUTES)
@pytest.mark.parametrize(
    ("failure_factory", "expected"),
    [
        (
            lambda: RoundCompletionRefused("no agent key", reason="credential"),
            "refused_credential",
        ),
        (lambda: JudgeRouteRefused("no judge key"), "refused_judge"),
        (lambda: CampaignHoldsRound(UUID(int=2), "held"), "refused_hold"),
        (None, "ready"),
    ],
    ids=("credential", "judge", "hold", "ready"),
)
async def test_each_completion_preview_logs_outcome_and_stage_fields(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    path: str,
    params: dict[str, str],
    target: str,
    failure_factory,
    expected: str,
) -> None:
    """Every completion route records its outcome and all four stage fields."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    failure = None if failure_factory is None else failure_factory()
    _wire(monkeypatch, target, failure)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(path, params={**params, "include_refusal": "true"})
    assert response.status_code == 200
    line = _line(caplog)
    assert line["completion_outcome"] == expected
    for field in COMPLETION_FIELDS[1:]:
        assert isinstance(line[field], (int, float))
        assert line[field] >= 0


@pytest.mark.asyncio
async def test_a_default_409_completion_refusal_logs_the_same_outcome(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
) -> None:
    """The legacy 409 path records the same fixed refusal class as the opt-in."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    _wire(
        monkeypatch,
        "dataset",
        RoundCompletionRefused("no agent key", reason="credential"),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/datasets/{ID}/leaderboard/completion",
            params={"config_digest": "digest"},
        )
    assert response.status_code == 409
    line = _line(caplog)
    assert line["completion_outcome"] == "refused_credential"


@pytest.mark.asyncio
async def test_a_deadline_hidden_by_another_error_logs_as_a_deadline(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
) -> None:
    """The outcome names the deadline that fired, not the error its clean-up raised."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    monkeypatch.setattr(round_completion_http, "ROUND_COMPLETION_DEADLINE_SECONDS", 0)

    async def read(*_: object, **__: object) -> None:
        """Wait for the deadline, then fail in the clean-up."""
        try:
            await asyncio.Event().wait()
        finally:
            raise ConnectionError("lost")

    monkeypatch.setattr(datasets, "publication_exists", read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/datasets/{ID}/leaderboard/completion",
            params={"config_digest": "digest"},
        )
    assert response.status_code == 503
    assert _line(caplog)["completion_outcome"] == "refused_deadline"


@pytest.mark.asyncio
async def test_a_request_that_is_not_a_completion_preview_has_no_completion_fields(
    caplog,
) -> None:
    """Ordinary requests keep the existing api_request shape."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    app = TimedFastAPI()

    @app.get("/plain")
    async def plain() -> dict[str, bool]:
        """Answer a plain request with no completion work."""
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/plain")
    assert response.status_code == 200
    line = _line(caplog)
    assert not set(COMPLETION_FIELDS) & set(line)


@pytest.mark.asyncio
async def test_a_completion_preview_records_its_stage_times(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
) -> None:
    """A refusal after staged work keeps those stage times on the api_request line."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    ticks = iter(range(0, 1000))

    def clock() -> float:
        """Return a pinned increasing tick in milliseconds."""
        return next(ticks) / 1000.0

    monkeypatch.setattr(performance, "perf_counter", clock)
    app = TimedFastAPI()

    @app.get("/completion")
    async def completion() -> dict[str, bool]:
        """Time one stored-page stage and one gap stage, then return a refusal."""
        with performance.measure_stage("completion_stored_page_ms"):
            pass
        with performance.measure_stage("completion_gap_ms"):
            pass

        async def read() -> RoundCompletion:
            """Refuse with a credential class."""
            raise RoundCompletionRefused("no agent key", reason="credential")

        await completion_preview(read, include_refusal=True)
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/completion")
    assert response.status_code == 200
    line = _line(caplog)
    assert line["completion_outcome"] == "refused_credential"
    assert line["completion_stored_page_ms"] >= 1
    assert line["completion_gap_ms"] >= 1


def _tick_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin performance.measure_stage to a clock advancing 10 ms per read."""
    ticks = iter(range(0, 100000, 10))

    def clock() -> float:
        """Return the next pinned tick in milliseconds."""
        return next(ticks) / 1000.0

    monkeypatch.setattr(performance, "perf_counter", clock)


@pytest.mark.asyncio
async def test_the_real_gap_page_stages_land_on_the_request_timings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored-page fallback times both the stored read and the fold/live gap read."""
    from ge_api.services import round_completion

    _tick_clock(monkeypatch)
    benchmark = SimpleNamespace(benchmark_id=UUID(int=9), owner_id="owner")
    principal = SimpleNamespace(user_id="owner")
    session = SimpleNamespace(scalars=AsyncMock(return_value=iter([])))
    monkeypatch.setattr(
        round_completion, "stored_leaderboard_page", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(round_completion, "_fold_answers", AsyncMock(return_value=True))
    monkeypatch.setattr(
        round_completion, "benchmark_read_evidence", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(round_completion, "benchmark_leaderboard", AsyncMock())
    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        await round_completion._gap_page(session, principal, benchmark, None, None)
    finally:
        performance._timings.reset(token)
    assert timings.completion_stored_page_ms >= 9
    assert timings.completion_gap_ms >= 9


@pytest.mark.asyncio
async def test_a_stored_hit_times_the_page_and_leaves_the_gap_stage_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settled stored page answers without a fold/live gap read."""
    from ge_api.services import round_completion

    _tick_clock(monkeypatch)
    stored = SimpleNamespace(
        building=False,
        scores_updating=False,
        scores_stale=False,
        task_keys=["task"],
        items=[],
        incomplete=[],
        with_scored=lambda items, keys: "stored",
    )
    benchmark = SimpleNamespace(benchmark_id=UUID(int=9), owner_id="owner")
    principal = SimpleNamespace(user_id="owner")
    monkeypatch.setattr(
        round_completion, "stored_leaderboard_page", AsyncMock(return_value=stored)
    )
    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        result = await round_completion._gap_page(
            SimpleNamespace(), principal, benchmark, None, None
        )
    finally:
        performance._timings.reset(token)
    assert result == "stored"
    assert timings.completion_stored_page_ms >= 9
    assert timings.completion_gap_ms == 0


@pytest.mark.asyncio
async def test_the_real_model_gap_page_times_both_stages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model-group gap page records the same stored and fold/live stages."""
    from ge_api.services import round_completion

    _tick_clock(monkeypatch)
    owner = SimpleNamespace(
        benchmark=None, principal=SimpleNamespace(user_id="reader"), owner_id=uuid4()
    )
    context = SimpleNamespace(owner=owner)
    monkeypatch.setattr(
        round_completion, "setup_families", lambda _: {"k": str(uuid4())}
    )
    monkeypatch.setattr(
        round_completion, "_stored_model_page", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(round_completion, "_fold_answers", AsyncMock(return_value=True))
    monkeypatch.setattr(
        round_completion, "_read_evidence", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(round_completion, "model_group_page", AsyncMock())
    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        await round_completion._model_gap_page(SimpleNamespace(), context)
    finally:
        performance._timings.reset(token)
    assert timings.completion_stored_page_ms >= 9
    assert timings.completion_gap_ms >= 9


@pytest.mark.asyncio
async def test_the_real_source_job_and_credential_stages_land_on_timings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_source_job and _agent_credential each time their own call under the request."""
    from ge_api.services import round_completion

    _tick_clock(monkeypatch)
    empty = SimpleNamespace(all=lambda: [])
    session = SimpleNamespace(
        execute=AsyncMock(return_value=empty),
        scalars=AsyncMock(return_value=[]),
        get=AsyncMock(return_value=None),
    )
    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        with pytest.raises(RoundCompletionRefused) as raised:
            await round_completion._source_job(
                session, SimpleNamespace(user_id="reader"), frozenset({"digest"})
            )
        assert raised.value.reason == "source"
        monkeypatch.setattr(round_completion, "_agent_source", lambda _: None)
        assert await round_completion._agent_credential(
            session, SimpleNamespace(user_id="reader"), "codex", SimpleNamespace(), None
        ) == (None, [])
    finally:
        performance._timings.reset(token)
    assert timings.completion_source_job_ms >= 9
    assert timings.completion_agent_credential_ms >= 9


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RoundCompletionRefused("x", reason="credential"), "refused_credential"),
        (JudgeRouteRefused("x"), "refused_judge"),
        (CampaignHoldsRound(UUID(int=2), "x"), "refused_hold"),
        (TimeoutError(), "refused_deadline"),
        (RuntimeError("boom"), "error"),
    ],
    ids=("credential", "judge", "hold", "deadline", "error"),
)
def test_the_outcome_classes_are_fixed_labels(
    exc: BaseException, expected: str
) -> None:
    """Outcome labels come from exception classes, never messages or ids."""
    from ge_api.routers.round_completion_http import _refusal_outcome

    assert _refusal_outcome(exc) == expected
