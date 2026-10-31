"""Analyze handoffs preserve canonical rows, baseline and immutable trial provenance."""

import hashlib
import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from leaderboard_groups_support import (
    comparison_document,
    seed_comparison_evidence,
    store_groups,
)
from test_analyses_api import _job
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _benchmark, _trial
from test_human_review_bindings import _import
from test_leaderboard_groups import _save, _settings
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture

from ge_api.db.tables import Analysis, AnalysisJob, RunGroupTask
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.human_review_bindings import (
    executed_review_snapshot,
    review_binding,
)
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.task_qa import authorize_context, selected_context
from ge_api.services.task_qa_analyze import analyze_context, retain_analyze_snapshot
from ge_api.task_qa_schemas import QaAnalyzeSelection, QaContext
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def selected(client, session, users):
    """Resolve real graded evidence under a saved group with separate reasoning rows."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    _, extra = await _trial(session, runs[0], versions[1][0], reward=0.3)
    extra.evaluation_config = {
        **extra.evaluation_config,
        "harness": "codex",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
    }
    extra.evaluation_config_digest = canonical_run_group_digest(
        {key: value for key, value in extra.evaluation_config.items() if key != "judge"}
    )
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await session.refresh(benchmark)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    await drain_score_queue(session)
    page = await benchmark_leaderboard(
        session,
        benchmark,
        principal,
        revision=None,
        limit=100,
        offset=0,
        group_id=UUID(group["group_id"]),
    )
    rows = [*page.items, *page.incomplete]
    trials = sorted({str(item.trial_id) for row in rows for item in row.evidence})
    ids = [f"row:{row.configuration_id}" for row in rows]
    selection = QaAnalyzeSelection(
        group_id=UUID(group["group_id"]),
        partition_id=page.partition_id,
        revision=page.revision,
        candidate_ids=ids,
        baseline_id=ids[0],
        evidence_digest=hashlib.sha256(
            json.dumps(trials, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    return benchmark, principal, page, selection


async def test_handoff_keeps_model_reasoning_rows_baseline_and_every_attempt(
    session, selected
):
    """The handoff includes every eligible graded attempt."""
    benchmark, principal, page, selection = selected
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    assert any(
        not item.included
        for row in [*page.items, *page.incomplete]
        for item in row.evidence
    )
    assert set(context["trial_ids"]) == {
        str(item.trial_id)
        for row in [*page.items, *page.incomplete]
        for item in row.evidence
    }
    assert {
        row["configuration"]["reasoning_effort"]
        for row in context["analyze_snapshot"]["rows"]
    } == {"high", "medium"}
    assert context["analyze_selection"]["baseline_id"] == selection.baseline_id
    request = QaContext.model_validate(
        {key: value for key, value in context.items() if key != "analyze_snapshot"}
    ).model_dump(mode="json")
    frozen = await authorize_context(
        session, principal, benchmark.benchmark_id, request
    )
    await store_groups(session, benchmark, [])
    restored = await authorize_context(
        session, principal, benchmark.benchmark_id, frozen
    )
    assert selected_context(restored)["analyze_snapshot"] == context["analyze_snapshot"]
    updated = retain_analyze_snapshot(
        {**request, "editable_paths": ["prompt.md"]}, frozen
    )
    assert (
        await authorize_context(session, principal, benchmark.benchmark_id, updated)
    )["analyze_snapshot"] == context["analyze_snapshot"]


async def test_handoff_states_each_rows_board_score(session, selected):
    """A comparison reads every attached row's score, not only rows with reports."""
    benchmark, principal, page, selection = selected
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    rows = {
        f"row:{row.configuration_id}": row for row in [*page.items, *page.incomplete]
    }
    saved = context["analyze_snapshot"]["rows"]
    assert {row["id"] for row in saved} == set(rows)
    assert any(row["mean_score"] is not None for row in saved)
    for row in saved:
        board = rows[row["id"]]
        included = [item for item in board.evidence if item.included]
        assert row["scored_attempts"] == len(included)
        if board.mean_score is None:
            assert row["mean_score"] is None
        else:
            assert row["mean_score"] == pytest.approx(board.mean_score)


