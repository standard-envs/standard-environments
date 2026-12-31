"""Exercise ranked HTTP search against a synthetic pair and simulated SQL rows."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from test_search_v2_query import _metric, _pair, _parent, _row, _sessions

from ge_api.main import create_app
from ge_api.services import search_v2_query
from ge_api.services.search_v2_reader import SearchV2Holder
from ge_api.settings import ApiSettings
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import IdentitySettings

_PATHS = ("/search/benchmarks", "/search/tasks")
_VIEWER = {"X-Dev-User": "dev-contributor"}
_PARENTS = (_parent(1, "mail"), _parent(2, "tools"))
_ROWS = [
    _row(10, "mail", app_slugs=["post"]),
    _row(
        11,
        "mail",
        app_slugs=["post"],
        document={"mcp": {"servers": [{"name": "inbox"}]}},
        assigned=["domain:finance_accounting"],
        category="Tool & API Use",
        difficulty="easy",
    ),
    _row(12, "calendar", app_slugs=["events"]),
]
_EDGES = [(1, 0), (2, 1), (2, 2)]


@pytest.fixture
def app() -> FastAPI:
    """Use optional authentication without the local default account."""
    settings = ApiSettings(
        zero_enabled=False,
        zero_signing_secret=SecretStr("x" * 32),
        search_cursor_signing_secret=None,
    )
    api = create_app(settings)
    identity = IdentitySettings(dev_default_user_id=None)
    api.state.services = SimpleNamespace(
        settings=SimpleNamespace(identity=identity),
        identity=DevHeaderIdentity(identity),
        runner=None,
        runners={},
    )
    api.state.sessionmaker = _sessions(_PARENTS, _ROWS, _EDGES, medians={11: 10})
    return api


@pytest.fixture(scope="module")
async def pair(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[SearchV2Holder]:
    """Share the immutable synthetic indexes while each test gets fresh permissions."""
    root = tmp_path_factory.mktemp("search-http")
    async with _pair(root, _PARENTS, _ROWS, _EDGES) as holder:
        yield holder


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Make requests through the mounted routes and cache middleware."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


@pytest.mark.parametrize("path", _PATHS)
async def test_missing_or_empty_reader(
    app: FastAPI, client: httpx.AsyncClient, path: str, tmp_path: Path
) -> None:
    """An unavailable pair must not look like a successful search with no hits."""
    missing = await client.get(path)
    assert missing.status_code == 503
    assert missing.json()["detail"]["code"] == "search_unavailable"
    holder = SearchV2Holder(LocalFileStorage(tmp_path / "cas"), tmp_path / "read")
    app.state.search_v2_holder = holder
    try:
        empty = await client.get(path)
        assert empty.status_code == 503
        assert empty.json()["detail"]["code"] == "search_unavailable"
    finally:
        await holder.close()


@pytest.mark.parametrize("path", _PATHS)
async def test_signing_unavailable(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder, path: str
) -> None:
    """A loaded pair needs a configured signing secret even on the first page."""
    app.state.search_v2_holder = pair
    for secret in (None, SecretStr("short")):
        app.state.api_settings.zero_signing_secret = secret
        response = await client.get(path)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "search_unavailable"


@pytest.mark.parametrize("path", _PATHS)
async def test_search_key_without_zero(
    app: FastAPI,
    client: httpx.AsyncClient,
    pair: SearchV2Holder,
    path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search cursor works without Zero and survives adding a different Zero key."""
    monkeypatch.setenv("GE_API_SEARCH_CURSOR_SIGNING_SECRET", "s" * 32)
    settings = ApiSettings(zero_enabled=False, zero_signing_secret=None)
    app.state.api_settings = settings
    app.state.search_v2_holder = pair
    first = await client.get(path, params={"q": "mail", "limit": 1})
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]
    assert cursor
    settings.zero_signing_secret = SecretStr("z" * 32)
    second = await client.get(path, params={"q": "mail", "cursor": cursor})
    assert second.status_code == 200
    assert len(second.json()["items"]) == 1
    assert second.json()["items"] != first.json()["items"]
    settings.search_cursor_signing_secret = SecretStr("short")
    assert (await client.get(path)).status_code == 503


