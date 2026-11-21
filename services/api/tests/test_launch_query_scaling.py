"""A run group launch runs the same statements however many tasks it holds."""

import gc
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _listed_codex,
    _oauth_credential,
    _stub_lane_reasons,
)
from test_jobs_api import _store_openrouter_list

from ge_api.db.tables import (
    JobCredential,
    JobSubmission,
    RunGroupSummaryAsk,
    ScoreRefreshQueue,
)
from ge_api.services.score_drain import set_score_drain_starter
from ge_api.testing import as_user, seed_cli_listing, statement_log
from ge_core.models.credential import CredentialProvider, CredentialRole
from ge_core.ports.model_gateway import (
    GatewayKind,
    ModelPrice,
    ModelRoute,
    ModelRouteTarget,
    ProviderRuntimeRoute,
)


async def _bindings(session, response) -> list[dict[CredentialRole, UUID]]:
    """Each child job's credentials by role, one entry per child the launch made."""
    jobs = [UUID(child["job_id"]) for child in response.json()["children"]]
    bound: dict[UUID, dict[CredentialRole, UUID]] = {job: {} for job in jobs}
    rows = await session.execute(
        sa.select(
            JobCredential.job_id, JobCredential.role, JobCredential.credential_id
        ).where(JobCredential.job_id.in_(jobs))
    )
    for job, role, credential in rows:
        bound[job][role] = credential
    return list(bound.values())


@pytest.fixture
def drain_starter():
    """Production's API names a drain starter, so a launch leaves bulk scores queued."""

    async def started() -> None:
        """Start nothing; the worker's drain is out of scope here."""

    set_score_drain_starter(started)
    yield
    set_score_drain_starter(None)


@pytest.mark.parametrize(
    ("judged", "named"), [(False, True), (True, True), (False, False)]
)
async def test_each_added_task_adds_no_statement(
    client, session, users, monkeypatch, fake_catalogs, drain_starter, judged, named
):
    """2026-11-01: a 254-task codex launch ran 2,846 statements, about 11 per task,
    because every task re-read the same sign-in, model list, release and clock."""
    del fake_catalogs
    dataset_id, tasks = await _benchmark(session, count=8)
    sign_in = _oauth_credential(label="OAI Main", default=True)
    session.add(sign_in)
    await session.flush()
    await _listed_codex(session, str(sign_in.credential_id), slugs=["gpt-6-astra"])
    judging = {}
    if judged:
        judge_key = await client.post(
            "/settings/credentials",
            json={
                "provider": "openai",
                "kind": "api_key",
                "label": "scaling_judge",
                "secret": "sk-proj-" + "J3yMq0r" * 7,
            },
            headers=as_user(USER),
        )
        assert judge_key.status_code == 201, judge_key.text
        judging = {
            "env": {"REWARDKIT_JUDGE": "codex"},
            "judge_credential_id": judge_key.json()["credential_id"],
        }

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        """Every task resolves to one gcpbatch plan, as production's do."""
        plan = {"project_id": "p", "region": "us-east1", "machine_type": "n2"}
        return [("gcpbatch", plan) for _task in tasks]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolved_sandboxes
    )

    async def launch(count: int) -> tuple[int, list]:
        """Launch the first *count* tasks; return its statements and child bindings."""
        # Earlier writes share this test's transaction; a production launch commits
        # its own, so it never projects scores or recalculates groups queued before it.
        await session.execute(sa.delete(ScoreRefreshQueue))
        await session.execute(sa.delete(RunGroupSummaryAsk))
        body = {
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks[:count]],
            },
            "idempotency_key": f"statements-{count}",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-6-astra"],
                # Unnamed, the launch picks the default sign-in for itself.
                **({"credential_id": str(sign_in.credential_id)} if named else {}),
                "n_attempts": 1,
                "sandbox": {"provider": "gcpbatch"},
                **judging,
            },
        }
        # A busy API runs GC often, which drops rows the session holds weakly.
        thresholds = gc.get_threshold()
        gc.set_threshold(1, 1, 1)
        try:
            with statement_log(session) as statements:
                response = await client.post(
                    "/run-groups", json=body, headers=as_user(USER)
                )
        finally:
            gc.set_threshold(*thresholds)
        assert response.status_code == 202, response.text
        return (
            len([s for s in statements if "SAVEPOINT" not in s]),
            await _bindings(session, response),
        )

    # The first launch pays one-time reads a running API already holds.
    await launch(1)
    (two, _), (eight, bound) = await launch(2), await launch(8)

    assert eight == two
    expected = {CredentialRole.AGENT: sign_in.credential_id}
    if judged:
        expected[CredentialRole.JUDGE] = UUID(judging["judge_credential_id"])
    assert bound == [expected] * 8