async def test_handoff_narrows_one_run_without_losing_row_identity(session, selected):
    """An individual run retains its model row and cannot absorb sibling runs."""
    benchmark, principal, page, selection = selected
    row = page.items[0]
    run = row.evidence[0].group_id
    selection.candidate_ids = [f"row:{row.configuration_id}/run:{run}"]
    selection.baseline_id = selection.candidate_ids[0]
    ids = sorted({str(item.trial_id) for item in row.evidence if item.group_id == run})
    selection.evidence_digest = hashlib.sha256(
        json.dumps(ids, separators=(",", ":")).encode()
    ).hexdigest()
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    assert context["group_ids"] == [str(run)]
    assert context["trial_ids"] == ids
    assert context["analyze_snapshot"]["rows"][0]["id"] == selection.baseline_id
    scores = [
        item.score for item in row.evidence if item.group_id == run and item.included
    ]
    saved = context["analyze_snapshot"]["rows"][0]
    assert saved["mean_score"] == pytest.approx(sum(scores) / len(scores))
    assert saved["scored_attempts"] == len(scores)


async def _capture_review_role(session, run, tasks, role, commit):
    """Freeze the production resolver's full import contract before retained trials."""
    imported = _import(role, commit)
    for task in tasks:
        binding = review_binding({}, task.digest, imported)
        assert binding.snapshot is not None
        snapshot = executed_review_snapshot(binding.snapshot, task.digest)
        assert snapshot is not None
        assert snapshot["contract"]["machine_result_role"] == role
        assert snapshot["executed_task_digest"] == task.digest
        await session.execute(
            sa.update(RunGroupTask)
            .where(
                RunGroupTask.group_id == run.group_id,
                RunGroupTask.task_id == task.task_id,
            )
            .values(
                review_snapshot=snapshot,
                machine_result_role=binding.machine_result_role,
            )
        )


