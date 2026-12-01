"""Analyze handoffs preserve canonical rows, grouping and immutable trial provenance."""

import hashlib
import json
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyses_api_support import _job
from custom_benchmark_rounds_api_support import OWNER, _trial
from fastapi import HTTPException
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import (
    comparison_document,
    seed_comparison_evidence,
    store_groups,
)
from test_leaderboard_model_lifetime import _setup
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture

from ge_api.db.tables import Analysis, AnalysisJob, CustomBenchmark
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    model_group_page,
)
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.task_qa import authorize_context, selected_context
from ge_api.services.task_qa_analyze import analyze_context, retain_analyze_snapshot
from ge_api.task_qa_schemas import QaAnalyzeSelection, QaContext, QaEvidenceFilter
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
        evidence_digest=hashlib.sha256(
            json.dumps(trials, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    return benchmark, principal, page, selection


async def test_handoff_keeps_model_reasoning_rows_and_every_attempt(session, selected):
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
    assert {
        row["configuration"]["effective_reasoning_effort"]
        for row in context["analyze_snapshot"]["rows"]
    } == {"high", "medium"}
    assert "baseline_id" not in context["analyze_selection"]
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
    ids = sorted({str(item.trial_id) for item in row.evidence if item.group_id == run})
    selection.evidence_digest = hashlib.sha256(
        json.dumps(ids, separators=(",", ":")).encode()
    ).hexdigest()
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    assert context["group_ids"] == [str(run)]
    assert context["trial_ids"] == ids
    assert context["analyze_snapshot"]["rows"][0]["id"] == selection.candidate_ids[0]
    scores = [
        item.score for item in row.evidence if item.group_id == run and item.included
    ]
    saved = context["analyze_snapshot"]["rows"][0]
    assert saved["mean_score"] == pytest.approx(sum(scores) / len(scores))
    assert saved["scored_attempts"] == len(scores)


@pytest.mark.parametrize("change", ["attempts", "revision", "row"])
async def test_handoff_refuses_drift_or_invalid_membership(session, selected, change):
    """A changed group or selection never substitutes a different scope."""
    benchmark, principal, _, selection = selected
    if change == "attempts":
        selection.evidence_digest = "0" * 64
    elif change == "revision":
        selection.revision = "changed"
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
    from custom_benchmark_leaderboard_support import _launch
    from custom_benchmark_rounds_api_support import _benchmark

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
    usage_reads = []
    # The drain's board pass reads every row's usage; count only the page read.
    await drain_score_queue(session)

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


async def test_stored_handoff_with_a_baseline_still_validates_and_keeps_its_snapshot(
    session, selected
):
    """Older chats keep their snapshot through a permission edit."""
    benchmark, principal, _, selection = selected
    resolved = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    # The earlier writer stored `selection.model_dump` plus its baseline.
    stored = {
        **resolved,
        "analyze_selection": {
            **resolved["analyze_selection"],
            "baseline_id": selection.candidate_ids[0],
        },
    }
    request = QaContext.model_validate(
        {key: value for key, value in stored.items() if key != "analyze_snapshot"}
    )
    assert "baseline_id" not in request.analyze_selection.model_dump()
    updated = retain_analyze_snapshot(
        {**request.model_dump(mode="json"), "editable_paths": ["prompt.md"]}, stored
    )
    assert updated["analyze_snapshot"] == resolved["analyze_snapshot"]


def test_stored_model_keys_filter_in_todays_shape_still_validates():
    """A filter holding a model key digest, as the picker saved it, is unchanged."""
    digest = hashlib.sha256(b"model").hexdigest()
    saved = {
        "comparison_id": "00000000-0000-0000-0000-000000000000",
        "model": "",
        "model_keys": [digest],
        "task_ids": None,
        "harness": "",
        "version": "",
        "run_id": "",
    }
    assert QaEvidenceFilter.model_validate(saved).model_keys == [digest]
    assert QaContext.model_validate({"evidence_filter": saved}).evidence_filter


def test_a_standard_selection_names_its_group_and_a_model_selection_does_not():
    """Standard resolves one saved group; Model groups has one setup per benchmark."""
    digest = "0" * 64
    base = {"revision": "r", "candidate_ids": ["row:x"], "evidence_digest": digest}
    with pytest.raises(ValueError, match="group_id"):
        QaAnalyzeSelection.model_validate(base)
    assert QaAnalyzeSelection.model_validate({**base, "grouping": "models"})


@pytest.fixture
async def model_selected(session, users):
    """A saved setup of two groups of one model, with graded evidence."""
    _, saved = await _setup(session, "benchmark", evidence=True)
    return await _model_selection(session, saved)


async def _model_selection(session, saved):
    """The owner's selection of every group on the model page, and its trials."""
    benchmark = await session.get(CustomBenchmark, saved.owner.owner_id)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    context = await model_group_context(
        session, ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    )
    page = await model_group_page(session, context, limit=50, include_usage=False)
    rows = [*page.items, *page.incomplete]
    trials = sorted({str(item.trial_id) for row in rows for item in row.evidence})
    selection = QaAnalyzeSelection(
        grouping="models",
        revision=page.revision,
        candidate_ids=list(
            dict.fromkeys(f"group:{row.model_group_id}" for row in rows)
        ),
        evidence_digest=hashlib.sha256(
            json.dumps(trials, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    return benchmark, principal, page, selection, trials


async def test_a_run_narrowed_model_row_keeps_its_group_name(session, model_selected):
    """A candidate narrowed to one run of a model group still names that group, so two
    groups of one model stay apart in the frozen snapshot."""
    benchmark, principal, page, selection, _ = model_selected
    row = page.items[0]
    run = str(row.evidence[0].group_id)
    trials = sorted({str(i.trial_id) for i in row.evidence if str(i.group_id) == run})
    selection.candidate_ids = [f"group:{row.model_group_id}/run:{run}"]
    selection.evidence_digest = hashlib.sha256(
        json.dumps(trials, separators=(",", ":")).encode()
    ).hexdigest()

    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )

    [frozen] = context["analyze_snapshot"]["rows"]
    assert frozen["model_group"] == row.model_group_name


async def test_an_empty_model_group_adds_no_attempts_to_a_handoff(session, users):
    """A saved group with no graded attempts yet is handed off as a row with none beside
    the groups that have them; a selection with no attempts at all is refused."""
    _, saved = await _setup(session, "benchmark", evidence=True)
    current = await groups.read_model_settings(session, saved)
    unrun = current.groups[0].model_copy(
        update={"group_id": uuid4(), "name": "Unrun model", "model_name": "unrun-model"}
    )
    saved = await groups.write_model_settings(
        session,
        saved,
        groups.LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=current.task_ids,
            groups=[*current.groups, unrun],
        ),
    )
    await drain_score_queue(session)
    benchmark, principal, page, selection, trials = await _model_selection(
        session, saved
    )
    assert [row.model_group_name for row in page.items if not row.evidence] == [
        "Unrun model"
    ]

    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )

    rows = {row["model_group"]: row for row in context["analyze_snapshot"]["rows"]}
    assert rows["Unrun model"]["scored_attempts"] == 0
    assert rows["Unrun model"]["trial_ids"] == []
    assert context["trial_ids"] == trials
    selection.candidate_ids = [f"group:{unrun.group_id}"]
    selection.evidence_digest = hashlib.sha256(b"[]").hexdigest()
    with pytest.raises(HTTPException) as error:
        await analyze_context(session, principal, benchmark.benchmark_id, selection)
    assert error.value.status_code == 409
    assert "no graded attempts" in error.value.detail


async def test_handoff_resolves_model_group_rows_and_keeps_groups_of_one_model_apart(
    session, model_selected
):
    """Two groups of one model share a configuration id yet stay two frozen rows."""
    benchmark, principal, page, selection, trials = model_selected
    context = await analyze_context(
        session, principal, benchmark.benchmark_id, selection
    )
    snapshot = context["analyze_snapshot"]
    assert snapshot["group_name"] == "Model groups"
    assert [row["id"] for row in snapshot["rows"]] == selection.candidate_ids
    assert len(selection.candidate_ids) == 2
    assert {row["model_group"] for row in snapshot["rows"]} == {
        "First model",
        "Second model",
    }
    assert context["trial_ids"] == trials
    assert context["analyze_selection"]["grouping"] == "models"
    assert context["analyze_selection"]["group_id"] is None


@pytest.mark.parametrize("change", ["attempts", "revision", "row"])
async def test_model_handoff_refuses_drift_or_an_unknown_group(
    session, model_selected, change
):
    """A changed setup, trial set or missing group is refused, not substituted."""
    benchmark, principal, _, selection, _ = model_selected
    if change == "attempts":
        selection.evidence_digest = "0" * 64
    elif change == "revision":
        selection.revision = "changed"
    else:
        selection.candidate_ids.append(f"group:{uuid4()}")
    with pytest.raises(HTTPException) as error:
        await analyze_context(session, principal, benchmark.benchmark_id, selection)
    assert error.value.status_code == 409


async def _refused_while_building(
    session, monkeypatch, benchmark, principal, selection
):
    """Analyze the selection while its page is Building; return the refusal."""
    from ge_api.leaderboard_model_schemas import LeaderboardModelPage
    from ge_api.schemas import BenchmarkLeaderboardPage
    from ge_api.services import task_qa_analyze
    from ge_api.services.stored_leaderboard import building_page

    owner = ("benchmark", benchmark.benchmark_id)
    standard = selection.grouping == "standard"

    async def building(*_args, **_kwargs):
        """The page a saved group answers before its first build."""
        if standard:
            return building_page(
                BenchmarkLeaderboardPage,
                owner,
                "missing",
                benchmark_id=benchmark.benchmark_id,
                group_id=selection.group_id,
                partition_id=selection.partition_id,
                limit=50,
                offset=0,
            )
        return building_page(
            LeaderboardModelPage,
            owner,
            "missing",
            benchmark_id=benchmark.benchmark_id,
            ignore_task_versions=True,
            limit=50,
            offset=0,
        )

    name = "read_leaderboard" if standard else "model_group_page"
    monkeypatch.setattr(task_qa_analyze, name, building)
    with pytest.raises(HTTPException) as error:
        await analyze_context(session, principal, benchmark.benchmark_id, selection)
    return error.value


async def test_a_building_group_is_refused_as_building_not_as_changed(
    session, selected, monkeypatch
):
    """A group whose page is Building has no rows yet, so Task QA says so instead of
    asking for a refresh that cannot help until its build lands."""
    benchmark, principal, _, selection = selected
    refusal = await _refused_while_building(
        session, monkeypatch, benchmark, principal, selection
    )
    assert refusal.status_code == 409 and "still building" in refusal.detail


async def test_a_building_model_setup_is_refused_as_building_not_as_changed(
    session, model_selected, monkeypatch
):
    """The model groups read says the same of a setup whose page is Building."""
    benchmark, principal, _, selection, _ = model_selected
    refusal = await _refused_while_building(
        session, monkeypatch, benchmark, principal, selection
    )
    assert refusal.status_code == 409 and "still building" in refusal.detail
