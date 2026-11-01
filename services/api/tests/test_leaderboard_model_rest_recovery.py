"""Saved model pages recover failed preparation through their authorized REST reads."""

from uuid import uuid4

import pytest
from test_analyze_board import _scored
from test_analyze_board_public import _dataset, _round
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_dataset_groups import _own_round

from ge_api.deps import get_session
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import analyze_rebuild
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.leaderboard_model_refresh import marked_model_group_owners
from ge_api.testing import as_user, drain_score_queue, worker_sessions
from ge_core.ports.identity import Principal, Role


async def _saved(session, audience):
    """Save a model using real benchmark, community or personal evidence."""
    if audience == "benchmark":
        benchmark, tasks, _ = await _scored(session)
        owner_id, model, expected = benchmark.benchmark_id, "model-a", 0.6
        owner = groups.ModelGroupOwner(
            owner_id, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), benchmark
        )
        url, params = f"/custom-benchmarks/{owner_id}/leaderboard/model-groups", {}
    else:
        owner_id, tasks, _ = await _dataset(session, tasks=1)
        if audience == "custom":
            await _own_round(session, owner_id, tasks, OWNER)
        else:
            await _round(session, tasks, rewards=(0.7,))
        principal = Principal(
            user_id=ADMIN if audience == "public" else OWNER,
            role=Role.ADMIN if audience == "public" else Role.CONTRIBUTOR,
        )
        owner = groups.ModelGroupOwner(owner_id, principal, kind=audience)
        model, expected = "gpt-test", 1.0 if audience == "custom" else 0.7
        url = f"/datasets/{owner_id}/leaderboard/model-groups"
        params = {"kind": audience}
    await drain_score_queue(session, rebuild=False)
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    body = LeaderboardModelSettingsWrite(
        version=current.version,
        task_ids=[task.task_id for task in tasks],
        groups=[
            LeaderboardModelGroupDefinition(
                group_id=uuid4(),
                name="Saved model",
                model_provider="openai",
                model_name=model,
                reasoning_effort="high",
                task_version_from=1,
                task_version_to=1,
                harness_versions={"codex": ["1.0.0"]},
            )
        ],
    )
    saved = await groups.write_model_settings(session, context, body)
    session.sync_session.info.pop(REBUILD_KEY, None)
    return saved, body, url, params, expected


def _rest_commits(api_app, session, monkeypatch):
    """Use the actual request dependency and record owner batches after its commit."""
    sessions = worker_sessions(session)
    api_app.dependency_overrides.pop(get_session)
    api_app.state.sessionmaker = sessions
    started = []

    def record(owners):
        """Keep each committed, deduplicated owner batch without starting Temporal."""
        started.append(set(owners))

    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", record)
    return sessions, started


@pytest.mark.parametrize("audience", ["benchmark", "public"])
async def test_rest_read_retries_failed_saved_preparation(
    client, api_app, session, users, monkeypatch, audience
):
    """A failed worker stops; REST serves live scores and commits one owner retry."""
    context, _, url, params, expected = await _saved(session, audience)
    sessions, started = _rest_commits(api_app, session, monkeypatch)
    owner = (
        "benchmark" if audience == "benchmark" else "dataset",
        context.owner.owner_id,
    )
    updated_at = context.row.updated_at
    scorer = groups.score_samples

    async def transient_failure(*args, **kwargs):
        """Fail the first worker's real scoring path without changing its dirty mark."""
        raise RuntimeError("transient model preparation failure")

    monkeypatch.setattr(groups, "score_samples", transient_failure)
    assert not await analyze_rebuild.rebuild_owner(sessions, *owner)
    await session.refresh(context.row)
    assert context.row.dirty and context.row.updated_at == updated_at
    assert context.row.aggregate_page is None
    assert started == []

    monkeypatch.setattr(groups, "score_samples", scorer)
    live = await client.get(url, params=params, headers=as_user(OWNER))
    assert live.status_code == 200, live.text
    assert live.json()["items"][0]["mean_score"] == pytest.approx(expected)
    assert live.json()["computed_at"] is None
    assert started == [{owner}]
    await session.refresh(context.row)
    assert context.row.dirty
    assert context.row.updated_at == updated_at

    started.clear()
    assert not await analyze_rebuild.rebuild_owner(sessions, *owner)
    await session.refresh(context.row)
    assert not context.row.dirty and context.row.aggregate_page is not None
    assert started == []

    async def prepared_only(*args, **kwargs):
        """Require subsequent reads to reuse preparation rather than rescore live."""
        raise AssertionError("recovered saved page rescored live")

    monkeypatch.setattr(groups, "score_samples", prepared_only)
    prepared = await client.get(url, params=params, headers=as_user(OWNER))
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["items"][0]["mean_score"] == pytest.approx(expected)
    assert prepared.json()["computed_at"] is not None
    assert started == []


async def test_personal_page_scores_live_and_never_asks_a_worker(
    client, api_app, session, users, monkeypatch
):
    """A personal setup keeps no page: each read scores live and wakes nothing."""
    context, _, url, params, expected = await _saved(session, "custom")
    _, started = _rest_commits(api_app, session, monkeypatch)

    async def forbidden(*_args, **_kwargs):
        """Reject hashing evidence for a page a personal setup can never reuse."""
        raise AssertionError("a personal read hashed its evidence")

    monkeypatch.setattr(groups, "_fingerprint", forbidden)
    for _ in range(2):
        live = await client.get(url, params=params, headers=as_user(OWNER))
        assert live.status_code == 200, live.text
        assert live.json()["items"][0]["mean_score"] == pytest.approx(expected)
        assert live.json()["computed_at"] is None
    await session.refresh(context.row)
    assert not context.row.dirty and context.row.aggregate_page is None
    assert started == []
    assert not await marked_model_group_owners(session)


@pytest.mark.parametrize("audience", ["benchmark", "public", "custom"])
async def test_preview_and_other_owners_do_not_retry_saved_preparation(
    client, api_app, session, users, monkeypatch, audience
):
    """Dirty rows cannot queue retries through a preview or another owner's read."""
    context, body, url, params, _ = await _saved(session, audience)
    _, started = _rest_commits(api_app, session, monkeypatch)
    preview = await client.post(
        f"{url}/preview",
        params=params,
        headers=as_user(OWNER),
        json=body.model_dump(mode="json"),
    )
    assert preview.status_code == 200, preview.text
    assert started == []
    if audience == "public":
        params = {"kind": "custom"}
    unrelated = await client.get(url, params=params, headers=as_user(STRANGER))
    assert unrelated.status_code == (404 if audience == "benchmark" else 200)
    if audience != "benchmark":
        assert unrelated.json()["total"] == 0
    await session.refresh(context.row)
    assert context.row.dirty == (audience != "custom")
    assert started == []
