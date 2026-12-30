"""Leaderboard query filters over authorized stored pages, shared with Zero's tests."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from leaderboard_sort_support import RECORDED

from ge_api import deps
from ge_api.db.tables import CustomBenchmark
from ge_api.leaderboard_model_schemas import LeaderboardModelRow
from ge_api.routers import custom_benchmarks, datasets, leaderboard_model_groups
from ge_api.services import dataset_groups, leaderboard_sort, stored_leaderboard
from ge_api.services import leaderboard_model_groups as models
from ge_api.services.evaluation_config import team_lineup
from ge_cli_core.team import TEAM_HARNESS
from ge_core.ports.identity import Principal, Role

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "team_leaderboard_facets.json").read_text()
)["page"]
OWNER, GROUP = uuid4(), uuid4()
CUSTOM = f"/custom-benchmarks/{OWNER}/leaderboard"
DATASET = f"/datasets/{OWNER}/leaderboard"
SAVED = f"{DATASET}/groups/{GROUP}/leaderboard"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Expose the six GETs with a stored page and no database or login."""
    app = FastAPI()
    for module in (custom_benchmarks, datasets, leaderboard_model_groups):
        app.include_router(module.router)
    page = json.loads(RECORDED.read_text())
    items = [
        {**page["items"][0], **row, "configuration_id": str(row["rank"])}
        for row in GOLDEN["items"]
    ]
    page.update(
        benchmark_id=str(OWNER),
        group_id=str(GROUP),
        workflows=GOLDEN["workflows"],
        workflow_enriched=True,
        items=items,
        total=len(items),
        offset=0,
        incomplete=[],
    )
    stored = SimpleNamespace(
        board_id=uuid4(),
        page_id=uuid4(),
        page=page,
        task_ids=[],
        trial_ids=[],
        run_group_ids=[],
        named_run_group_ids=[],
        page_trial_ids=None,
    )
    result = SimpleNamespace(one_or_none=lambda: (page, datetime.now(UTC), {}))
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_current_user] = lambda: Principal(
        user_id="owner", role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[deps.get_optional_user] = lambda: None
    app.dependency_overrides[deps.get_api_config] = lambda: SimpleNamespace(
        max_page_size=50
    )
    benchmark = CustomBenchmark(benchmark_id=OWNER, owner_id="owner")
    detail = SimpleNamespace(benchmark=benchmark)
    monkeypatch.setattr(
        custom_benchmarks, "owned_detail", AsyncMock(return_value=detail)
    )
    listing = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    group = SimpleNamespace(group_id=GROUP)
    monkeypatch.setattr(stored_leaderboard, "benchmark_owner", lambda _: listing)
    monkeypatch.setattr(stored_leaderboard, "saved_groups", lambda _: [group])
    monkeypatch.setattr(stored_leaderboard, "marks_of", AsyncMock(return_value={}))
    flagged = AsyncMock(return_value=(stored, (False, False)))
    monkeypatch.setattr(stored_leaderboard, "_flagged_row", flagged)
    for name in ("viewer_may_read_stored_page", "viewer_reads_dataset_page"):
        monkeypatch.setattr(stored_leaderboard, name, AsyncMock(return_value=True))
    monkeypatch.setattr(datasets, "publication_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(dataset_groups, "readable_group", AsyncMock(return_value=group))
    return TestClient(app)


@pytest.mark.parametrize("path", [CUSTOM, SAVED])
def test_zero_replica_and_rest_return_identical_filtered_team_pages_and_ranks(
    client: TestClient, path: str
) -> None:
    """The second same-seat match is fourth overall in both REST and Zero."""
    expected = GOLDEN["cut"]
    response = client.get(
        path,
        params={
            "group_id": str(GROUP),
            "limit": expected["limit"],
            "offset": expected["offset"],
            "seat_filters": json.dumps(GOLDEN["filters"]["seat_filters"]),
        },
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert {
        "ranks": [r["rank"] for r in page["items"]],
        "total": page["total"],
        "offset": page["offset"],
        "limit": page["limit"],
    } == expected
    assert page["workflows"] == GOLDEN["workflows"]


@pytest.mark.parametrize("dataset", [False, True])
async def test_group_facet_reads_skip_a_legacy_page(
    client: TestClient, dataset: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check the current page after the coverage read, even with a data mark."""
    from ge_api.db.tables import CustomBenchmark
    from ge_api.services.leaderboard_facets import FacetFilter

    assert isinstance(client.app, FastAPI)
    session = client.app.dependency_overrides[deps.get_session]()
    assert isinstance(stored_leaderboard._flagged_row, AsyncMock)
    stored = stored_leaderboard._flagged_row.return_value[0]
    current = {
        **stored.page,
        "items": json.loads(RECORDED.read_text())["items"][:1],
        "total": 1,
    }
    current.pop("workflow_enriched")
    current.pop("workflows")
    session.execute.return_value = Mock(
        one_or_none=lambda: (current, datetime.now(UTC), {})
    )
    marks = {stored.board_id: ("digest", "data")}
    monkeypatch.setattr(stored_leaderboard, "marks_of", AsyncMock(return_value=marks))
    principal = Principal(user_id="owner", role=Role.CONTRIBUTOR)

    async def read(filters: FacetFilter):
        """Read through the appropriate saved group owner."""
        if dataset:
            return await stored_leaderboard.stored_dataset_page(
                session,
                OWNER,
                GROUP,
                principal,
                partition_id=None,
                sort=(),
                offset=0,
                limit=1,
                filters=filters,
            )
        return await stored_leaderboard.stored_leaderboard_page(
            session,
            CustomBenchmark(benchmark_id=OWNER),
            principal,
            revision=None,
            group_id=GROUP,
            partition_id=None,
            sort=(),
            offset=0,
            limit=1,
            filters=filters,
        )

    page = await read(FacetFilter(min_score=0))
    assert page is not None and page.total == 1 and page.scores_updating
    assert await read(FacetFilter(competitor_kind="team")) is None


@pytest.mark.parametrize("bad", ["\0", "\ud800", "\udfff"])
async def test_filter_text_must_fit_postgres(bad: str) -> None:
    """Step names, field choices, label names and label choices are text in SQL."""
    from ge_api.routers.leaderboard_filters import parse_facet_filters

    for predicate in (
        {"role": [bad]},
        {"labels": {bad: ["x"]}},
        {"labels": {"k": [bad]}},
    ):
        with pytest.raises(HTTPException) as error:
            await parse_facet_filters(json.dumps([predicate]))
        assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        await parse_facet_filters(step=bad, max_score=0)
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        CUSTOM,
        SAVED,
        DATASET,
        f"{DATASET}/snapshot",
        f"{CUSTOM}/model-groups",
        f"{DATASET}/model-groups",
    ],
)
@pytest.mark.parametrize(
    "predicates",
    [
        [{"model": "Astra"}],
        [{}],
        [{"role": [], "labels": {"rung": []}}],
        [{"role": ["builder", str(i)]} for i in range(17)],
        [{"role": ["builder", "é" * 2035 + "xx"]}],
        [{"labels": {str(i): ["x"] for i in range(n)}} for n in (32, 33)],
        [
            {"model": [str(i) for i in range(64)]},
            {"labels": {"rung": [str(i) for i in range(65)]}},
        ],
    ],
)
def test_malformed_predicate_rejected_before_page_lookup(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    predicates: list[object],
) -> None:
    """Reject malformed, empty and excessive predicates before owner lookup."""
    for module, name in (
        (custom_benchmarks, "owned_detail"),
        (datasets, "publication_exists"),
        (leaderboard_model_groups, "_owner"),
    ):
        monkeypatch.setattr(module, name, AsyncMock(side_effect=HTTPException(404)))
    raw = json.dumps(predicates, ensure_ascii=False, separators=(",", ":"))
    response = client.get(path, params={"seat_filters": raw})
    assert response.status_code == 422


async def test_seat_filter_budget_counts_bytes_and_distinct_choices() -> None:
    """Accept the byte and aggregate limits, ignoring duplicates for the latter."""
    from ge_api.routers.leaderboard_filters import parse_facet_filters

    raw = json.dumps(
        [{"role": ["builder", "é" * 2035 + "x"]}],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert len(raw.encode()) == 4096
    assert await parse_facet_filters(raw) is not None
    with pytest.raises(HTTPException) as error:
        await parse_facet_filters(raw + " ")
    assert error.value.status_code == 422
    labels = {str(i): ["x", "x"] for i in range(32)}
    models = [str(i) for i in range(32)]
    left = {"model": models, "labels": labels}
    right = {"seat": models, "labels": labels}
    parsed = await parse_facet_filters(json.dumps([left, right, left]))
    assert parsed is not None
    assert len(parsed.seat_filters) == 2
    assert parsed.seat_filters[1].labels["31"] == ["x"]


async def test_duplicate_seat_predicates_share_the_same_lookup() -> None:
    """Equivalent AND terms count once, even at the distinct predicate limit."""
    from ge_api.routers.leaderboard_filters import parse_facet_filters

    distinct = [{"role": ["builder", str(i)]} for i in range(15)]
    left = {"labels": {"a": ["x", "y"], "b": ["z"]}}
    right = {"role": [], "labels": {"b": ["z"], "a": ["y", "x", "x"], "c": []}}
    filters = await parse_facet_filters(json.dumps([*distinct, left, right]))
    assert filters is not None
    assert len(filters.seat_filters) == 16
    assert filters.seat_filters[-1].labels == {"a": ["x", "y"], "b": ["z"]}


def test_more_label_keys_and_choices_do_not_expand_round_query_binds() -> None:
    """Additional choices and keys travel as data within a single seat predicate."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables.stored_rounds import StoredDatasetRoundRow as table
    from ge_api.services.leaderboard_facets import FacetFilter
    from ge_api.services.stored_dataset_rounds import round_matches_facets

    def binds(choices: list[str]) -> int:
        """Count driver parameters after expanding lists for PostgreSQL."""
        labels = {key: choices for key in choices}
        filters = FacetFilter.model_validate(
            {"seat_filters": [{"role": choices, "labels": labels}]}
        )
        match = round_matches_facets(table.payload, table.score, filters)
        compiled = (
            sa.select(table.config_digest)
            .where(match)
            .compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"render_postcompile": True},
            )
        )
        sql = str(compiled)
        assert "jsonb_array_elements" in sql and " = ANY (" in sql
        assert "jsonb_each" in sql and "jsonb_exists" in sql
        assert (
            "role" in compiled.params.values()
            and sorted(choices) in compiled.params.values()
        )
        normalized = {key: sorted(choices) for key in sorted(choices)}
        assert json.dumps(normalized) in compiled.params.values()
        return len(compiled.params)

    assert binds(["lead", "reviewer", "builder"]) == binds(["lead"]) > 0


@pytest.mark.parametrize(
    ("owner", "source"),
    [
        (CUSTOM, "live"),
        (CUSTOM, "stored"),
        (CUSTOM, "reader"),
        (DATASET, "live"),
        (DATASET, "stored"),
    ],
)
def test_model_page_counts_matching_unranked_rows(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, owner: str, source: str
) -> None:
    """The last matching model has no rank and still counts towards the page."""
    page = json.loads(RECORDED.read_text())
    rows = [
        {
            **page["items"][0],
            **row,
            "configuration_id": str(row["rank"]),
            "model_group_id": str(uuid4()),
            "model_group_name": f"Group {row['rank']}",
        }
        for row in GOLDEN["items"]
    ]
    predicates = GOLDEN["filters"]["seat_filters"]
    if source == "live":
        # The normalized seat map carries names and models but omits roles.
        predicates = [{"seat": ["dev"], "model": ["Astra"]}]
        for row in rows:
            team = row.pop("team", None)
            row.pop("competitor_kind")
            if team:
                lineup = team_lineup(
                    {
                        seat["name"]: {"cli": "codex", "model": seat["model"]}
                        for seat in team["seats"]
                    }
                )
                assert lineup is not None
                seats, digest = lineup
                row["configuration"] = {
                    **row["configuration"],
                    "harness": TEAM_HARNESS,
                    "model_provider": TEAM_HARNESS,
                    "model_name": digest,
                    "agent_options": {"lineup_digest": digest, "seats": seats},
                }
                row["original_configurations"] = [
                    {
                        "configuration_id": row["configuration_id"],
                        **row["configuration"],
                    }
                ]
    else:
        page["workflows"] = GOLDEN["workflows"]
        page["workflow_enriched"] = True
    for row in rows[2:]:
        row.update(rank=None, completed_rounds=0, unfinished=True)
    page.update(benchmark_id=str(OWNER), items=rows, incomplete=rows[2:], total=4)
    stored = SimpleNamespace(
        page=page,
        board_id=uuid4(),
        page_id=uuid4(),
        evidence_parts={},
        computed_at=datetime.now(UTC),
        owner_computed_at=datetime.now(UTC),
    )
    benchmark = (
        SimpleNamespace(
            benchmark_id=OWNER, owner_id="other" if source == "reader" else "owner"
        )
        if owner == CUSTOM
        else None
    )
    principal = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    setup = SimpleNamespace(
        id=GROUP,
        definition={"task_ids": []},
        custom_benchmark_id=OWNER if benchmark else None,
    )
    context = SimpleNamespace(
        owner=SimpleNamespace(owner_id=OWNER, benchmark=benchmark, principal=principal),
        groups=[],
        tasks=[],
        row=None if source == "live" else setup,
    )
    result = Mock()
    result.first.return_value = stored
    result.one_or_none.side_effect = (
        [(True, False, True), stored]
        if source == "reader"
        else [(page, stored.computed_at, {})]
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[deps.get_session] = lambda: session
    monkeypatch.setattr(
        leaderboard_model_groups, "_owner", AsyncMock(return_value=context.owner)
    )
    monkeypatch.setattr(
        leaderboard_model_groups, "model_group_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(models, "is_live_public", lambda _: False)
    monkeypatch.setattr(models, "scores_state", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(models, "reads_stored_setup", AsyncMock(return_value=True))
    monkeypatch.setattr(leaderboard_sort, "populate_usage", AsyncMock())
    model_rows = [LeaderboardModelRow.model_validate(r) for r in rows]
    monkeypatch.setattr(models, "_model_rows", Mock(return_value=model_rows))
    if source == "live":
        roots = {e.trial_id: e.trial_id for row in model_rows for e in row.evidence}
        monkeypatch.setattr(models, "sample_roots", Mock(return_value=roots))
        result.mappings.return_value.all.return_value = []
        result.all.return_value = []
    response = client.get(
        f"{owner}/model-groups",
        params={
            "seat_filters": json.dumps(predicates),
            "offset": 1,
            "limit": 1,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    assert body["workflows"]["counts"] == GOLDEN["workflows"]["counts"]
    assert [(row["model_group_name"], row["rank"]) for row in body["items"]] == [
        ("Group 4", None)
    ]
    assert [row["model_group_name"] for row in body["incomplete"]] == ["Group 4"]


@pytest.mark.parametrize(
    "query",
    [
        "seat_filters=%5B",
        'seat_filters=[{"unknown":[]}]',
        "min_score=NaN",
        "max_score=inf",
        "min_score=0.5&max_score=0",
        "competitor_kind=missing",
        "step=verify%00&max_score=0",
    ],
)
def test_invalid_filter_is_unprocessable(client: TestClient, query: str) -> None:
    """Malformed JSON, unknown fields and impossible ranges have no page."""
    response = client.get(f"{CUSTOM}?group_id={GROUP}&{query}")
    assert response.status_code == 422


@pytest.mark.parametrize("path", [DATASET, f"{DATASET}/snapshot"])
def test_completed_round_keeps_its_original_position(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Carry a filtered round's full rank through both HTTP response models."""
    from test_stored_dataset_leaderboard_read import (
        _header,
        _ScriptedSession,
        _snapshot_rows,
        _stored_row,
        _wire_stored_read,
    )

    _wire_stored_read(monkeypatch)
    header = _header(OWNER)
    row = _stored_row(OWNER)
    row.payload.update(
        competitor_kind="single", step_scores={"build": 0.0}, workflow_enriched=True
    )
    result = _snapshot_rows(ranked=[(row, None, None)])
    result.mappings().all()[0].update(rank=4, workflows={"steps": ["build"]})
    session = _ScriptedSession(
        header=header, scalars=[header.task_ids], executed=[result]
    )
    monkeypatch.setattr(session, "scalar", AsyncMock(return_value=True))
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[deps.get_session] = lambda: session
    response = client.get(path, params={"step": "build", "max_score": 0})
    assert response.status_code == 200, response.text
    body = response.json()
    assert [r.get("rank") for r in body["items"]] == [4]
    assert body["items"][0]["step_scores"] == {"build": 0}


@pytest.mark.parametrize("path", [DATASET, f"{DATASET}/snapshot"])
@pytest.mark.parametrize(
    "query",
    [
        "competitor_kind=single",
        "competitor_kind=unresolved",
        "competitor_kind=team",
        'seat_filters=[{"seat":["dev"]}]&min_score=0.5',
        "step=build&min_score=0",
        "step=build&max_score=0&include_unscored=true",
    ],
)
def test_legacy_round_facets_wait_for_workflows(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str, query: str
) -> None:
    """A missing workflows part means Building before any round configs are read."""
    from test_stored_dataset_leaderboard_read import (
        DIGEST_A,
        _config,
        _header,
        _result,
        _ScriptedSession,
        _snapshot_rows,
        _wire_stored_read,
    )

    header = _header(OWNER)
    _wire_stored_read(monkeypatch, marks={header.board_id: ("digest", "data")})
    results = [_snapshot_rows()]
    if path == DATASET:
        query += f"&config_digest={DIGEST_A}&round_pool=community&round_number=1"
        results.insert(0, _result([(DIGEST_A, _config())]))
    session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        executed=results,
    )
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[deps.get_session] = lambda: session
    response = client.get(f"{path}?{query}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["building"] is True
    assert body["items"] == [] and body["total"] == 0
    assert body["nearest_incomplete_round"] is None and body["generated_at"] is None
    assert not session.executed_statements


@pytest.mark.parametrize(
    ("query", "rebuilt"),
    [
        ("", False),
        ("competitor_kind=all&seat_filters=[]&min_score=0.5", False),
        ("step=build", False),
        ("competitor_kind=single", True),
    ],
)
def test_legacy_round_scores_and_rebuilt_kind_return_the_page(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, query: str, rebuilt: bool
) -> None:
    """Round scores and steps without bounds need no part. Rebuilt kinds match."""
    from test_stored_dataset_leaderboard_read import (
        _header,
        _ScriptedSession,
        _snapshot_rows,
        _stored_row,
        _wire_stored_read,
    )

    _wire_stored_read(monkeypatch)
    header = _header(OWNER)
    row = _stored_row(OWNER)
    if rebuilt:
        row.payload.update(competitor_kind="single", workflow_enriched=True)
    result = _snapshot_rows(ranked=[(row, None, None)])
    result.mappings().all()[0].update(
        rank=1, workflows={"counts": {"single": 1}} if rebuilt else None
    )
    session = _ScriptedSession(
        header=header, scalars=[header.task_ids], executed=[result]
    )
    monkeypatch.setattr(session, "scalar", AsyncMock(return_value=rebuilt))
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[deps.get_session] = lambda: session
    response = client.get(f"{DATASET}?{query}")
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["building"] is False
    assert [item["score"] for item in page["items"]] == [0.75]
    if rebuilt:
        assert page["items"][0]["competitor_kind"] == "single"
        assert page["workflows"]["counts"] == {"single": 1}