@pytest.mark.parametrize("path", _PATHS)
async def test_viewer_bound_pages(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder, path: str
) -> None:
    """Reject altered tokens, viewer changes and revoked continuation pages."""
    app.state.search_v2_holder = pair
    invalid = await client.get(path, headers={"X-Dev-User": "unknown"})
    assert invalid.status_code == 401
    params = {"q": "mail", "limit": "1"}
    first = await client.get(path, params=params, headers=_VIEWER)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "private, no-store"
    page = first.json()
    assert page["total"] == 2 and len(page["items"]) == 1
    assert page["facets"]["apps"] == {"post": 2}
    assert page["revision"]["binding"]["access_generation"] == 3
    assert page["revision"]["binding"]["content_generation"] == 7
    cursor = page["next_cursor"]
    assert cursor
    continuation = {**params, "cursor": cursor}
    last = await client.get(path, params=continuation, headers=_VIEWER)
    assert last.status_code == 200
    assert last.json()["next_cursor"] is None
    assert last.json()["items"] != page["items"]
    if path == "/search/benchmarks":
        assert page["items"][0]["reason"]["kind"] == "exact"
        assert last.json()["items"][0]["reason"]["kind"] == "member"
    visitor = await client.get(path, params=continuation)
    assert visitor.status_code == 409
    assert visitor.json()["detail"]["code"] == "stale_cursor"
    for token in ("bad", cursor[:-1] + ("0" if cursor[-1] != "0" else "1")):
        bad = await client.get(
            path, params={**params, "cursor": token}, headers=_VIEWER
        )
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "invalid_cursor"
    settings = app.state.api_settings
    original = settings.zero_signing_secret
    settings.zero_signing_secret = SecretStr("y" * 32)
    rotated = await client.get(path, params=continuation, headers=_VIEWER)
    assert rotated.status_code == 400
    settings.zero_signing_secret = original
    app.state.sessionmaker = _sessions(_PARENTS, _ROWS[:1], _EDGES[:1], access=4)
    stale = await client.get(path, params=continuation, headers=_VIEWER)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_cursor"
    fresh = (await client.get(path, params=params, headers=_VIEWER)).json()
    assert fresh["total"] == 1
    assert fresh["facets"]["apps"] == {"post": 1}
    assert fresh["facets"]["mcps"] == {}


async def test_filtered_drill_down(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder
) -> None:
    """Repeated values union on one axis and intersect across axes on a pinned task."""
    app.state.search_v2_holder = pair
    filters = (
        "q=mail&app_slug=post&app_slug=events&mcp=inbox&domain=finance_accounting"
        "&capability=tool_api_use&difficulty=easy&min_runtime_sec=10&max_runtime_sec=10"
    )
    benchmarks = await client.get(f"/search/benchmarks?{filters}")
    assert benchmarks.status_code == 200
    page = benchmarks.json()
    assert page["total"] == 1
    hit = page["items"][0]
    assert hit["dataset_id"] == str(UUID(int=2))
    assert (hit["matching_task_count"], hit["visible_member_count"]) == (1, 2)
    scoped = f"/search/tasks?{filters}&dataset_id="
    tasks = (await client.get(scoped + hit["dataset_id"])).json()
    assert tasks["total"] == 1
    assert tasks["items"][0]["task_id"] == str(UUID(int=11))
    assert tasks["items"][0]["runtime"]["median_seconds"] == 10
    expected = {
        "name": "sample-11",
        "title": "mail",
        "apps": ["post"],
        "mcps": ["inbox"],
        "declared_difficulty": "easy",
        "benchmark_id": str(UUID(int=2)),
        "benchmark_name": "studio/tools",
    }
    assert {key: tasks["items"][0].get(key) for key in expected} == expected
    assert (
        tasks["facets"]
        == page["facets"]
        == {
            "apps": {"post": 1},
            "mcps": {"inbox": 1},
            "domains": {"finance_accounting": 1},
            "capabilities": {"tool_api_use": 1},
            "difficulty": {"easy": 1},
            "empirical_difficulty": {},
            "runtime": {"10.0": 1},
        }
    )
    assert (await client.get(scoped + str(UUID(int=1)))).json()["total"] == 0


@pytest.mark.parametrize("path", _PATHS)
async def test_validate_search_page(client: httpx.AsyncClient, path: str) -> None:
    """Reject unusable page sizes and invalid durations at the HTTP boundary."""
    for query in ("limit=0", "min_runtime_sec=-1", "max_runtime_sec=inf"):
        response = await client.get(f"{path}?{query}")
        assert response.status_code == 422


@pytest.mark.parametrize("path", _PATHS)
async def test_empirical_audience_and_cursor(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder, path: str
) -> None:
    """A shared pair must serve separate task bands, summaries and continuations."""
    app.state.search_v2_holder = pair
    app.state.sessionmaker = _sessions(
        _PARENTS,
        _ROWS,
        _EDGES,
        metrics={
            "public": [_metric(_ROWS[0], "easy", 3), _metric(_PARENTS[0], "easy", 3)],
            "signed_in": [
                _metric(_ROWS[0], "hard", 7),
                _metric(_ROWS[1], "medium", 8),
                _metric(_PARENTS[0], "medium", 9),
            ],
        },
    )
    public = (await client.get(f"{path}?q=mail")).json()
    assert public["facets"].get("empirical_difficulty") == {"easy": 1}
    assert public["facets"]["runtime"] == {"3.0": 1}
    assert public["items"][0]["empirical_metrics"]["mean_score"] == 0.8
    assert public["items"][1]["empirical_metrics"] is None
    params = f"{path}?q=mail&limit=1&empirical_difficulty=hard"
    assert (await client.get(params)).json()["total"] == 0
    first = await client.get(f"{params}&empirical_difficulty=medium", headers=_VIEWER)
    page = first.json()
    assert page["total"] == 2
    assert page["facets"]["empirical_difficulty"] == {"hard": 1, "medium": 1}
    assert page["facets"]["runtime"] == {"7.0": 1, "8.0": 1}
    summary = page["items"][0]["empirical_metrics"]
    assert summary["source"] == "internal_ge" and summary["model_count"] == 2
    if path == "/search/benchmarks":
        assert summary["difficulty_band"] == "medium"
        assert summary["typical_runtime_sec"] == 9
        assert summary["scored_task_count"] == summary["total_task_count"] == 1
    else:
        assert summary["difficulty_band"] == "hard"
        assert summary["strongest_score"] == summary["weakest_score"] == 0.2
    cursor = page["next_cursor"]
    resume = f"{path}?q=mail&cursor={cursor}&empirical_difficulty=medium"
    same = await client.get(
        f"{resume}&empirical_difficulty=hard&empirical_difficulty=medium",
        headers=_VIEWER,
    )
    assert same.status_code == 200
    assert same.json()["next_cursor"] is None
    changed = await client.get(f"{path}?q=mail&cursor={cursor}", headers=_VIEWER)
    assert changed.status_code == 409
    assert changed.json()["detail"]["code"] == "stale_cursor"