class _PricedOpenRouter:
    """A model gateway that prices every exact target, as OpenRouter's does."""

    async def prepare_run(self, selection, credential, ceiling, *, spent_usd=0.0):
        """One priced route on *credential* for every target in *selection*."""
        del ceiling, spent_usd
        now = datetime.now(UTC)
        price = ModelPrice(
            input_usd_per_token=Decimal("0.000001"),
            output_usd_per_token=Decimal("0.000002"),
            observed_at=now,
        )
        return ModelRoute(
            route_id=uuid4(),
            gateway_kind=GatewayKind.DIRECT_OPENROUTER,
            provider=CredentialProvider.OPENROUTER,
            credential_id=credential.credential_id,
            credential_source=credential.source,
            endpoint="https://openrouter.example/api/v1",
            catalog_observed_at=now,
            fresh_until=now + timedelta(minutes=5),
            targets=tuple(
                ModelRouteTarget(
                    ordinal=ordinal,
                    harness=target.harness,
                    provider_model_id=target.provider_model_id,
                    harbor_model_name=f"openrouter/{target.provider_model_id}",
                    price=price,
                )
                for ordinal, target in enumerate(selection.targets)
            ),
            total_estimated_usd=Decimal("0.3") * len(selection.targets),
            runtime=ProviderRuntimeRoute(
                api_key_env="OPENROUTER_API_KEY",
                base_url_env="OPENROUTER_BASE_URL",
                base_url="https://openrouter.example/api/v1",
            ),
        )


async def test_an_exact_target_launch_lists_credentials_once(
    client, session, users, monkeypatch, fake_catalogs, drain_starter
):
    """An exact-target launch reads the user's OpenRouter key once, not once per task:
    picked from the stored list when unnamed, and held across the fan-out when named."""
    del fake_catalogs
    await _store_openrouter_list(session)
    dataset_id, tasks = await _benchmark(session, count=8)
    key = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "scaling_openrouter",
            "secret": "sk-or-v1-" + "Sc4l1nG" * 7,
        },
        headers=as_user(USER),
    )
    assert key.status_code == 201, key.text
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.services = replace(app.state.services, model_gateway=_PricedOpenRouter())

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        """Every task resolves to one gcpbatch plan, as production's do."""
        plan = {"project_id": "p", "region": "us-east1", "machine_type": "n2"}
        return [("gcpbatch", plan) for _task in tasks]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolved_sandboxes
    )

    async def launch(count: int, named: bool) -> tuple[int, int, list]:
        """Launch *count* tasks; return its list and by-id key reads and bindings."""
        await session.execute(sa.delete(ScoreRefreshQueue))
        await session.execute(sa.delete(RunGroupSummaryAsk))
        body = {
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks[:count]],
            },
            "idempotency_key": f"targets-{count}-{named}",
            "run": {
                "agents": [],
                "targets": [
                    {"harness": "goose", "provider_model_id": "openai/gpt-4.1"}
                ],
                "agent_options": {"reasoning_effort": "medium"},
                **({"credential_id": key.json()["credential_id"]} if named else {}),
                "n_attempts": 1,
                "sandbox": {"provider": "gcpbatch"},
            },
        }
        thresholds = gc.get_threshold()
        gc.set_threshold(1, 1, 1)
        try:
            with statement_log(session) as statements:
                response = await client.post(
                    "/run-groups", json=body, headers=as_user(USER)
                )
        finally:
            gc.set_threshold(*thresholds)
        assert response.status_code == 202, response.text
        keys = [s for s in statements if "FROM user_credentials" in s]
        listed = [s for s in keys if "ORDER BY user_credentials.created_at" in s]
        by_id = [s for s in keys if "user_credentials.credential_id = " in s]
        return len(listed), len(by_id), await _bindings(session, response)

    # Each priced route still refreshes its key per task, by design, so the named
    # launch must add no read per task beyond what the unnamed one does.
    expected = [{CredentialRole.AGENT: UUID(key.json()["credential_id"])}] * 8
    for named in (False, True):
        await launch(1, named)
    (lists_two, picked_two, _), (lists_eight, picked_eight, picked) = (
        await launch(2, False),
        await launch(8, False),
    )
    (held_lists_two, held_two, _), (held_lists_eight, held_eight, held) = (
        await launch(2, True),
        await launch(8, True),
    )

    assert lists_eight == lists_two
    assert held_lists_eight == held_lists_two
    assert held_eight - held_two == picked_eight - picked_two
    assert picked == expected
    assert held == expected


