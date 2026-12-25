"""Comparison presets retain failures and enforce exact execution boundaries."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from custom_benchmark_rounds_api_support import OWNER
from fastapi import HTTPException
from openapi_contract_support import scoped_openapi

from ge_core.ports.identity import Principal, Role


def test_model_identity_preserves_effort_provider_and_unknown_names():
    """Equal display names cannot merge different routes or reasoning levels."""
    from ge_api.services.task_qa_choices import _model_fields

    identities = [
        _model_fields(
            "codex", "gpt-6-luna", provider="openai", effort="high", canonical=True
        ),
        _model_fields(
            "codex", "gpt-6-luna", provider="openai", effort="low", canonical=True
        ),
        _model_fields(
            "codex", "gpt-6-luna", provider="other", effort="high", canonical=True
        ),
        _model_fields("unknown", "unsloth/NVIDIA-Nemotron-3-Nano"),
        _model_fields("unknown", "NVIDIA-Nemotron-3-Nano"),
    ]
    assert len({identity["model_key"] for identity in identities}) == len(identities)
    assert _model_fields(
        "antigravity-cli", "google/gemini-4-argon", effort="high"
    ) == _model_fields(
        "antigravity-cli",
        "gemini-4-argon",
        provider="antigravity",
        effort="high",
        canonical=True,
    )


@pytest.mark.parametrize("selection", [None, [], ["sha256:" + "a" * 64]])
def test_evidence_filter_arrays_preserve_unrestricted_and_empty_selection(selection):
    """Frozen display filters retain explicit none without widening old contexts."""
    from ge_api.task_qa_schemas import QaContext, QaEvidenceFilter

    task_ids = None if selection is None else [uuid4() for _ in selection]
    original = QaContext(
        evidence_filter=QaEvidenceFilter(
            comparison_id="all",
            model="legacy-model",
            model_keys=selection,
            task_ids=task_ids,
        )
    )
    frozen = QaContext.model_validate(original.model_dump(mode="json"))
    assert frozen.evidence_filter is not None
    assert frozen.evidence_filter.model == "legacy-model"
    assert frozen.evidence_filter.model_keys == selection
    assert frozen.evidence_filter.task_ids == task_ids


async def test_recorder_only_reads_selected_trials(monkeypatch):
    """Refinement staging excludes sibling model trajectories in a shared job."""
    from ge_api.plugin_inputs import _Recorder

    first, other, job_id = str(uuid4()), str(uuid4()), str(uuid4())

    async def get_job(*args):
        """Return the job route's production response shape."""
        return {
            "job_id": job_id,
            "status": "failed",
            "trial_ids": [first, other],
            "task_id": None,
            "estimated_usd": 55,
            "model_sampling": {"temperature": 1},
            "future_aggregate": other,
        }

    async def load_trial_detail(*args, **_options):
        """Record which retained trial body was requested."""
        return {"trial_id": str(args[-1])}

    preference_reads = []

    async def trial_preferences(_session, _principal, trials):
        """Record which trials the batched preference read was asked about."""
        preference_reads.append([str(trial_id) for trial_id, _ in trials])
        return {}

    monkeypatch.setattr("ge_api.plugin_inputs.get_job", get_job)
    monkeypatch.setattr("ge_api.plugin_inputs.load_trial_detail", load_trial_detail)
    monkeypatch.setattr("ge_api.plugin_inputs.trial_preferences", trial_preferences)
    reads = SimpleNamespace(
        live_relays=None, artifact_storage=None, lane_outputs=None, services=None
    )
    recorder = _Recorder(None, reads, None)
    body = await recorder.job(job_id, {first})
    assert body == {
        "job_id": job_id,
        "status": "failed",
        "trial_ids": [first],
        "task_id": None,
    }
    assert recorder.responses[f"/jobs/{job_id}"] == body
    assert set(recorder.responses) == {f"/jobs/{job_id}", f"/trials/{first}"}
    assert preference_reads == [[first]]


def _owner():
    """The benchmark owner the comparison seed launches every run as."""
    return Principal(user_id=OWNER, role=Role.CONTRIBUTOR)


