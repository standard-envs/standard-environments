"""Stored-task admission, with real CAS and no credential or queue allocation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from ge_api.services.native_launches import (
    NativeTaskAdmission,
    native_images_from_storage,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    discover_harness_registry,
)
from ge_core.harbor.native_launch import (
    NativeLaunchEvidence,
    NativeLaunchProfile,
    NativeLaunchRecord,
    NativeLaunchRefused,
    NativeLaunchRegistry,
)
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    FreshnessRequirement,
    ModelCatalog,
    ModelTarget,
)

IMAGE = "sha256:" + "a" * 64
MODEL = "openrouter/openai/gpt-4.1"


def model_catalogs(**changes):
    now = datetime.now(UTC)
    catalog = ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint="https://fixture.invalid/models",
        freshness=CatalogFreshness.FRESH,
        models=(
            CatalogModel(
                provider_model_id="openai/gpt-4.1",
                harbor_model_name=MODEL,
                display_name="Fixture model",
            ),
        ),
        observed_at=now,
        fresh_until=now + timedelta(minutes=5),
        stale_until=now + timedelta(hours=1),
    )

    class Source:
        async def list_models(self, credential, freshness):
            assert credential is None
            assert freshness is FreshnessRequirement.ADMISSION_FRESH
            return replace(catalog, **changes)

    return ModelCatalogService({"openrouter": Source()})


@pytest.fixture(scope="module")
def native_gateway():
    original = HarnessRegistryView.from_snapshot(discover_harness_registry())
    return replace(
        original,
        rows=tuple(
            replace(row, gateway_smoke_proven=True, gateway_smoke_model=MODEL)
            for row in original.rows
        ),
    )


@pytest.fixture
async def native_task(tmp_path, native_gateway):
    source = tmp_path / "source"
    source.mkdir()
    (source / "task.toml").write_text(f'[environment]\ndocker_image = "{IMAGE}"\n')
    (source / "instruction.md").write_text("Do the fixture task.")
    storage = LocalFileStorage(tmp_path / "cas")
    archive = await storage.put_dir_layered(source)
    binding = custom_agent_binding("archipelago-loop")
    profile = NativeLaunchProfile(
        harness=binding.name,
        task_digest=archive.digest,
        task_tree_digest=strict_tree_digest(source),
        images=(("main", IMAGE),),
        adapter_sha256=custom_agent_source_sha256(binding),
        upstream_revision=binding.upstream_revision,
        model=MODEL,
        model_api_operation=binding.model_api_operation,
        environment="docker",
    )
    now = datetime.now(UTC)
    registry = NativeLaunchRegistry(
        records=(
            NativeLaunchRecord(
                profile=profile,
                evidence=NativeLaunchEvidence(
                    profile_id=profile.profile_id,
                    trial_id="fixture-only",
                    trial_result_digest="sha256:" + "b" * 64,
                    recorded_at=now - timedelta(minutes=1),
                    expires_at=now + timedelta(hours=1),
                ),
            ),
        )
    )
    path = tmp_path / "registry" / "native-launches.json"
    path.parent.mkdir()
    path.write_text(registry.model_dump_json())
    admission = NativeTaskAdmission(
        storage=storage,
        bundle_root=tmp_path / "bundles",
        registry_path=path,
        gateway_registry=native_gateway,
        catalogs=model_catalogs(),
    )
    return admission, profile, source


@pytest.mark.anyio
async def test_layered_controls_are_verified_without_materializing_worlds(
    native_task, monkeypatch
):
    admission, profile, _ = native_task
    # A whole-object read/materialization would defeat bounded selector IO.
    monkeypatch.setattr(
        admission.storage,
        "get_bytes",
        AsyncMock(side_effect=AssertionError("unbounded read")),
    )
    monkeypatch.setattr(
        admission.storage,
        "materialise_dir",
        AsyncMock(side_effect=AssertionError("materialized")),
    )
    assert await native_images_from_storage(
        admission.storage, profile.task_digest, admission.bundle_root
    ) == (("main", IMAGE),)
    assert not admission.bundle_root.exists()


@pytest.mark.anyio
async def test_admission_uses_stored_images_and_server_registry(native_task):
    admission, profile, _ = native_task
    assert await admission.admit(
        task_digest=profile.task_digest,
        agents=[profile.harness],
        models=[MODEL],
        environment="docker",
        platform_gateway=object(),
    ) == (profile,)


@pytest.mark.anyio
async def test_retained_profile_does_not_replace_a_current_model_catalog(native_task):
    admission, profile, _ = native_task
    without_catalog = NativeTaskAdmission(
        storage=admission.storage,
        bundle_root=admission.bundle_root,
        registry_path=admission.registry_path,
        gateway_registry=admission.gateway_registry,
    )
    with pytest.raises(NativeLaunchRefused, match="catalog"):
        await without_catalog.admit(
            task_digest=profile.task_digest,
            agents=[profile.harness],
            models=[MODEL],
            environment="docker",
            platform_gateway=object(),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"models": ()},
        {"freshness": CatalogFreshness.STALE},
        {"fresh_until": datetime.now(UTC) - timedelta(minutes=1)},
        {"fresh_until": None},
    ],
)
async def test_expired_or_missing_live_models_cannot_inherit_profile_permission(
    native_task, change
):
    admission, profile, _ = native_task
    admission = replace(admission, catalogs=model_catalogs(**change))
    with pytest.raises(NativeLaunchRefused, match="catalog"):
        await admission.admit(
            task_digest=profile.task_digest,
            agents=[profile.harness],
            models=[MODEL],
            environment="docker",
            platform_gateway=object(),
        )


@pytest.mark.anyio
async def test_exact_targets_normalize_provider_model_for_profile(native_task):
    admission, profile, _ = native_task
    assert await admission.admit(
        task_digest=profile.task_digest,
        agents=[],
        models=[],
        targets=[ModelTarget(profile.harness, "openai/gpt-4.1")],
        environment="docker",
        platform_gateway=object(),
    ) == (profile,)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"models": ["other"]},
        {"models": []},
        {"platform_gateway": None},
        {"environment": "gcpbatch"},
        {"credential_id": "other-key"},
        {"task_digest": "sha256:" + "c" * 64},
    ],
)
async def test_unqualified_requests_are_refused_before_allocation(native_task, change):
    admission, profile, _ = native_task
    kwargs = dict(
        task_digest=profile.task_digest,
        agents=[profile.harness],
        models=[MODEL],
        environment="docker",
        platform_gateway=object(),
    )
    with pytest.raises(NativeLaunchRefused):
        await admission.admit(**(kwargs | change))


@pytest.mark.anyio
async def test_missing_registry_cannot_be_replaced_by_task_files(native_task):
    admission, profile, _ = native_task
    admission.registry_path.unlink()
    with pytest.raises(NativeLaunchRefused, match="profile"):
        await admission.admit(
            task_digest=profile.task_digest,
            agents=[profile.harness],
            models=[MODEL],
            environment="docker",
            platform_gateway=object(),
        )


@pytest.mark.anyio
async def test_builtin_selection_does_not_read_native_storage(tmp_path, native_gateway):
    admission = NativeTaskAdmission(
        storage=object(),
        bundle_root=tmp_path,
        registry_path=tmp_path / "absent",
        gateway_registry=native_gateway,
    )
    assert (
        await admission.admit(
            task_digest=None,
            agents=["codex"],
            models=[],
            environment="docker",
            platform_gateway=None,
        )
        == ()
    )


@pytest.mark.anyio
async def test_corrupted_cas_manifest_is_not_used(native_task, monkeypatch):
    admission, profile, _ = native_task
    original = admission.storage.get_prefix

    async def corrupt(digest, size):
        payload = await original(digest, size)
        return payload + b" " if digest == profile.task_digest and size > 1 else payload

    monkeypatch.setattr(admission.storage, "get_prefix", corrupt)
    with pytest.raises(NativeLaunchRefused, match="digest"):
        await native_images_from_storage(
            admission.storage, profile.task_digest, admission.bundle_root
        )


class QueuedGateway:
    gateway_id = "https://fixture.invalid"

    def secret_ref(self, job_id):
        return f"secret://fixture/{job_id}"

    async def prepare(self, request):
        raise AssertionError("API must not activate a gateway key")

    async def runtime(self, route):
        raise AssertionError("API must not resolve a gateway secret")

    async def release(self, route):
        raise AssertionError("API must not release an unallocated gateway key")


@pytest.fixture
async def native_api(api_app, session, users, native_task, native_gateway):
    from ge_api.db.tables import Task
    from ge_api.deps import get_harness_registry
    from ge_core.config import Settings
    from ge_core.models.task import TaskVisibility

    admission, profile, source = native_task
    task = Task(
        org="native-fixture",
        name="task",
        digest=profile.task_digest,
        archive_digest=profile.task_digest,
        contributor_id="dev-contributor",
        title="Native fixture",
        domain="testing",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services,
        storage=admission.storage,
        settings=Settings(data_dir=source.parent),
        gateway_route_lifecycle=QueuedGateway(),
    )
    api_app.dependency_overrides[get_harness_registry] = lambda: native_gateway
    api_app.state.model_catalogs = admission.catalogs
    return task, profile, admission


@pytest.mark.anyio
async def test_http_native_submission_persists_frozen_profile_without_allocating_key(
    client, native_api, session
):
    from uuid import UUID

    from ge_api.db.tables import JobGatewayRoute, JobSubmission
    from ge_api.testing import as_user
    from ge_core.ports.gateway_route import GatewayProtocol

    task, profile, _ = native_api
    response = await client.post(
        "/jobs",
        headers=as_user("dev-contributor"),
        json={
            "task_id": str(task.task_id),
            "agents": [profile.harness],
            "models": [MODEL],
            "gateway": "litellm",
        },
    )
    assert response.status_code == 202, response.text
    job_id = UUID(response.json()["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job.harbor_job_config["ge_native_launch"]["profile_ids"] == [
        profile.profile_id
    ]
    assert (
        job.harbor_job_config["agents"][0]["import_path"]
        == "ge_core.benchmark_agents.archipelago:ArchipelagoLoopAgent"
    )
    route = await session.get(JobGatewayRoute, job_id)
    assert route.model == MODEL
    assert route.protocol == GatewayProtocol.OPENAI_COMPATIBLE.value
    assert route.token_id is None


@pytest.mark.anyio
async def test_invalid_native_profile_refuses_before_judge_credential_probe(
    client, native_api, session, api_app
):
    from uuid import uuid4

    import sqlalchemy as sa

    from ge_api.db.tables import JobSubmission
    from ge_api.testing import as_user

    task, profile, admission = native_api
    settings = api_app.state.services.settings
    api_app.state.services = replace(
        api_app.state.services,
        settings=settings.model_copy(
            update={
                "secrets": settings.secrets.model_copy(update={"live_probe": True}),
            }
        ),
    )
    admission.registry_path.unlink()
    response = await client.post(
        "/jobs",
        headers=as_user("dev-contributor"),
        json={
            "task_id": str(task.task_id),
            "agents": [profile.harness],
            "models": [MODEL],
            "gateway": "litellm",
            "judge_credential_id": str(uuid4()),
        },
    )
    assert response.status_code == 409, response.text
    assert "profile" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


@pytest.mark.anyio
async def test_native_preflight_does_not_disclose_private_task(client, native_api):
    from ge_api.testing import as_user

    task, profile, _ = native_api
    response = await client.post(
        "/jobs",
        headers=as_user("dev-reviewer"),
        json={
            "task_id": str(task.task_id),
            "agents": [profile.harness],
            "models": [MODEL],
            "gateway": "litellm",
        },
    )
    assert response.status_code == 404, response.text


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["all", "subset"])
async def test_group_checks_every_selected_task_before_allocating_children(
    client, native_api, session, monkeypatch, mode
):
    import sqlalchemy as sa
    from test_run_groups_api import _benchmark, _request

    from ge_api.db.tables import JobSubmission, RunGroup
    from ge_api.testing import as_user

    _, profile, _ = native_api
    dataset_id, tasks = await _benchmark(session, count=2)
    tasks[0].archive_digest = profile.task_digest
    await session.flush()
    monkeypatch.setattr(
        "ge_api.routers.run_groups._require_local_docker_lane", AsyncMock()
    )
    payload = _request(dataset_id, tasks, key=f"native-{mode}")
    if mode == "all":
        payload["selection"] = {"mode": "all"}
    payload["run"] = {
        "agents": [profile.harness],
        "models": [MODEL],
        "gateway": "litellm",
        "sandbox": {"provider": "docker"},
    }
    response = await client.post(
        "/run-groups", headers=as_user("dev-contributor"), json=payload
    )
    assert response.status_code == 409, response.text
    assert "profile" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(RunGroup)) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("retained", [True, False])
async def test_native_retry_keeps_original_profile_and_refuses_removed_evidence(
    client, native_api, session, retained
):
    from uuid import UUID

    import sqlalchemy as sa

    from ge_api.db.tables import JobSubmission
    from ge_api.testing import as_user
    from ge_core.ports.runner import RunStatus

    task, profile, admission = native_api
    response = await client.post(
        "/jobs",
        headers=as_user("dev-contributor"),
        json={
            "task_id": str(task.task_id),
            "agents": [profile.harness],
            "models": [MODEL],
            "gateway": "litellm",
        },
    )
    assert response.status_code == 202, response.text
    source = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_retryable = True
    await session.flush()
    if not retained:
        admission.registry_path.unlink()
    retry = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user("dev-contributor"),
        json={},
    )
    if retained:
        assert retry.status_code == 202, retry.text
        replacement = await session.get(JobSubmission, UUID(retry.json()["job_id"]))
        assert replacement.harbor_job_config == source.harbor_job_config
    else:
        assert retry.status_code == 409, retry.text
        assert "profile" in retry.json()["detail"]
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 1
        )