async def test_omit_display_metrics_for_signed_in_benchmarks(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder
) -> None:
    """Zero hydration skips the publication lookup without changing rank or paging."""
    app.state.search_v2_holder = pair
    app.state.sessionmaker = _sessions(
        _PARENTS,
        _ROWS,
        _EDGES,
        metrics={
            "public": [_metric(_PARENTS[0], "easy", 3)],
            "signed_in": [
                _metric(_PARENTS[0], "medium", 9),
                _metric(_ROWS[0], "hard", 7),
            ],
        },
    )
    url = "/search/benchmarks?q=mail&limit=1"
    opt_in = url + "&omit_display_metrics=true"
    public = (await client.get(url)).json()
    assert public["items"][0]["empirical_metrics"]["mean_score"] == 0.8
    assert (await client.get(opt_in)).json() == public
    full = (await client.get(url, headers=_VIEWER)).json()
    assert full["items"][0]["empirical_metrics"]["mean_score"] == 0.5
    assert full["facets"]["empirical_difficulty"] == {"hard": 1}
    assert full["total"] == 2 and full["next_cursor"]
    explicit = await client.get(url + "&omit_display_metrics=false", headers=_VIEWER)
    assert explicit.json() == full
    with patch.object(
        search_v2_query,
        "load_benchmark_search_metrics_for_audience",
        wraps=search_v2_query.load_benchmark_search_metrics_for_audience,
    ) as load:
        page = (await client.get(opt_in, headers=_VIEWER)).json()
        full["items"][0]["empirical_metrics"] = None
        assert page == full
        last = await client.get(
            opt_in + "&cursor=" + page["next_cursor"], headers=_VIEWER
        )
        assert last.json()["items"][0]["dataset_id"] == str(UUID(int=2))
        load.assert_not_called()
    tasks = "/search/tasks?q=mail"
    original = (await client.get(tasks, headers=_VIEWER)).json()
    assert original["items"][0]["empirical_metrics"]["mean_score"] == 0.2
    assert (
        await client.get(tasks + "&omit_display_metrics=true", headers=_VIEWER)
    ).json() == original


@pytest.mark.parametrize("path", _PATHS)
async def test_each_filter_limits_results(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder, path: str
) -> None:
    """Dropping a filter would include a task or its parent on the wrong evidence."""
    app.state.search_v2_holder = pair
    for query in (
        "app_slug=events",
        "mcp=other",
        "domain=other",
        "capability=other",
        "difficulty=hard",
        "empirical_difficulty=hard",
        "min_runtime_sec=11",
        "max_runtime_sec=9",
    ):
        response = await client.get(f"{path}?q=mail&{query}")
        assert response.status_code == 200
        assert response.json()["total"] == 0


async def test_task_display_across_publications(
    app: FastAPI, client: httpx.AsyncClient, pair: SearchV2Holder
) -> None:
    """Honor a scoped parent and return one stable global label or no label."""
    app.state.search_v2_holder = pair
    app.state.sessionmaker = _sessions(_PARENTS, _ROWS, [(2, 0), (1, 0), (2, 1)])
    first = (await client.get("/search/tasks?q=mail&limit=1")).json()
    assert first["total"] == 2
    hit = first["items"][0]
    assert hit["task_id"] == str(UUID(int=10))
    assert hit.get("benchmark_id") == str(UUID(int=1))
    assert hit["benchmark_name"] == "studio/mail"
    scoped = await client.get(f"/search/tasks?dataset_id={UUID(int=2)}")
    assert [
        (item["name"], item["benchmark_id"], item["benchmark_name"])
        for item in scoped.json()["items"]
    ] == [(f"sample-{i}", str(UUID(int=2)), "studio/tools") for i in (10, 11)]
    other = (await client.get("/search/tasks?q=calendar")).json()["items"][0]
    assert other["benchmark_id"] is None and other["benchmark_name"] is None
    assert other["apps"] == ["events"] and other["declared_difficulty"] is None