async def test_evidence_choices_response_has_a_closed_schema():
    """Generated clients can inspect the endpoint's execution and group fields."""
    from ge_api.main import create_app

    document = scoped_openapi(
        create_app(), "/task-qa/benchmarks/{benchmark_id}/evidence-choices"
    )
    schema = document["paths"]["/task-qa/benchmarks/{benchmark_id}/evidence-choices"][
        "get"
    ]["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/QaEvidenceChoices"}
    execution = document["components"]["schemas"]["QaEvidenceExecution"]
    assert execution["additionalProperties"] is False
    assert {"trial_id", "run_id", "model", "harness", "version"} <= set(
        execution["required"]
    )


async def test_evidence_groups_response_has_a_closed_schema():
    """Stage 1 evidence-groups publishes closed group and part metadata schemas."""
    from ge_api.main import create_app

    groups_path = "/task-qa/benchmarks/{benchmark_id}/evidence-groups"
    document = scoped_openapi(create_app(), groups_path)
    schema = document["paths"][groups_path]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert schema == {"$ref": "#/components/schemas/QaEvidenceGroups"}
    for name in ("QaEvidenceGroups", "QaEvidenceGroupMeta", "QaEvidencePartMeta"):
        assert document["components"]["schemas"][name]["additionalProperties"] is False
    group_meta = document["components"]["schemas"]["QaEvidenceGroupMeta"]
    assert {"id", "name", "unavailable"} <= set(group_meta["required"])


async def test_evidence_selection_route_has_closed_uncapped_schema():
    """Stage 2 evidence-selection publishes closed schemas with no new limits."""
    from ge_api.main import create_app

    selection_path = "/task-qa/benchmarks/{benchmark_id}/evidence-selection"
    document = scoped_openapi(create_app(), selection_path)
    sel_op = document["paths"][selection_path]["post"]
    assert sel_op["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/QaEvidenceSelectionRequest"
    }
    assert sel_op["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/QaEvidenceSelection"
    }
    schemas = document["components"]["schemas"]
    for name in (
        "QaEvidenceSelectionRequest",
        "QaEvidenceModelChoice",
        "QaEvidenceTaskChoice",
        "QaEvidenceRunChoice",
        "QaEvidenceFrozenSelection",
        "QaEvidenceSelection",
    ):
        assert schemas[name]["additionalProperties"] is False
    req_schema = schemas["QaEvidenceSelectionRequest"]
    assert "run_limit" not in req_schema["properties"]
    sel_schema = schemas["QaEvidenceSelection"]
    assert {
        "unavailable",
        "models",
        "tasks",
        "harnesses",
        "versions",
        "runs",
        "runs_total",
        "run_count",
        "task_count",
        "job_count",
        "trial_count",
        "oversized",
    } <= set(sel_schema["required"])
    filter_props = schemas["QaEvidenceFilter"]["properties"]
    for field_name in ("model_keys", "task_ids"):
        for variant in filter_props[field_name].get("anyOf", []):
            assert "maxItems" not in variant


async def test_read_only_task_qa_user_opens_repeatable_snapshot_before_auth(
    monkeypatch: pytest.MonkeyPatch,
):
    """Stage 1 sets REPEATABLE READ READ ONLY then delegates to _task_qa_user."""
    from unittest.mock import AsyncMock

    from ge_api.routers import task_qa_sessions

    events: list[str] = []
    db = AsyncMock()

    async def fake_execute(statement):
        """Record the transaction isolation statement order."""
        events.append(str(statement))

    async def fake_chat_allowed(_db, _plugin, _principal):
        """Record that Task QA launch-switch auth ran inside the snapshot."""
        events.append("chat_allowed")

    db.execute.side_effect = fake_execute
    monkeypatch.setattr(task_qa_sessions, "chat_allowed", fake_chat_allowed)
    principal = _owner()
    assert await task_qa_sessions._read_only_task_qa_user(principal, db) is principal
    assert events == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "chat_allowed",
    ]