@pytest.mark.parametrize("scope", ["row", "run"])
@pytest.mark.parametrize(
    "population", ["integrity", "mixed", "ordinary", "excluded_integrity"]
)
async def test_handoff_machine_roles_preserve_selected_quality_and_provenance(
    client, session, users, population, scope
):
    """Captured roles suppress combined quality without hiding selected attempts."""
    benchmark, tasks = await _benchmark(session, 2)
    runs, attempts = [], []
    for index, rewards in enumerate(((0.2, 0.6), (0.4, 0.8))):
        run = await _launch(session, benchmark, tasks, tasks)
        runs.append(run)
        integrity = population == "integrity" or (population == "mixed" and index == 1)
        await _capture_review_role(
            session,
            run,
            tasks,
            "execution_integrity" if integrity else "task_score",
            f"{index + 1:040x}",
        )
        for task, reward in zip(tasks, rewards, strict=True):
            _, trial = await _trial(
                session,
                run,
                task,
                reward=1.0 if integrity else reward,
                finished_at=FINISHED + timedelta(days=index),
            )
            attempts.append(trial)
    if population == "excluded_integrity":
        run = await _launch(session, benchmark, tasks[:1], tasks)
        runs.append(run)
        await _capture_review_role(
            session, run, tasks[:1], "execution_integrity", f"{3:040x}"
        )
        _, trial = await _trial(
            session, run, tasks[0], reward=1.0, finished_at=FINISHED + timedelta(days=2)
        )
        attempts.append(trial)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
    response = await _save(client, benchmark, settings, group)
    assert response.status_code == 200, response.text
    await session.refresh(benchmark)
    await drain_score_queue(session)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    page = await benchmark_leaderboard(
        session,
        benchmark,
        principal,
        revision=None,
        limit=100,
        offset=0,
        group_id=UUID(group["group_id"]),
    )
    [row] = [*page.items, *page.incomplete]
    assert row.completed_rounds == 2
    assert sum(item.included for item in row.evidence) == 4
    assert {item.trial_id for item in row.evidence} == {
        trial.trial_id for trial in attempts
    }
    expected_coverage = {
        "integrity": {"execution_integrity": 4},
        "mixed": {"task_score": 2, "execution_integrity": 2},
        "ordinary": {"task_score": 4},
        "excluded_integrity": {"task_score": 4, "execution_integrity": 1},
    }[population]
    assert row.machine_measure_coverage == expected_coverage
    if population == "ordinary":
        assert row.mean_score == pytest.approx(0.5)
    else:
        assert row.mean_score is None
        assert row.pass_at_k == {}
    if population == "excluded_integrity":
        [extra] = [item for item in row.evidence if not item.included]
        assert extra.trial_id == attempts[-1].trial_id
        assert extra.score == 1.0 and extra.machine_result_role == "execution_integrity"
    candidate_id = f"row:{row.configuration_id}"
    chosen_attempts = attempts
    chosen_runs = runs
    if scope == "run":
        candidate_id += f"/run:{runs[0].group_id}"
        chosen_attempts = attempts[:2]
        chosen_runs = runs[:1]
        expected_coverage = {
            "execution_integrity" if population == "integrity" else "task_score": 2
        }
    trial_ids = sorted(str(trial.trial_id) for trial in chosen_attempts)
    selection = QaAnalyzeSelection(
        group_id=UUID(group["group_id"]),
        partition_id=page.partition_id,
        revision=page.revision,
        candidate_ids=[candidate_id],
        baseline_id=candidate_id,
        evidence_digest=hashlib.sha256(
            json.dumps(trial_ids, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    assert context["trial_ids"] == trial_ids
    assert context["task_ids"] == sorted(str(task.task_id) for task in tasks)
    assert context["group_ids"] == sorted(str(run.group_id) for run in chosen_runs)
    assert context["selected_jobs"] == {
        str(run.group_id): sorted(
            str(item.job_id) for item in row.evidence if item.group_id == run.group_id
        )
        for run in chosen_runs
    }
    assert context["analyze_selection"] == selection.model_dump(mode="json")
    [saved] = context["analyze_snapshot"]["rows"]
    assert saved["id"] == candidate_id
    assert saved["trial_ids"] == trial_ids
    assert saved["run_ids"] == context["group_ids"]
    assert saved["scored_attempts"] == expected_coverage.get("task_score", 0)
    if population == "integrity" or (scope == "row" and population != "ordinary"):
        assert saved["mean_score"] is None
    else:
        assert saved["mean_score"] == pytest.approx(0.4 if scope == "run" else 0.5)
    assert saved["machine_measure_coverage"] == expected_coverage


@pytest.mark.parametrize("change", ["attempts", "revision", "baseline", "row"])
async def test_handoff_refuses_drift_or_invalid_membership(session, selected, change):
    """A changed group or selection never substitutes a different baseline or scope."""
    benchmark, principal, _, selection = selected
    if change == "attempts":
        selection.evidence_digest = "0" * 64
    elif change == "revision":
        selection.revision = "changed"
    elif change == "baseline":
        selection.baseline_id = "not-selected"
    else:
        selection.candidate_ids.append("row:missing")
    with pytest.raises(HTTPException) as error:
        await analyze_context(session, principal, benchmark.benchmark_id, selection)
    assert error.value.status_code in {409, 422}


async def test_handoff_cannot_accept_client_snapshot_or_widened_scope(
    session, selected
):
    """Canonical server resolution owns selected execution provenance."""
    benchmark, principal, _, selection = selected
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    with pytest.raises(ValueError, match="Extra inputs"):
        QaContext.model_validate(context)
    request = {
        key: value for key, value in context.items() if key != "analyze_snapshot"
    }
    request["trial_ids"] = []
    with pytest.raises(HTTPException, match="Evidence must match"):
        await authorize_context(session, principal, benchmark.benchmark_id, request)


async def test_preview_route_authorizes_and_returns_server_snapshot_without_running(
    client, selected
):
    """The admin preview reads exact evidence without creating a chat or compute."""
    benchmark, _, _, selection = selected
    route = f"/task-qa/benchmarks/{benchmark.benchmark_id}/analyze-context"
    assert (
        await client.post(
            route, headers=as_user(OWNER), json=selection.model_dump(mode="json")
        )
    ).status_code == 403
    response = await client.post(
        route, headers=as_user("dev-admin"), json=selection.model_dump(mode="json")
    )
    assert response.status_code == 200, response.text
    assert response.json()["analyze_selection"] == selection.model_dump(mode="json")
    assert response.json()["analyze_snapshot"]["rows"]
    history = await client.get(
        f"/task-qa/sessions?benchmark_id={benchmark.benchmark_id}",
        headers=as_user("dev-admin"),
    )
    assert history.json()["items"] == []


@pytest.mark.parametrize("race", [None, "revision", "turn"])
async def test_update_resolves_before_lock_and_rechecks_racing_writes(
    client, session, engine, selected, qa, monkeypatch, race
):
    """Canonical reads hold no session lock; a later write still wins admission."""
    from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
    from ge_api.services import task_qa_analyze

    benchmark, principal, _, selection = selected
    row, _ = qa
    stored = await session.get(TaskQaSession, UUID(row["session_id"]))
    stored.benchmark_id = benchmark.benchmark_id
    await session.commit()
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    context.pop("analyze_snapshot")
    order = []
    original = task_qa_analyze.analyze_context

    def record_lock(connection, cursor, statement, parameters, execution_context, many):
        """Observe actual SQL rather than assuming a helper takes the row lock."""
        if "task_qa_sessions" in statement and "FOR UPDATE" in statement:
            order.append("lock")

    async def resolve(*args, **kwargs):
        """Simulate a concurrent context edit or new turn during canonical IO."""
        order.append("resolve")
        if race == "revision":
            await session.execute(
                sa.update(TaskQaSession)
                .where(TaskQaSession.session_id == stored.session_id)
                .values(context_revision=2)
                .execution_options(synchronize_session=False)
            )
        elif race == "turn":
            session.add(
                TaskQaTurn(
                    session_id=stored.session_id,
                    request_id=uuid4(),
                    message="racing turn",
                    context=stored.context,
                    context_revision=1,
                )
            )
            await session.flush()
        return await original(*args, **kwargs)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", record_lock)
    monkeypatch.setattr(task_qa_analyze, "analyze_context", resolve)
    try:
        response = await client.put(
            f"/task-qa/sessions/{row['session_id']}/context",
            json={"expected_revision": 1, "context": context},
            headers=as_user("dev-admin"),
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record_lock)
    assert order == ["resolve", "lock"]
    assert response.status_code == (409 if race else 200), response.text
    if race:
        await session.refresh(stored)
        assert stored.context.get("analyze_snapshot") is None
    if race == "revision":
        assert "another tab" in response.text
    elif race == "turn":
        assert "active turn" in response.text
    else:
        assert response.json()["context_revision"] == 2
        assert response.json()["context"]["analyze_snapshot"]


async def test_analyze_analysis_ids_require_matching_scope_and_authorization(
    client, session, selected
):
    """Nested report IDs agree with the context and still require independent access."""
    benchmark, principal, _, selection = selected
    selection.analysis_ids = [uuid4()]
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    context.pop("analyze_snapshot")
    context["analysis_ids"] = []
    with pytest.raises(HTTPException, match="Evidence must match"):
        await authorize_context(session, principal, benchmark.benchmark_id, context)
    route = f"/task-qa/benchmarks/{benchmark.benchmark_id}/analyze-context"
    response = await client.post(
        route, headers=as_user("dev-admin"), json=selection.model_dump(mode="json")
    )
    assert response.status_code == 404, response.text
    assert "analysis is unavailable" in response.text


@pytest.mark.parametrize("outside", [False, True])
async def test_multi_run_row_report_is_accepted_when_its_jobs_are_selected(
    session, selected, outside
):
    """A row spanning runs is analysed as a jobs target, which carries no run group."""
    benchmark, principal, _, selection = selected
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    jobs = [UUID(job) for row in context["selected_jobs"].values() for job in row]
    report = Analysis(
        target_kind="jobs",
        producer="run-analysis@0.1.0",
        submitted_by=principal.user_id,
        status="ready",
        manifest_digest="sha256:" + "a" * 64,
        file_count=1,
        unpacked_bytes=1,
    )
    session.add(report)
    await session.flush()
    if outside:
        jobs.append((await _job(session, principal.user_id)).job_id)
    for job_id in jobs:
        session.add(AnalysisJob(analysis_id=report.analysis_id, job_id=job_id))
    await session.commit()
    context.pop("analyze_snapshot")
    context["analysis_ids"] = [str(report.analysis_id)]
    context["analyze_selection"]["analysis_ids"] = [str(report.analysis_id)]
    if outside:
        with pytest.raises(HTTPException, match="underlying this analysis"):
            await authorize_context(session, principal, benchmark.benchmark_id, context)
        return
    frozen = await authorize_context(
        session, principal, benchmark.benchmark_id, context
    )
    assert frozen["analysis_ids"] == [str(report.analysis_id)]


@pytest.mark.parametrize("comparison", [False, True])
async def test_small_handoff_skips_unrelated_usage(
    client, session, users, request, comparison
):
    """An off-page row resolves without the receipt reads for 59 sibling models."""
    from test_custom_benchmark_leaderboard import _launch
    from test_custom_benchmark_rounds_api import _benchmark

    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    for index in range(60):
        await _trial(session, run, tasks[0], model=f"model-{index:02}", cost=0.01)
    settings = await _settings(client, benchmark)
    group = settings["groups"][0]
    if comparison:
        group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
        response = await _save(client, benchmark, settings, group)
        assert response.status_code == 200, response.text
    await session.refresh(benchmark)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    await drain_score_queue(session)
    usage_reads = []

    def record_read(_conn, _cursor, statement, parameters, *_args):
        """Count the run roots each stored-usage read asks for."""
        if "trial_outcomes.usage" in statement:
            usage_reads.append(
                next(len(value) for value in parameters if isinstance(value, list))
            )

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", record_read)
    request.addfinalizer(
        lambda: sa.event.remove(sa.engine.Engine, "before_cursor_execute", record_read)
    )
    arguments = {"revision": None, "group_id": UUID(group["group_id"])}
    ordinary = await benchmark_leaderboard(
        session, benchmark, principal, limit=50, offset=0, **arguments
    )
    assert ordinary.total == 60
    assert usage_reads == [50]
    assert ordinary.items[0].usage.cost_usd == pytest.approx(0.01)
    await drain_score_queue(session)
    off_page = await benchmark_leaderboard(
        session, benchmark, principal, limit=1, offset=59, **arguments
    )
    row = off_page.items[0]
    ids = sorted({str(item.trial_id) for item in row.evidence})
    candidate_id = f"row:{row.configuration_id}"
    selection = QaAnalyzeSelection(
        group_id=UUID(group["group_id"]),
        partition_id=off_page.partition_id,
        revision=off_page.revision,
        candidate_ids=[candidate_id],
        baseline_id=candidate_id,
        evidence_digest=hashlib.sha256(
            json.dumps(ids, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    usage_reads.clear()
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    assert context["trial_ids"] == ids
    assert [row["id"] for row in context["analyze_snapshot"]["rows"]] == [candidate_id]
    assert usage_reads == []