async def _pinned_agy(client, session, monkeypatch, versions):
    """An Antigravity sign-in listed on each of *versions*, whose releases record their
    own linux digests; returns the dataset, its tasks, the sign-in and the digests."""
    from ge_api.db.tables import HarnessReleaseRow

    dataset_id, tasks = await _benchmark(session, count=8)
    sign_in = await client.post(
        "/settings/credentials",
        json={
            "provider": "antigravity",
            "kind": "oauth_subscription",
            "label": "scaling_agy",
            "secret": json.dumps(
                {
                    "token": {
                        "access_token": "fake-access",
                        "token_type": "Bearer",
                        "refresh_token": "fake-refresh",
                        "expiry": "2026-09-30T20:00:00Z",
                    },
                    "auth_method": "fake",
                    "id_token": "fake.id.token",
                }
            ),
        },
        headers=as_user(USER),
    )
    assert sign_in.status_code == 201, sign_in.text
    digests = {}
    for index, version in enumerate(versions):
        await seed_cli_listing(
            session,
            sign_in.json()["credential_id"],
            harness="antigravity-cli",
            version=version,
            slugs=[("gemini-3.8-flash", ["high", "medium", "low"])],
        )
        release = await session.get(HarnessReleaseRow, ("antigravity-cli", version))
        assert release is not None
        # The artifact shape adapters/github_releases._artifact records.
        x64, arm = "sha256:" + str(2 * index) * 64, "sha256:" + str(2 * index + 1) * 64
        release.artifact = {
            "url": "https://github.com/google-antigravity/antigravity-cli/releases/"
            f"download/{version}/agy_cli_linux_x64.tar.gz",
            "digest": x64,
            "member": "antigravity",
            "platform_digests": {"linux_x64": x64, "linux_arm64": arm},
        }
        digests[version] = f"linux_arm64={arm},linux_x64={x64}"
    await session.flush()
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.services = replace(
        app.state.services,
        settings=app.state.services.settings.model_copy(
            update={"harness_versions_enabled": True}
        ),
    )

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        """Every task resolves to one gcpbatch plan, as production's do."""
        plan = {"project_id": "p", "region": "us-east1", "machine_type": "n2"}
        return [("gcpbatch", plan) for _task in tasks]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolved_sandboxes
    )
    return dataset_id, tasks, UUID(sign_in.json()["credential_id"]), digests


async def _version_digests(session, children) -> list:
    """Each child's Harbor config `version_digests`, which its installer checks."""
    return [
        (await session.get(JobSubmission, UUID(child["job_id"])))
        .harbor_job_config["agents"][0]["kwargs"]
        .get("version_digests")
        for child in children
    ]


def _agy_run(agy: UUID, version: str) -> dict:
    """An Antigravity launch on *agy* pinning *version*."""
    return {
        "agents": ["antigravity-cli"],
        "models": ["antigravity/gemini-3.8-flash"],
        "agent_options": {"reasoning_effort": "high"},
        "credential_id": str(agy),
        "harness_versions": {"antigravity-cli": version},
        "n_attempts": 1,
        "sandbox": {"provider": "gcpbatch"},
    }


async def test_a_pinned_launch_reads_its_release_digests_once(
    client, session, users, monkeypatch, fake_catalogs, drain_starter
):
    """A launch pinning a harness whose installer checks digests reads that release's
    recorded artifact once, not once per task."""
    del fake_catalogs
    dataset_id, tasks, agy, digests = await _pinned_agy(
        client, session, monkeypatch, ["1.1.28"]
    )

    async def launch(count: int) -> tuple[int, list, list]:
        """Launch the first *count* tasks; return statements, bindings and digests."""
        await session.execute(sa.delete(ScoreRefreshQueue))
        await session.execute(sa.delete(RunGroupSummaryAsk))
        body = {
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks[:count]],
            },
            "idempotency_key": f"pinned-{count}",
            "run": _agy_run(agy, "1.1.28"),
        }
        thresholds = gc.get_threshold()
        gc.set_threshold(1, 1, 1)
        try:
            with statement_log(session) as statements:
                response = await client.post(
                    "/run-groups", json=body, headers=as_user(USER)
                )
        finally:
            gc.set_threshold(*thresholds)
        assert response.status_code == 202, response.text
        return (
            len([s for s in statements if "SAVEPOINT" not in s]),
            await _bindings(session, response),
            await _version_digests(session, response.json()["children"]),
        )

    # The first launch pays one-time reads a running API already holds.
    await launch(1)
    (two, _, _), (eight, bound, carried) = await launch(2), await launch(8)

    assert eight == two
    assert bound == [{CredentialRole.AGENT: agy}] * 8
    assert carried == [digests["1.1.28"]] * 8


async def test_compared_pins_each_carry_their_own_release_digests(
    client, session, users, monkeypatch, fake_catalogs, drain_starter
):
    """Compared versions share one model admission, yet each version's children carry
    the digests of the release that version pins."""
    del fake_catalogs
    dataset_id, tasks, agy, digests = await _pinned_agy(
        client, session, monkeypatch, ["1.1.28", "1.1.27"]
    )

    response = await client.post(
        "/run-groups/comparisons",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks[:2]],
            },
            "idempotency_key": "compared-pins",
            "runs": [_agy_run(agy, version) for version in digests],
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    carried = [
        await _version_digests(session, group["children"])
        for group in response.json()["groups"]
    ]
    assert carried == [[digests[version]] * 2 for version in digests]