async def test_read_only_task_qa_user_propagates_launch_switch_refusal(
    monkeypatch: pytest.MonkeyPatch,
):
    """A disabled or admins-only launch switch refuses evidence-groups with 403."""
    from unittest.mock import AsyncMock

    from ge_api.routers import task_qa_sessions

    db = AsyncMock()
    monkeypatch.setattr(
        task_qa_sessions,
        "chat_allowed",
        AsyncMock(side_effect=HTTPException(403, "Task QA is off")),
    )
    with pytest.raises(HTTPException) as exc_info:
        await task_qa_sessions._read_only_task_qa_user(_owner(), db)
    assert exc_info.value.status_code == 403


async def test_evidence_groups_returns_404_when_benchmark_not_owned(
    monkeypatch: pytest.MonkeyPatch,
):
    """Stage 1 evidence-groups preserves 404 for ordinary non-owners."""
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound

    monkeypatch.setattr(
        task_qa_choices,
        "load_owned",
        AsyncMock(side_effect=CustomBenchmarkNotFound("missing")),
    )
    other = Principal(user_id="other-user", role=Role.CONTRIBUTOR)
    with pytest.raises(HTTPException) as exc_info:
        await task_qa_choices.evidence_groups(AsyncMock(), other, uuid4())
    assert exc_info.value.status_code == 404


