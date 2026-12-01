"""One shared family relation keeps query binds flat and identity matching exact."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from leaderboard_groups_support import seed_comparison_evidence
from sqlalchemy.dialects.postgresql import asyncpg
from test_custom_benchmark_leaderboard import _launch
from test_leaderboard_model_groups import _body, _group, _settings, _url

from ge_api.db.tables import Task
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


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
    group_binds = []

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
        group_binds.extend(
            value
            for value in compiled.params.values()
            if isinstance(value, list)
            and value
            and isinstance(value[0], dict)
            and "config_key" in value[0]
        )
        raise Captured

    monkeypatch.setattr(groups, "score_samples", capture)
    with pytest.raises(Captured):
        await groups.model_group_page(session, context, body=body, use_prepared=False)
    assert len(seen) == 1
    assert seen[0] == [
        {"org": tasks[0].org, "name": tasks[0].name, "alias": str(tasks[0].task_id)}
    ]
    assert len(group_binds) == 1 and len(group_binds[0]) == 32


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


async def test_shared_family_relation_preserves_complete_page(
    session, users, monkeypatch
):
    """Reusing family rows preserves scores, pass@k, ranks and complete provenance."""
    from uuid import UUID

    from ge_api.services.leaderboard_groups import classify_executions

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
    families = groups._families(context, groups.validate_model_settings(context, body))
    task_ids = [UUID(key) for key in families.values()]
    real_score_samples = groups.score_samples

    async def per_group_score_samples(inner, _samples, keys):
        """Score against the reference N-way `classify_executions` union."""
        selects = []
        for index, group in enumerate(body.groups):
            filtered = classify_executions(
                context.evidence,
                families,
                groups.group_comparison(group, task_ids),
                None,
            ).cte(f"model_group_filtered_{index}")
            config = filtered.c.config
            selects.append(
                sa.select(
                    filtered,
                    sa.literal(str(group.group_id)).label("config_key"),
                    filtered.c.task_id.label("executed_task_id"),
                    filtered.c.config_digest.label("original_config_digest"),
                    sa.literal(0).label("match_order"),
                ).where(
                    filtered.c.exclusion.is_(None),
                    config["model_provider"].astext == group.model_provider,
                    config["model_name"].astext == group.model_name,
                    config["reasoning_effort"].astext.is_not_distinct_from(
                        group.reasoning_effort
                    ),
                )
            )
        reference = sa.union_all(*selects).cte("model_group_samples")
        return await real_score_samples(inner, reference, keys)

    monkeypatch.setattr(groups, "score_samples", per_group_score_samples)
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


async def test_model_group_page_classifies_all_groups_in_one_evidence_pass(
    session, users, monkeypatch
):
    """`model_group_page` classifies every group against one bound definitions relation
    in one scorer pass while preserving per-group filters and `_selection` windows."""
    from ge_api.services import analyze_stats
    from ge_api.testing import statement_log

    benchmark, versions, runs = await seed_comparison_evidence(session)
    # Add an ungraded failed attempt in run 2 on version 2 to exercise board-wide
    # `sampled` window coupling in `_selection`.
    _, failed_trial = await _trial(
        session, runs[1], versions[2][0], reward=None, failed=True
    )
    failed_trial.evaluation_config = {
        **failed_trial.evaluation_config,
        "harness": "codex",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
    }
    failed_trial.evaluation_config_digest = canonical_run_group_digest(
        {k: v for k, v in failed_trial.evaluation_config.items() if k != "judge"}
    )
    await session.flush()
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    choices = await groups.read_model_settings(session, context)
    body = LeaderboardModelSettingsWrite(
        version=choices.version,
        task_ids=[t.task_id for t in choices.tasks],
        groups=[
            _group("Windowed A", task_version_from=1, task_version_to=2),
            _group(
                "Window 1 Only",
                task_version_from=1,
                task_version_to=2,
                harness_versions={"codex": ["1.0.0"]},
            ),
            _group("Medium", reasoning_effort="medium"),
            _group(
                "Future",
                model_provider="future-provider",
                model_name="future-model",
                reasoning_effort=None,
            ),
        ],
    )
    captured_merged: dict[str, list[tuple[str, dict[str, object]]]] = {}
    real_model_rows = groups._model_rows

    def spy_model_rows(group_defs, task_keys, scored, merged, *, round_group=None):
        """Record the deduplicated `(original_config_digest, config)` pairs."""
        captured_merged.update(merged)
        return real_model_rows(
            group_defs, task_keys, scored, merged, round_group=round_group
        )

    monkeypatch.setattr(groups, "_model_rows", spy_model_rows)
    with statement_log(session) as statements:
        page = await groups.model_group_page(
            session, context, body=body, include_usage=False, use_prepared=False
        )
    scorer_sql = [s for s in statements if "model_group_samples" in s]
    assert len(scorer_sql) == 2
    assert not [
        s for s in scorer_sql if "SELECT DISTINCT model_group_samples.config_key" in s
    ]
    assert "model_group_filtered_" not in scorer_sql[0]
    assert "model_group_definitions" in scorer_sql[0]
    rows_by_name = {row.model_group_name: row for row in page.items}
    assert len(rows_by_name["Windowed A"].evidence) == 6
    assert len(captured_merged[str(body.groups[0].group_id)]) == 3
    assert {e.task_version for e in rows_by_name["Window 1 Only"].evidence} == {1}
    assert {e.task_version for e in rows_by_name["Windowed A"].evidence} == {1, 2}
    # "Window 1 Only" only sampled v1 directly, but its window is (1, 2) and
    # "Windowed A" sampled v2 in run 2, so `_selection` admits v2 errors for it.
    windows = {
        g.group_id: (g.task_version_from, g.task_version_to) for g in body.groups
    }
    ranked = [row for row in page.items if row.completed_rounds]
    incomplete = [row for row in page.items if not row.completed_rounds]
    chosen = analyze_stats._selection(ranked, incomplete, windows)
    window_1_key = next(
        meta["key"] for meta in chosen["meta"] if meta["name"] == "Window 1 Only"
    )
    assert (versions[2][0].task_id, 2) in chosen["versions"][window_1_key]
