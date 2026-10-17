"""Analyze handoffs preserve canonical rows, baseline and immutable trial provenance."""

import hashlib
import json
from uuid import UUID

import pytest
from fastapi import HTTPException
from leaderboard_groups_support import comparison_document, seed_comparison_evidence
from test_custom_benchmark_rounds_api import OWNER, _trial
from test_leaderboard_groups import _save, _settings

from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.task_qa import authorize_context, selected_context
from ge_api.services.task_qa_analyze import analyze_context, retain_analyze_snapshot
from ge_api.task_qa_schemas import QaAnalyzeSelection, QaContext
from ge_api.testing import as_user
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
    benchmark.leaderboard_groups = []
    await session.flush()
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