async def test_evidence_groups_runs_real_load_owned_owner_and_admin_predicates(
    monkeypatch: pytest.MonkeyPatch,
):
    """evidence_groups runs real load_owned SQL without edit/launch widening."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services import task_qa_choices

    benchmark_id = uuid4()
    other = Principal(user_id="other-user", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="admin-1", role=Role.ADMIN)

    # 1. Non-owner contributor: real load_owned filters by owner_id and 404s on miss.
    non_owner_db = AsyncMock()
    non_owner_db.scalar.return_value = None
    with pytest.raises(HTTPException) as exc_info:
        await task_qa_choices.evidence_groups(non_owner_db, other, benchmark_id)
    assert exc_info.value.status_code == 404
    [stmt] = non_owner_db.scalar.await_args.args
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "custom_benchmarks.owner_id =" in sql
    assert "custom_benchmark_shares" not in sql
    assert {benchmark_id, "other-user"} <= set(compiled.params.values())

    # 2. Admin on published benchmark: real load_owned omits owner_id restriction.
    published_bench = SimpleNamespace(
        benchmark_id=benchmark_id,
        owner_id=OWNER,
        visibility="public",
        published_at=datetime(2026, 12, 1, tzinfo=UTC),
        archived_at=None,
        deletion_started_at=None,
    )
    admin_db = AsyncMock()
    admin_db.scalar.return_value = published_bench
    monkeypatch.setattr(
        task_qa_choices,
        "_load_standard_catalog",
        AsyncMock(
            return_value=task_qa_choices._StandardCatalog(
                meta=[], standard={}, legacy_id=None, legacy=None
            )
        ),
    )
    monkeypatch.setattr(
        task_qa_choices, "_load_model_catalog", AsyncMock(return_value=None)
    )
    result = await task_qa_choices.evidence_groups(admin_db, admin, benchmark_id)
    assert result["groups"] == [
        {"id": "all", "name": "All benchmark runs", "unavailable": False}
    ]
    [admin_stmt] = admin_db.scalar.await_args.args
    admin_sql = str(admin_stmt.compile(dialect=postgresql.dialect()))
    assert "custom_benchmarks.owner_id =" not in admin_sql
    assert "custom_benchmarks.benchmark_id =" in admin_sql


@pytest.mark.parametrize(
    ("published", "has_models", "is_admin"),
    [
        (False, True, False),
        (False, False, False),
        (True, False, False),
        (True, False, True),
    ],
    ids=[
        "private-with-models",
        "private-without-models",
        "published-owner",
        "published-admin",
    ],
)
async def test_evidence_groups_assembles_catalog_with_db_boundary_mocks(
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
    has_models: bool,
    is_admin: bool,
):
    """Stage 1 assembles Standard and optional Model groups across private/published."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
    from ge_api.services import task_qa_choices

    task_id, visible_run, hidden_run = uuid4(), uuid4(), uuid4()
    g_ok, g_hidden, part_id = uuid4(), uuid4(), uuid4()
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id=OWNER,
        visibility="public" if published else "private",
        published_at=datetime(2026, 12, 1, tzinfo=UTC) if published else None,
        archived_at=None,
        deletion_started_at=None,
    )
    stored = [
        {
            "group_id": str(g_ok),
            "name": "Standard 1",
            "legacy": False,
            "task_ids": [str(task_id)],
            "task_families": {str(task_id): ["acme", "alpha"]},
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": [str(visible_run)],
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        },
        {
            "group_id": str(g_hidden),
            "name": "Hidden Run",
            "legacy": False,
            "task_ids": [str(task_id)],
            "task_families": {str(task_id): ["acme", "alpha"]},
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": [str(hidden_run)],
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        },
    ]
    task_obj = SimpleNamespace(task_id=task_id, org="acme", name="alpha")
    model_group = LeaderboardModelGroupDefinition(
        group_id=part_id,
        name="Luna High",
        model_provider="openai",
        model_name="gpt-6-luna",
        reasoning_effort="high",
        task_version_from=1,
        task_version_to=1,
        harness_versions={"codex": ["1.0"]},
    )

    monkeypatch.setattr(
        task_qa_choices, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_owner",
        lambda _b: SimpleNamespace(definitions=AsyncMock(return_value=stored)),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[task_obj]),
    )
    monkeypatch.setattr(
        task_qa_choices, "fetch_rows", AsyncMock(return_value=[(task_obj, True)])
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset({("acme", "alpha")})),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "default_audience",
        AsyncMock(return_value="custom" if has_models else None),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "model_group_context",
        AsyncMock(return_value=SimpleNamespace(groups=[model_group])),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "setup_families",
        lambda _ctx: {("acme", "alpha"): str(task_id)},
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_executions",
        AsyncMock(side_effect=AssertionError("Stage 1 must not read executions")),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "read_groups",
        AsyncMock(side_effect=AssertionError("Stage 1 must not call read_groups")),
    )
    db = AsyncMock()
    db.scalars.return_value = [visible_run]
    principal = Principal(user_id="admin-1", role=Role.ADMIN) if is_admin else _owner()

    result = await task_qa_choices.evidence_groups(
        db, principal, benchmark.benchmark_id
    )
    expected_groups: list[dict[str, object]] = [
        {"id": "all", "name": "All benchmark runs", "unavailable": False},
        {"id": str(g_ok), "name": "Standard 1", "unavailable": False},
        {"id": str(g_hidden), "name": "Hidden Run", "unavailable": True},
    ]
    if has_models:
        expected_groups.append(
            {
                "id": "models",
                "name": "Model groups",
                "unavailable": False,
                "parts": [{"id": str(part_id), "name": "Luna High"}],
            }
        )
    assert result == {"max_selected_runs": 100, "groups": expected_groups}


