"""Shared model metadata signals reader evidence without changing reader policy."""

from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _slot_revision,
    _trial,
)
from fastapi import FastAPI, HTTPException, Request
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_leaderboard_model_refresh import _settings

from ge_api.db.tables import LeaderboardModelSettings, TrialReward, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.deps import get_current_user, get_services
from ge_api.routers import leaderboard_model_groups, sync_reads
from ge_api.services import analyze_rebuild
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.sync_reads import issue_token
from ge_api.settings import ApiSettings
from ge_api.testing import setup_page, stored_setup
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Role

PEER = "model-scope-peer"
OPERATOR = "model-scope-operator"
KEY = "model-reader-scope-test-key-long-enough"


def _app(factory):
    """Use committed identity, REST policy and the real Zero permission endpoint."""
    app = FastAPI()
    app.include_router(leaderboard_model_groups.router)
    app.include_router(sync_reads.router)
    app.state.sessionmaker = factory
    app.state.api_settings = ApiSettings(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    identity = DatabasePrincipalRepository(factory)
    app.state.services = SimpleNamespace(identity=identity)

    async def current_user(request: Request):
        """Resolve every REST request against the committed account state."""
        principal = await identity.principal_for(request.headers["X-Dev-User"])
        if principal is None:
            raise HTTPException(401, "inactive account")
        return principal

    def services():
        """Expose only the identity port this isolated authorization app uses."""
        return app.state.services

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_services] = services
    return app


async def _seed(session, change):
    """Create public evidence plus one reader's already-launched private work."""
    session.add_all(
        User(user_id=user, role=Role.CONTRIBUTOR) for user in (OWNER, STRANGER, PEER)
    )
    session.add(User(user_id=OPERATOR, role=Role.ADMIN))
    await session.flush()
    benchmark, tasks = await _benchmark(session, 1)
    for user in (STRANGER, PEER):
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=user,
                granted_by=OWNER,
                can_edit=False,
            )
        )
    shared = await _group(session, benchmark, tasks)
    await _trial(session, shared, tasks[0], reward=0.2)
    private = await _group(session, benchmark, tasks, submitted_by=STRANGER)
    private.owner_only = change != "draft"
    digest = (
        await _slot_revision(session, private, tasks[0])
        if change == "draft"
        else tasks[0].digest
    )
    _, trial = await _trial(
        session,
        private,
        tasks[0],
        reward=0.8 if change == "regrade" else None,
        submitted_by=STRANGER,
        digest=digest,
    )
    settings, _ = await _settings(session, benchmark, tasks)
    other, other_tasks = await _benchmark(session, 1)
    control, _ = await _settings(session, other, other_tasks)
    # Production saves a setup and scores its trials in separate requests and commits.
    forget_for_harness(session)
    return benchmark, settings, control, trial


@pytest.mark.parametrize("change", ["score", "draft", "regrade"])
async def test_nonpreparer_evidence_signals_shared_metadata_without_leaking_scores(
    isolated_engine, change
):
    """Private scoring marks shared metadata while each REST view stays scoped."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        benchmark, settings, control, trial = await _seed(seed, change)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)

    async def kept(session, setup):
        """The setup's rebuild signal and its stored row's page, build time and id."""
        row = await stored_setup(session, setup)
        return setup.updated_at, row.page, row.computed_at, row.page_id

    async with factory() as before:
        prepared = await before.get(LeaderboardModelSettings, settings.id)
        untouched = await before.get(LeaderboardModelSettings, control.id)
        page = await setup_page(before, prepared)
        assert page["items"][0]["mean_score"] == pytest.approx(0.2)
        previous = prepared.updated_at
        snapshot = await kept(before, untouched)
    async with factory() as writer:
        if change == "regrade":
            await writer.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id == trial.trial_id)
                .values(value=1.0)
            )
        else:
            writer.add(
                TrialReward(
                    trial_id=trial.trial_id,
                    dimension="reward",
                    status=RewardStatus.SCORED,
                    value=1.0,
                )
            )
        await writer.commit()
    async with factory() as check:
        prepared = await check.get(LeaderboardModelSettings, settings.id)
        untouched = await check.get(LeaderboardModelSettings, control.id)
        assert prepared.dirty and prepared.updated_at > previous
        assert not untouched.dirty
        assert await kept(check, untouched) == snapshot
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as check:
        prepared = await check.get(LeaderboardModelSettings, settings.id)
        assert not prepared.dirty
        page = await setup_page(check, prepared)
        assert page["items"][0]["mean_score"] == pytest.approx(0.2)
    app = _app(factory)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
        for user in (STRANGER, PEER, OWNER):
            response = await client.get(url, headers={"X-Dev-User": user})
            assert response.status_code == 200, response.text
            row = response.json()["items"][0]
            assert row["mean_score"] == pytest.approx(0.6 if user == STRANGER else 0.2)
            assert (
                str(trial.trial_id) in {e["trial_id"] for e in row["evidence"]}
            ) == (user == STRANGER)


@pytest.mark.parametrize("change", ["role", "is_active"])
async def test_unshared_operator_revocation_reauthorizes_existing_sync_token(
    isolated_engine, change
):
    """A token retains no operator role or revoked model page grant."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        _, _, control, _ = await _seed(seed, "score")
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as read:
        stored = await stored_setup(read, control)
    app = _app(factory)
    identity = app.state.services.identity
    principal = await identity.principal_for(OPERATOR)
    token = issue_token(principal, app.state.api_settings)["token"]
    headers = {"authorization": f"Bearer {token}"}
    # The control benchmark holds no run, so only the role decides an unshared reader.
    selection = {"settingsId": str(control.id), "owner": "benchmark"}
    request = {"pages": [selection]}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        url = (
            f"/custom-benchmarks/{control.custom_benchmark_id}"
            "/leaderboard/model-groups/settings"
        )
        before = await client.post("/sync/authorize", headers=headers, json=request)
        assert before.status_code == 200, before.text
        assert before.json()["pages"] == [{**selection, "page_id": str(stored.page_id)}]
        before_rest = await client.get(url, headers={"X-Dev-User": OPERATOR})
        assert before_rest.status_code == 200, before_rest.text
        async with factory() as writer:
            await writer.execute(
                sa.update(User)
                .where(User.user_id == OPERATOR)
                .values({change: Role.CONTRIBUTOR if change == "role" else False})
            )
            await writer.commit()
        after = await client.post("/sync/authorize", headers=headers, json=request)
        assert after.status_code == (200 if change == "role" else 401), after.text
        if change == "role":
            assert after.json()["pages"] == []
        after_rest = await client.get(url, headers={"X-Dev-User": OPERATOR})
        assert after_rest.status_code == (404 if change == "role" else 401), (
            after_rest.text
        )
        owner = await client.get(url, headers={"X-Dev-User": OWNER})
        assert owner.status_code == 200, owner.text
    async with factory() as check:
        assert not (await check.get(LeaderboardModelSettings, control.id)).dirty
