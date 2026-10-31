"""Shared family relations retain bounded query work and exact nullable identity."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import seed_comparison_evidence
from sqlalchemy.dialects.postgresql import asyncpg
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import (
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from test_leaderboard_model_groups import _body, _group, _settings, _url

from ge_api.db.tables import LeaderboardModelSettings, Task
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.custom_benchmarks import CustomBenchmarkInvalid
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(("count", "models"), [(100_000, 1), (3125, 32), (258, 32)])
def test_supported_group_family_capacity(count, models):
    """The original single-group capacity and ordinary RandomBench remain valid."""
    body = LeaderboardModelSettingsWrite(
        version="current",
        task_ids=[UUID(int=i + 1) for i in range(count)],
        groups=[_group(f"Model {i}") for i in range(models)],
    )
    assert len(body.task_ids) * len(body.groups) <= 100_000


@pytest.mark.parametrize(
    ("owner", "kind"),
    [("custom-benchmarks", None), ("datasets", "custom"), ("datasets", "public")],
)
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
async def test_group_family_budget_rejects_before_operation(
    client, users, monkeypatch, owner, kind, method, suffix
):
    """All write routes reject excessive combined work before authorization or SQL."""
    from ge_api.routers import leaderboard_model_groups

    async def forbidden(*args, **kwargs):
        """Refuse any service work for an oversized request."""
        raise AssertionError("group-family budget reached operation")

    monkeypatch.setattr(leaderboard_model_groups, "_operation", forbidden)
    response = await getattr(client, method)(
        f"/{owner}/{uuid4()}/leaderboard/model-groups/{suffix}",
        headers=as_user(OWNER),
        params={"kind": kind} if kind else {},
        json={
            "version": "current",
            "task_ids": [str(UUID(int=i + 1)) for i in range(3126)],
            "groups": [_group(f"Model {i}") for i in range(32)],
        },
    )
    assert response.status_code == 422, response.text
    assert "100000 group-family" in response.text


async def test_family_settings_above_postgres_bind_limit(session, users):
    """Real task-version rows remain readable above 65,535 expanded pair binds."""
    benchmark, original = await _benchmark(session, 1)
    rows = [
        dict(
            task_id=uuid4(),
            org=OWNER,
            name=f"budget-{i}",
            version=1,
            digest=_digest(f"budget-{i}"),
            archive_digest=_digest(f"archive-budget-{i}"),
            contributor_id=OWNER,
            title=f"Budget {i}",
        )
        for i in range(33_000)
    ]
    await session.execute(sa.insert(Task).returning(Task.task_id), rows)
    private = Task(
        org=OWNER,
        name="budget-0",
        version=2,
        digest=_digest("private-budget"),
        archive_digest=_digest("private-archive-budget"),
        contributor_id=STRANGER,
        visibility=TaskVisibility.PRIVATE,
        title="Private",
    )
    session.add(private)
    await session.flush()
    context = await groups.model_group_context(
        session,
        groups.ModelGroupOwner(
            benchmark.benchmark_id,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            benchmark,
        ),
    )
    tasks = list(
        await session.scalars(sa.select(Task).where(Task.contributor_id == OWNER))
    )
    context = groups.ModelGroupContext(context.owner, context.evidence, tasks, None, [])
    bound_counts = []
    engine = session.bind.engine.sync_engine

    def record(_connection, _cursor, statement, parameters, _context, _many):
        """Count binds on the real settings version lookup."""
        if "SELECT tasks.org, tasks.name, tasks.version" in statement:
            bound_counts.append(len(parameters))
            assert "jsonb_to_recordset" in statement

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        settings = await groups.read_model_settings(session, context)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert len(bound_counts) == 1 and bound_counts[0] < 32
    assert len(settings.tasks) == 33_001
    assert {tuple(t.versions) for t in settings.tasks} == {(1,)}
    assert {t.task_id for t in settings.tasks} == {t.task_id for t in tasks}


async def test_model_query_shares_one_family_parameter(session, users, monkeypatch):
    """The actual scorer query binds one family recordset across all model groups."""
    benchmark, tasks = await _benchmark(session, 1)
    context = await groups.model_group_context(
        session,
        groups.ModelGroupOwner(
            benchmark.benchmark_id,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            benchmark,
        ),
    )
    body = LeaderboardModelSettingsWrite(
        version="current",
        task_ids=[tasks[0].task_id],
        groups=[_group(f"Model {i}") for i in range(32)],
    )
    seen = []

    class Captured(Exception):
        """Stop after building the complete production scorer query."""

    async def capture(session, samples, keys):
        """Inspect bound JSON values without replacing SQL construction."""
        compiled = sa.select(samples).compile(dialect=asyncpg.dialect())
        seen.extend(
            value
            for value in compiled.params.values()
            if isinstance(value, list)
            and value
            and isinstance(value[0], dict)
            and "org" in value[0]
        )
        raise Captured

    monkeypatch.setattr(groups, "score_samples", capture)
    with pytest.raises(Captured):
        await groups.model_group_page(session, context, body=body, use_prepared=False)
    assert len(seen) == 1
    assert seen[0] == [
        {"org": tasks[0].org, "name": tasks[0].name, "alias": str(tasks[0].task_id)}
    ]


async def test_null_identity_remains_empty_under_existing_admission(
    client, session, users
):
    """Current admission excludes null reasoning while a valid exact tuple scores."""
    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    trials = []
    for effort, reward in ((None, 1.0), ("high", 0.0)):
        _, trial = await _trial(session, run, tasks[0], reward=reward)
        trial.evaluation_config = {
            **trial.evaluation_config,
            "reasoning_effort": effort,
        }
        trial.evaluation_config_digest = canonical_run_group_digest(
            {k: v for k, v in trial.evaluation_config.items() if k != "judge"}
        )
        trials.append(trial)
    await session.flush()
    url = _url(benchmark)
    settings = await _settings(client, url)
    response = await client.post(
        f"{url}/preview",
        headers=as_user(OWNER),
        json=_body(settings, [_group("Null", reasoning_effort=None), _group("High")]),
    )
    assert response.status_code == 200, response.text
    rows = {row["model_group_name"]: row for row in response.json()["items"]}
    null = rows["Null"]
    assert null["mean_score"] is None and null["rank"] is None
    assert null["completed_rounds"] == 0 and null["covered_tasks"] == 0
    assert null["evidence"] == [] and null["original_configurations"] == []
    high = rows["High"]
    assert high["mean_score"] == 0 and high["completed_rounds"] == 1
    assert high["pass_at_k"] == {"1": 0}
    assert [item["trial_id"] for item in high["evidence"]] == [str(trials[1].trial_id)]
    assert [item["configuration_id"] for item in high["original_configurations"]] == [
        trials[1].evaluation_config_digest
    ]


async def test_saved_work_budget_is_checked_before_query_building():
    """Persisted definitions also reject excessive combined work before SQL."""
    context = groups.ModelGroupContext(
        groups.ModelGroupOwner(
            uuid4(), Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        ),
        None,
        [],
        LeaderboardModelSettings(
            definition={"task_ids": [str(UUID(int=i + 1)) for i in range(3126)]}
        ),
        [
            LeaderboardModelSettingsWrite(
                version="v", task_ids=[], groups=[_group(f"Model {i}")]
            ).groups[0]
            for i in range(32)
        ],
    )
    with pytest.raises(CustomBenchmarkInvalid, match="100000 group-family pairs"):
        await groups.model_group_page(None, context)


async def test_shared_family_relation_preserves_complete_page(
    session, users, monkeypatch
):
    """Reusing family rows preserves scores, pass@k, ranks and complete provenance."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    context = await groups.model_group_context(
        session,
        groups.ModelGroupOwner(
            benchmark.benchmark_id,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            benchmark,
        ),
    )
    choices = await groups.read_model_settings(session, context)
    body = LeaderboardModelSettingsWrite(
        version="current",
        task_ids=[t.task_id for t in choices.tasks],
        groups=[
            _group(),
            _group("Medium", reasoning_effort="medium"),
            _group(
                "Future",
                model_provider="future-provider",
                model_name="future-model",
                reasoning_effort=None,
            ),
        ],
    )
    shared = await groups.model_group_page(
        session, context, body=body, include_usage=False
    )
    original = groups.classify_executions

    def unshared(evidence, families, group, selected_runs, **kwargs):
        """Reproduce the previous per-group family relation on the same evidence."""
        return original(evidence, families, group, selected_runs)

    monkeypatch.setattr(groups, "classify_executions", unshared)
    baseline = await groups.model_group_page(
        session, context, body=body, include_usage=False
    )
    assert shared.model_dump(mode="json") == baseline.model_dump(mode="json")
    rows = {row.model_group_name: row for row in shared.items}
    assert rows["Model A"].completed_rounds == 3
    assert rows["Model A"].mean_score == pytest.approx((0.2 + 0.8 + 0.6) / 3)
    assert rows["Model A"].pass_at_k == {"1": 0, "2": 0, "3": 0}
    assert len(rows["Model A"].evidence) == 6
    assert len(rows["Model A"].original_configurations) == 3
    assert rows["Future"].mean_score is None