async def test_evidence_selection_runs_real_load_owned_owner_and_admin_predicates(
    monkeypatch: pytest.MonkeyPatch,
):
    """evidence_selection runs real load_owned SQL across private and published."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services import task_qa_choices
    from ge_api.task_qa_schemas import QaEvidenceFilter, QaEvidenceSelectionRequest

    benchmark_id = uuid4()
    other = Principal(user_id="other-user", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="admin-1", role=Role.ADMIN)
    req = QaEvidenceSelectionRequest(filter=QaEvidenceFilter(comparison_id="all"))

    non_owner_db = AsyncMock()
    non_owner_db.scalar.return_value = None
    with pytest.raises(HTTPException) as exc_info:
        await task_qa_choices.evidence_selection(non_owner_db, other, benchmark_id, req)
    assert exc_info.value.status_code == 404
    [stmt] = non_owner_db.scalar.await_args.args
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "custom_benchmarks.owner_id =" in sql
    assert "custom_benchmark_shares" not in sql
    assert {benchmark_id, "other-user"} <= set(compiled.params.values())

    published_bench = SimpleNamespace(
        benchmark_id=benchmark_id,
        owner_id=OWNER,
        visibility="public",
        published_at=datetime(2026, 12, 1, tzinfo=UTC),
        archived_at=None,
        deletion_started_at=None,
    )
    admin_db = AsyncMock()
    admin_db.scalar.return_value = published_bench

    async def empty_batches(*_args, **_kwargs):
        """Yield no candidate run batches for the published admin SQL check."""
        if False:
            yield []

    monkeypatch.setattr(task_qa_choices, "_iter_run_batches", empty_batches)
    monkeypatch.setattr(
        task_qa_choices,
        "_load_executions",
        AsyncMock(side_effect=AssertionError("Stage 2 must not read legacy inventory")),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "read_groups",
        AsyncMock(side_effect=AssertionError("Stage 2 must not call read_groups")),
    )
    result = await task_qa_choices.evidence_selection(
        admin_db, admin, benchmark_id, req
    )
    assert result["unavailable"] is False
    assert result["run_count"] == 0
    [admin_stmt] = admin_db.scalar.await_args.args
    admin_sql = str(admin_stmt.compile(dialect=postgresql.dialect()))
    assert "custom_benchmarks.owner_id =" not in admin_sql
    assert "custom_benchmarks.benchmark_id =" in admin_sql


async def test_evidence_selection_scopes_one_group_without_repeated_inventories(
    monkeypatch: pytest.MonkeyPatch,
):
    """Stage 2 loads only the active scope's catalog and never legacy inventory."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
    from ge_api.schemas import LeaderboardComparisonGroup
    from ge_api.services import task_qa_choices
    from ge_api.task_qa_schemas import QaEvidenceFilter, QaEvidenceSelectionRequest
    from ge_core.ports.runner import RunStatus

    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER)
    run_id, task_id, group_id, part_id = uuid4(), uuid4(), uuid4(), uuid4()
    row = {
        "run_id": run_id,
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
        "job_id": uuid4(),
        "status": RunStatus.SUCCEEDED,
        "job_agents": [{"name": "codex", "model_name": "gpt-6-luna"}],
        "task_id": task_id,
        "task_org": "acme",
        "task_name": "task-a",
        "task_version": 1,
        "job_task_digest": "sha256:" + "a" * 64,
        "trial_id": uuid4(),
        "agent_name": "codex",
        "model_name": "gpt-6-luna",
        "model_provider": "openai",
        "resolved_model_name": None,
        "agent_version": "1.0.0",
        "eval_harness": "codex",
        "eval_harness_version": "1.0.0",
        "eval_model_name": "gpt-6-luna",
        "eval_model_provider": "openai",
        "eval_reasoning_effort": "high",
        "trial_task_digest": "sha256:" + "b" * 64,
        "trial_visible": True,
    }

    async def fake_iter(*_args, **_kwargs):
        """Yield one synthetic execution batch."""
        yield [row]

    seen_pinned: list[object] = []

    async def fake_batches(_db, _principal, _benchmark, pinned=None, **_kwargs):
        """Record the pinned run filter passed for the active scope."""
        seen_pinned.append(pinned)
        yield [run_id]

    monkeypatch.setattr(
        task_qa_choices, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(task_qa_choices, "_iter_run_batches", fake_batches)
    monkeypatch.setattr(task_qa_choices, "_iter_batch_records", fake_iter)
    monkeypatch.setattr(
        task_qa_choices,
        "evidence_choices",
        AsyncMock(side_effect=AssertionError("Stage 2 must not call evidence_choices")),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_executions",
        AsyncMock(side_effect=AssertionError("Stage 2 must not call _load_executions")),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "read_groups",
        AsyncMock(side_effect=AssertionError("Stage 2 must not call read_groups")),
    )

    # 1. "all" skips both Standard and Model catalogs.
    monkeypatch.setattr(
        task_qa_choices,
        "_load_standard_catalog",
        AsyncMock(side_effect=AssertionError("'all' skips standard catalog")),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_model_catalog",
        AsyncMock(side_effect=AssertionError("'all' skips model catalog")),
    )
    all_res = await task_qa_choices.evidence_selection(
        AsyncMock(),
        _owner(),
        benchmark.benchmark_id,
        QaEvidenceSelectionRequest(filter=QaEvidenceFilter(comparison_id="all")),
    )
    assert all_res["run_count"] == 1
    assert seen_pinned[-1] is None

    # 2. "models" loads only Model catalog and skips Standard catalog.
    model_group = LeaderboardModelGroupDefinition(
        group_id=part_id,
        name="Luna High",
        model_provider="openai",
        model_name="gpt-6-luna",
        reasoning_effort="high",
        task_version_from=1,
        task_version_to=1,
        harness_versions={"codex": ["1.0.0"]},
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_model_catalog",
        AsyncMock(
            return_value=task_qa_choices._ModelCatalog(
                meta={
                    "id": "models",
                    "name": "Model groups",
                    "unavailable": False,
                    "parts": [{"id": str(part_id), "name": "Luna High"}],
                },
                groups=[model_group],
                families={("acme", "task-a"): str(task_id)},
            )
        ),
    )
    monkeypatch.setattr(task_qa_choices, "_admitted", AsyncMock(return_value={0}))
    models_res = await task_qa_choices.evidence_selection(
        AsyncMock(),
        _owner(),
        benchmark.benchmark_id,
        QaEvidenceSelectionRequest(filter=QaEvidenceFilter(comparison_id="models")),
    )
    assert models_res["parts"] == [{"id": str(part_id), "name": "Luna High"}]
    assert models_res["models"] == []
    assert models_res["run_count"] == 1

    # 3. Standard loads only Standard catalog and passes pinned runs.
    std_group = LeaderboardComparisonGroup(
        group_id=group_id,
        name="Pinned Standard",
        task_ids=[task_id],
        task_version_from=1,
        task_version_to=1,
        run_group_ids=[run_id],
        harness_versions={"codex": ["1.0.0"]},
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_model_catalog",
        AsyncMock(side_effect=AssertionError("Standard skips model catalog")),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_standard_catalog",
        AsyncMock(
            return_value=task_qa_choices._StandardCatalog(
                meta=[
                    {
                        "id": str(group_id),
                        "name": "Pinned Standard",
                        "unavailable": False,
                    }
                ],
                standard={
                    str(group_id): (std_group, {("acme", "task-a"): str(task_id)})
                },
                legacy_id=None,
                legacy=None,
            )
        ),
    )
    std_res = await task_qa_choices.evidence_selection(
        AsyncMock(),
        _owner(),
        benchmark.benchmark_id,
        QaEvidenceSelectionRequest(
            filter=QaEvidenceFilter(comparison_id=str(group_id))
        ),
    )
    assert std_res["run_count"] == 1
    assert seen_pinned[-1] == [run_id]


async def test_evidence_selection_enforces_response_byte_limit_with_facets_recovery(
    monkeypatch: pytest.MonkeyPatch,
):
    """Oversized response bytes fail with 413 while include_selection=False recovers."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from ge_api import leaderboard_budget
    from ge_api.services import task_qa_choices
    from ge_api.task_qa_schemas import QaEvidenceFilter, QaEvidenceSelectionRequest
    from ge_core.ports.runner import RunStatus

    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id=OWNER)
    run_id, task_id = uuid4(), uuid4()
    batch_rows = [
        {
            "run_id": run_id,
            "created_at": datetime(2026, 12, 1, tzinfo=UTC),
            "job_id": uuid4(),
            "status": RunStatus.SUCCEEDED,
            "job_agents": [{"name": "codex", "model_name": "gpt-6-luna"}],
            "task_id": task_id,
            "task_org": "acme",
            "task_name": "task-a",
            "task_version": 1,
            "job_task_digest": "sha256:" + "a" * 64,
            "trial_id": uuid4(),
            "agent_name": "codex",
            "model_name": "gpt-6-luna",
            "model_provider": "openai",
            "resolved_model_name": None,
            "agent_version": "1.0.0",
            "eval_harness": "codex",
            "eval_harness_version": "1.0.0",
            "eval_model_name": "gpt-6-luna",
            "eval_model_provider": "openai",
            "eval_reasoning_effort": "high",
            "trial_task_digest": "sha256:" + "b" * 64,
            "trial_visible": True,
        }
        for _ in range(15)
    ]

    async def fake_iter(*_args, **_kwargs):
        """Yield the single synthetic batch of execution rows."""
        yield batch_rows

    async def single_batch(*_args, **_kwargs):
        """Yield one synthetic run batch for the response-byte 413 test."""
        yield [run_id]

    monkeypatch.setattr(
        task_qa_choices, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(task_qa_choices, "_iter_run_batches", single_batch)
    monkeypatch.setattr(task_qa_choices, "_iter_batch_records", fake_iter)
    full_ok = await task_qa_choices.evidence_selection(
        AsyncMock(),
        _owner(),
        benchmark.benchmark_id,
        QaEvidenceSelectionRequest(
            filter=QaEvidenceFilter(comparison_id="all"),
            include_selection=True,
        ),
    )
    # Tight enough to refuse the 15-job selection payload, roomy enough for facets only.
    monkeypatch.setattr(leaderboard_budget, "MAX_RESPONSE_BYTES", 1400)

    with pytest.raises(HTTPException) as exc_info:
        await task_qa_choices.evidence_selection(
            AsyncMock(),
            _owner(),
            benchmark.benchmark_id,
            QaEvidenceSelectionRequest(
                filter=QaEvidenceFilter(comparison_id="all"),
                include_selection=True,
            ),
        )
    assert exc_info.value.status_code == 413

    recovered = await task_qa_choices.evidence_selection(
        AsyncMock(),
        _owner(),
        benchmark.benchmark_id,
        QaEvidenceSelectionRequest(
            filter=QaEvidenceFilter(comparison_id="all"),
            include_selection=False,
        ),
    )
    assert recovered["selection"] is None
    assert recovered["run_count"] == 1
    assert recovered["job_count"] == 15
    assert recovered["trial_count"] == 15
    assert recovered["harnesses"] == ["codex"]
    assert recovered["selection_digest"] == full_ok["selection_digest"]

    # A single run still cannot return a truncated set of identities.
    with pytest.raises(HTTPException) as too_large:
        await task_qa_choices.evidence_selection(
            AsyncMock(),
            _owner(),
            benchmark.benchmark_id,
            QaEvidenceSelectionRequest(
                filter=QaEvidenceFilter(comparison_id="all", run_id=str(run_id))
            ),
        )
    assert too_large.value.status_code == 413

    # Distinct tasks can overflow even without a selection. Keep the last run reachable.
    batch_rows[:] = [
        dict(
            batch_rows[0],
            run_id=uuid4(),
            job_id=uuid4(),
            trial_id=uuid4(),
            task_id=uuid4(),
        )
        for _ in range(51)
    ]
    monkeypatch.setattr(leaderboard_budget, "MAX_RESPONSE_BYTES", 9000)

    async def read_page(offset: int, selected: str = ""):
        """Read one recovery page through the same filtered preview entry point."""
        return await task_qa_choices.evidence_selection(
            AsyncMock(),
            _owner(),
            benchmark.benchmark_id,
            QaEvidenceSelectionRequest(
                filter=QaEvidenceFilter(comparison_id="all", run_id=selected),
                include_selection=bool(selected),
                run_offset=offset,
            ),
        )

    first = await read_page(0)
    assert first["runs_only"] and not first["tasks"] and not first["models"]
    assert first["run_count"] == first["task_count"] == 51
    assert first["selection"] is None and first["runs_next_offset"] == 50
    last = await read_page(50)
    assert [r["run_id"] for r in first["runs"] + last["runs"]] == [
        str(row["run_id"]) for row in batch_rows
    ]
    target = batch_rows[-1]
    chosen = str(target["run_id"])
    narrowed = await read_page(0, chosen)
    assert narrowed["runs_only"] and narrowed["selected_run"]["run_id"] == chosen
    assert narrowed["selection"] == {
        "group_ids": [chosen],
        "selected_jobs": {chosen: [str(target["job_id"])]},
        "task_ids": [str(target["task_id"])],
        "trial_ids": [str(target["trial_id"])],
    }


async def test_evidence_selection_returns_unavailable_for_stale_and_unavailable_groups(
    monkeypatch: pytest.MonkeyPatch,
):
    """Unknown, unavailable models, and persisted unavailable groups skip run scans."""
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_api.task_qa_schemas import QaEvidenceFilter, QaEvidenceSelectionRequest

    task_id, unavailable_gid = uuid4(), uuid4()
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id=OWNER,
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
    )
    stored = [
        {
            "group_id": str(unavailable_gid),
            "name": "Persisted Unavailable",
            "legacy": False,
            "unavailable": True,
            "task_ids": [str(task_id)],
            "task_families": {str(task_id): ["acme", "alpha"]},
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": None,
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        }
    ]
    task_obj = SimpleNamespace(task_id=task_id, org="acme", name="alpha")
    monkeypatch.setattr(
        task_qa_choices, "load_owned", AsyncMock(return_value=benchmark)
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_owner",
        lambda _b: SimpleNamespace(definitions=AsyncMock(return_value=stored)),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[task_obj]),
    )
    monkeypatch.setattr(
        task_qa_choices, "fetch_rows", AsyncMock(return_value=[(task_obj, True)])
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset({("acme", "alpha")})),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "_load_model_catalog",
        AsyncMock(
            return_value=task_qa_choices._ModelCatalog(
                meta={"id": "models", "name": "Model groups", "unavailable": True},
                groups=[],
                families=None,
            )
        ),
    )

    def fail_batches(*_args, **_kwargs):
        """Unavailable groups must never start candidate-run streaming."""
        raise AssertionError("Unavailable groups skip run queries")

    monkeypatch.setattr(task_qa_choices, "_iter_run_batches", fail_batches)
    for cid in ("missing", str(unavailable_gid), "models"):
        result = await task_qa_choices.evidence_selection(
            AsyncMock(),
            _owner(),
            benchmark.benchmark_id,
            QaEvidenceSelectionRequest(filter=QaEvidenceFilter(comparison_id=cid)),
        )
        assert result["unavailable"] is True
        assert result["selection"] is None
        assert result["selection_digest"] is None
        assert result["run_count"] == 0


def test_context_rejects_excessive_run_selection_before_reads():
    """Oversized new selections cannot begin per-run authorization or snapshots."""
    from ge_api.services.task_qa import validate_selection_capacity

    with pytest.raises(HTTPException, match="100 runs") as error:
        validate_selection_capacity({"group_ids": [str(uuid4()) for _ in range(101)]})
    assert error.value.status_code == 413


def test_context_admits_a_model_group_of_any_size():
    """A run's frozen jobs and trials are never refused for how many there are."""
    from ge_api.services.task_qa import validate_selection_capacity

    run = str(uuid4())
    # The shape analyze_context freezes for one model group of 257 graded attempts.
    validate_selection_capacity(
        {
            "group_ids": [run],
            "selected_jobs": {run: [str(uuid4()) for _ in range(257)]},
            "trial_ids": [str(uuid4()) for _ in range(257)],
        }
    )


@pytest.mark.parametrize("key_error", ["missing", "extra"])
async def test_selected_job_map_requires_exact_run_keys_before_reads(key_error):
    """A missing map entry cannot silently expand a run to all of its jobs."""
    from ge_api.services.task_qa import authorize_context

    run_id, job_id = str(uuid4()), str(uuid4())
    selected = (
        {}
        if key_error == "missing"
        else {run_id: [job_id], str(uuid4()): [str(uuid4())]}
    )
    with pytest.raises(HTTPException, match="name each selected run") as error:
        await authorize_context(
            None,
            None,
            None,
            {
                "group_ids": [run_id],
                "selected_jobs": selected,
            },
        )
    assert error.value.status_code == 422
