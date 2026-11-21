"""Creation phase images use the selected SQL policy before VM allocation."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_skill2env_worker_feedback import case as case

from ge_api.db.tables import JobSubmission, RunnerPreparationPolicy
from ge_core.adapters.gcp_batch_runner import GcpBatchClients
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, Skill2EnvSettings, StorageSettings
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.gcp_batch.testing import (
    FakeBatch,
    FakeImages,
    FakeSecrets,
    batch_settings,
    code_wheel,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
)
from ge_core.plugins.skill2env.contracts import (
    GENERATION_KIND,
    GenerationInput,
    SkillSource,
)
from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)
from ge_core.plugins.skill2env.plugin import build_runner
from ge_core.ports.runner import JobSpec, RunStatus
from ge_core.runner_code import RunnerCode
from ge_core.runner_contract import image_contract_digest
from ge_core.runner_images import (
    RunnerImageRequest,
    RunnerPreparationPending,
    expected_entrypoint,
)
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import JobService


class Images(FakeImages):
    """Expose the production fresh-inspection capability without cloud I/O."""

    async def fresh_digest_for(self, reference):
        """Confirm immutable pins through the same fake registry contents."""
        return await self.digest_for(reference)


@pytest.fixture
async def image_case(case, tmp_path, monkeypatch):
    """Use actual phase adapters and linked rows across independent SQL sessions."""
    creator = "registry.test/ge/creator@sha256:" + "a" * 64
    validator = "registry.test/ge/validator@sha256:" + "b" * 64
    settings = Settings(
        storage=StorageSettings(
            backend="gcs",
            bucket="cas",
            project="proj",
            signing_service_account="signer@example.com",
        ),
        gcpbatch=batch_settings(egress_sidecar_image=creator),
        skill2env=Skill2EnvSettings(
            enabled=True,
            generator_image=creator,
            validation_image=validator,
            codex_image=creator,
            generation_service_account="creator@proj.iam.gserviceaccount.com",
            validation_service_account="validator@proj.iam.gserviceaccount.com",
            isolation_policy_version="1",
        ),
    )
    images = Images("sha256:" + "a" * 64)
    images.entrypoint = [
        "python",
        "/opt/ge/runner_bootstrap.py",
        "ge_core.plugins.skill2env.runtime",
    ]
    contract = image_contract_digest(images.labels)
    assert contract is not None
    monkeypatch.setattr(
        "ge_core.plugins.skill2env.gcp_runner.worker_runner_contract_digest",
        lambda: contract,
    )
    channels = GcpBatchClients(
        batch=FakeBatch(),
        images=images,
        secrets=FakeSecrets(),
        named=LocalNamedObjectStore(tmp_path / "named"),
        tree_cas=LocalFileStorage(tmp_path / "cas"),
    )
    root = build_runner(settings, channels.tree_cas, AsyncMock(return_value=channels))
    assert isinstance(root, Skill2EnvGcpRunner)
    root._code = RunnerCode(lambda: (code_wheel(tmp_path / "code"),))

    def request(provider, reference):
        """Freeze the real registered provider and its exact configured repository."""
        return RunnerImageRequest(
            provider, reference.split("@", 1)[0], contract, "c" * 40
        )

    monkeypatch.setattr("ge_core.plugins.skill2env.gcp_runner.build_request", request)
    case.service._services = replace(
        case.service._services, settings=settings, kind_runners={GENERATION_KIND: root}
    )
    frozen = GenerationInput(
        job_id=case.job_id,
        owner_id="dev-contributor",
        source=SkillSource(
            source_kind="upload",
            skill_path="skill",
            name="skill",
            manifest_digest="sha256:" + "a" * 64,
            bundle_digest="b" * 64,
            file_count=1,
            size_bytes=1,
        ),
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.harbor_job_config = {"skill2env": frozen.model_dump(mode="json")}
        job.deployment = settings.deployment
        for key, runner in root.runner_image_profiles().items():
            facts = runner.runner_image_request("gcpbatch")
            session.add(
                RunnerPreparationPolicy(
                    deployment=settings.deployment,
                    environment=key,
                    preparation_identity=preparation_identity(
                        facts.workflow_id, runner.runner_image_reference
                    ),
                    request_workflow_id=facts.workflow_id,
                    configured_reference=runner.runner_image_reference,
                )
            )
        await session.commit()
    # Production's submit writes the frozen request before any phase launches.
    # Review findings shown invalid: `Skill2EnvGcpRunner.submit` is that writer (there
    # is no `start`), and the one test setting `revalidate_task_id` never reaches
    # `_launch`, so nothing reads this copy there.
    await channels.named.write(
        object_name(case.job_id, "control", "request.json"),
        frozen.model_dump_json().encode(),
    )
    return SimpleNamespace(
        case=case, root=root, images=images, channels=channels, request=frozen
    )


async def prepare(service, session, job):
    """Look until the row's image is prepared, failing after three looks."""
    for _ in range(3):
        if await service._prepare_runner_image(session, job) is None:
            return
    pytest.fail("selected creation image never completed preparation")


async def wait_for_capacity(case, session, job):
    """Advance the real workflow from image preparation to its capacity wait."""
    for _ in range(3):
        await case.service.mark_waiting(job.job_id, "old-owner")
        await session.refresh(job)
        if job.wait_reason == "capacity":
            return
        await prepare(case.service, session, job)
        await session.commit()
    pytest.fail("prepared conversion never reached its capacity wait")


async def test_durable_validation_phase_selects_its_own_registered_adapter(image_case):
    """A validation journal never borrows generation's image or SQL selection."""
    case, root = image_case.case, image_case.root
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        runner = case.service._runner_for(job, session=session)
        assert runner.runner_image_policy_key == "gcpbatch/skill2env/validation"
        assert runner.runner_image_reference == root.settings.skill2env.validation_image
        assert root.runner_image_policy_key == "gcpbatch/skill2env/generation"


@pytest.mark.parametrize("validation_only", [False, True])
@pytest.mark.parametrize("ordinary_image", [False, True])
async def test_queued_phase_prepares_against_its_selected_policy(
    image_case, validation_only, ordinary_image
):
    """Queued probes finish on job-local copies before spending a launch attempt."""
    case, root = image_case.case, image_case.root
    phase = "validation" if validation_only else "generation"
    if ordinary_image:
        root.settings.skill2env.generator_image = None
        root.settings.skill2env.validation_image = None
        image_case.images.entrypoint = expected_entrypoint("gcpbatch")
    expected = root.runner_image_profiles()[
        f"gcpbatch/skill2env/{phase}"
    ].runner_image_reference
    async with case.factory() as session:
        if ordinary_image:
            for key, profile in root.runner_image_profiles().items():
                facts = profile.runner_image_request("gcpbatch")
                assert facts.provider == "gcpbatch"
                policy = await session.scalar(
                    sa.select(RunnerPreparationPolicy).where(
                        RunnerPreparationPolicy.deployment == case.service.deployment,
                        RunnerPreparationPolicy.environment == key,
                    )
                )
                policy.request_workflow_id = facts.workflow_id
                policy.configured_reference = profile.runner_image_reference
                policy.preparation_identity = preparation_identity(
                    facts.workflow_id, profile.runner_image_reference
                )
            await session.flush()
        job = await session.get(JobSubmission, case.job_id)
        job.status, job.external_ref, job.attempts = RunStatus.PENDING, None, 0
        job.wait_reason = "runner_image"
        if validation_only:
            job.harbor_job_config = {
                "skill2env": {
                    **job.harbor_job_config["skill2env"],
                    "revalidate_task_id": str(case.generation_id),
                }
            }
        await prepare(case.service, session, job)
        assert job.runner_image_digest == expected
        assert (
            job.harbor_job_config["_runner_image_policy"]
            == f"gcpbatch/skill2env/{phase}"
        )
        assert job.attempts == 0
        await session.commit()
        await wait_for_capacity(case, session, job)
        requests = await case.service._current_runner_requests(session)
        assert set(requests) == {
            "gcpbatch/skill2env/generation",
            "gcpbatch/skill2env/validation",
        }
        ready = await session.scalar(
            sa.select(JobSubmission.job_id).where(
                *store.claim_readiness_conditions(
                    job.available_at, case.service.deployment, requests
                )
            )
        )
        assert ready == job.job_id
        pinned = await case.service._prepared_launch_runner(job, session)
        assert pinned._prepared_runner_image == expected
        assert root._prepared_runner_image is None
        await session.commit()
    assert await case.service.admit() == [case.job_id]
    async with case.factory() as session:
        claimed = await session.get(JobSubmission, case.job_id)
        assert claimed.status is RunStatus.RUNNING
        assert claimed.attempts == claimed.max_attempts == 1
    assert image_case.channels.batch.requests == []
    assert image_case.channels.secrets.payloads == {}


async def test_phase_policy_rotation_invalidates_only_its_queued_proof(image_case):
    """A changed validation policy cannot leave its old queued completion admissible."""
    case = image_case.case
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.status, job.attempts, job.wait_reason = RunStatus.PENDING, 0, "capacity"
        await prepare(case.service, session, job)
        await session.commit()
        await wait_for_capacity(case, session, job)
        key = "gcpbatch/skill2env/validation"
        await session.execute(
            sa.update(RunnerPreparationPolicy)
            .where(
                RunnerPreparationPolicy.deployment == case.service.deployment,
                RunnerPreparationPolicy.environment == key,
            )
            .values(preparation_identity="selected/replacement")
        )
        requests = await case.service._current_runner_requests(session)
        await case.service._invalidate_runner_preparations(session, requests)
        assert job.runner_image_digest is None
        assert job.runner_image_workflow_id is None
        assert job.wait_reason == "runner_image"
        assert job.attempts == 0


async def test_control_policy_publication_keeps_both_creation_images(image_case):
    """The existing control holder publishes both phase selections independently."""
    case, root = image_case.case, image_case.root
    lease = SimpleNamespace(publish_runner_policy=AsyncMock())
    case.service._control_lease = lease
    await case.service.publish_runner_policy()
    requests = lease.publish_runner_policy.await_args.args[1]
    for key, phase in root.runner_image_profiles().items():
        facts = phase.runner_image_request("gcpbatch")
        assert requests[key] == (facts.workflow_id, phase.runner_image_reference)


@pytest.mark.parametrize("phase", ["generation", "validation"])
@pytest.mark.parametrize("change", [None, "cancel", "policy"])
async def test_actual_phase_create_rechecks_its_sql_image_proof(
    image_case, monkeypatch, phase, change
):
    """Code upload cannot conceal cancellation or a changed selected image policy."""
    case, root = image_case.case, image_case.root
    state = ConversionHandle(
        job_id=case.job_id,
        phase=phase,
        status=RunStatus.RUNNING,
        created_at=datetime.now(UTC),
        batch_name=root._batch_name(case.job_id, phase),
        secret_id="fake-channel",
        secret_version="projects/proj/secrets/fake-channel/versions/1"
        if phase == "generation"
        else None,
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.external_ref = state.model_dump_json()
        await prepare(case.service, session, job)
        runner = await case.service._prepared_launch_runner(job, session)
        expected = job.runner_image_digest
        await session.commit()
        if change:
            env = root._code.env

            async def change_during_upload(*args):
                """Commit the race through a separate connection before create."""
                result = await env(*args)
                async with case.factory() as other:
                    if change == "cancel":
                        await other.execute(
                            sa.update(JobSubmission)
                            .where(JobSubmission.job_id == case.job_id)
                            .values(cancel_requested_at=datetime.now(UTC))
                        )
                    else:
                        await other.execute(
                            sa.update(RunnerPreparationPolicy)
                            .where(
                                RunnerPreparationPolicy.deployment
                                == case.service.deployment,
                                RunnerPreparationPolicy.environment
                                == f"gcpbatch/skill2env/{phase}",
                            )
                            .values(preparation_identity="selected/replacement")
                        )
                    await other.commit()
                return result

            monkeypatch.setattr(root._code, "env", change_during_upload)
            error = store.StaleRun if change == "cancel" else RunnerPreparationPending
            with pytest.raises(error):
                await asyncio.wait_for(runner._launch(state), 3)
            assert image_case.channels.batch.requests == []
        else:
            await asyncio.wait_for(runner._launch(state), 3)
            (request,) = image_case.channels.batch.requests
            assert request.image == expected
            assert request.boot_disk_gb == root.settings.gcpbatch.boot_disk_gb
            assert request.network and request.subnetwork
            assert request.service_account == (
                "creator@proj.iam.gserviceaccount.com"
                if phase == "generation"
                else "validator@proj.iam.gserviceaccount.com"
            )
            assert request.secret_env == {}
            assert request.plain_env["GE_SKILL2ENV_AUTH_VERSION"] == (
                state.secret_version or ""
            )


async def test_restarted_worker_prepares_validation_after_creator_stops(image_case):
    """Restarting prepares the validator without rerunning generation."""
    case, root, channels = image_case.case, image_case.root, image_case.channels
    state = ConversionHandle(
        job_id=case.job_id,
        phase="generation",
        status=RunStatus.RUNNING,
        created_at=datetime.now(UTC),
        batch_name=root._batch_name(case.job_id, "generation"),
        secret_id="fake-channel",
        secret_version="projects/proj/secrets/fake-channel/versions/1",
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.external_ref = state.model_dump_json()
        await prepare(case.service, session, job)
        generator = await case.service._prepared_launch_runner(job, session)
        await session.commit()
        await generator._launch(state)
        await root._save(state)
    channels.batch.set_state(state.batch_name, "SUCCEEDED")
    await channels.named.write(
        object_name(case.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(case.job_id), "phase": "generation"}).encode(),
    )
    await root.release_auth_rotation(case.job_id)
    restarted = JobService(case.factory, case.service._services, case.service._settings)
    assert await asyncio.wait_for(restarted.poll_once(case.job_id, "old-owner"), 5)
    assert len(channels.batch.requests) == 2
    assert channels.batch.requests[0].image == root.settings.skill2env.generator_image
    assert channels.batch.requests[1].image == root.settings.skill2env.validation_image
    assert channels.batch.requests[1].secret_env == {}
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        assert (
            ConversionHandle.model_validate_json(job.external_ref).phase == "validation"
        )
        assert job.harbor_job_config["_runner_image_policy"] == (
            "gcpbatch/skill2env/validation"
        )
        assert job.runner_image_digest == root.settings.skill2env.validation_image
        assert job.runner_image_started_at is None
        assert job.attempts == job.max_attempts == 1
    restarted_again = JobService(
        case.factory, case.service._services, case.service._settings
    )
    assert await restarted_again.poll_once(case.job_id, "old-owner")
    assert len(channels.batch.requests) == 2


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_job_state_preserves_prepared_phase_capacity_wait(image_case, phase):
    """Workflow reads retain the capacity wait for the selected phase proof."""
    case, root = image_case.case, image_case.root
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.status, job.attempts, job.wait_reason = RunStatus.PENDING, 0, "runner_image"
        job.external_ref = ConversionHandle(
            job_id=case.job_id,
            phase=phase,
            status=RunStatus.RUNNING,
            created_at=datetime.now(UTC),
            batch_name=root._batch_name(case.job_id, phase),
            secret_id="fake-channel",
        ).model_dump_json()
        await prepare(case.service, session, job)
        await session.commit()
        await wait_for_capacity(case, session, job)
        await case.service.job_state(case.job_id, "old-owner")
        await session.refresh(job)
        assert job.wait_reason == "capacity"
        assert job.runner_image_digest is not None
        assert job.attempts == 0


async def test_inactive_generation_cancel_does_not_start_validation(image_case):
    """Cancellation journals intent before observing a stopped creator."""
    case, root, channels = image_case.case, image_case.root, image_case.channels
    state = ConversionHandle(
        job_id=case.job_id,
        phase="generation",
        status=RunStatus.RUNNING,
        created_at=datetime.now(UTC),
        batch_name=root._batch_name(case.job_id, "generation"),
        secret_id="fake-channel",
        secret_version="projects/proj/secrets/fake-channel/versions/1",
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.external_ref = state.model_dump_json()
        await prepare(case.service, session, job)
        runner = await case.service._prepared_launch_runner(job, session)
        await session.commit()
        await runner._launch(state)
    await root._save(state)
    channels.batch.set_state(state.batch_name, "SUCCEEDED")
    await root.release_auth_rotation(case.job_id)
    handle = await root.read_handle(case.job_id)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    await channels.named.write(
        object_name(case.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(case.job_id), "phase": "generation"}).encode(),
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.external_ref = state.model_dump_json()
        job.cancel_requested_at = datetime.now(UTC)
        await session.commit()
    await asyncio.wait_for(case.service.cancel(case.job_id, "old-owner"), 5)
    await asyncio.wait_for(case.service.terminalize(case.job_id, "old-owner"), 5)
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        assert job.status is RunStatus.CANCELLED
        assert job.attempts == job.max_attempts == 1
    assert len(channels.batch.requests) == 1


@pytest.mark.parametrize("operation", ["submit", "launch"])
async def test_revoked_phase_refuses_before_staging_credentials_or_code(
    image_case, monkeypatch, operation
):
    """The actual adapter checks SQL cancellation before staging launch inputs."""
    case, root, channels = image_case.case, image_case.root, image_case.channels
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        runner = case.service._runner_for(job, session=session)
        await session.commit()
        async with case.factory() as other:
            await other.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == case.job_id)
                .values(cancel_requested_at=datetime.now(UTC))
            )
            await other.commit()
        code = AsyncMock(wraps=root._code.env)
        monkeypatch.setattr(root._code, "env", code)
        ready = AsyncMock()
        monkeypatch.setattr(runner, "ensure_ready", ready)
        if operation == "submit":
            operation_call = runner.submit(
                JobSpec(
                    job_id=case.job_id,
                    submitted_by=image_case.request.owner_id,
                    harbor_job_config={
                        "skill2env": image_case.request.model_dump(mode="json")
                    },
                    credential=CredentialMaterial(
                        provider=CredentialProvider.OPENAI,
                        kind=CredentialKind.OAUTH_SUBSCRIPTION,
                        env={"CODEX_AUTH_JSON": '{"tokens": {"access_token": "fake"}}'},
                    ),
                )
            )
        else:
            operation_call = runner._launch(
                ConversionHandle(
                    job_id=case.job_id,
                    phase="generation",
                    status=RunStatus.RUNNING,
                    created_at=datetime.now(UTC),
                    batch_name=root._batch_name(case.job_id, "generation"),
                    secret_id="fake-channel",
                    secret_version="projects/proj/secrets/fake-channel/versions/1",
                )
            )
        with pytest.raises(store.StaleRun):
            await asyncio.wait_for(operation_call, 3)
        ready.assert_not_awaited()
        code.assert_not_awaited()
        assert channels.secrets.payloads == {}
        assert channels.batch.requests == []
        assert not list(channels.tree_cas._root.rglob("*"))


async def test_unconfigured_creation_images_do_not_publish_empty_policies(image_case):
    """A default plugin cannot break publication for the ordinary runner lanes."""
    case = image_case.case
    settings = case.service._services.settings.model_copy(
        update={"skill2env": Skill2EnvSettings()}
    )
    root = build_runner(
        settings,
        image_case.channels.tree_cas,
        AsyncMock(return_value=image_case.channels),
    )
    case.service._services = replace(
        case.service._services, settings=settings, kind_runners={GENERATION_KIND: root}
    )
    lease = SimpleNamespace(publish_runner_policy=AsyncMock())
    case.service._control_lease = lease
    await case.service.publish_runner_policy()
    requests = lease.publish_runner_policy.await_args.args[1]
    assert not any("/skill2env/" in key for key in requests)


async def test_cancel_retains_completed_validation_receipt(image_case):
    """An already completed validator keeps its successful result when cancelled."""
    case, root, channels = image_case.case, image_case.root, image_case.channels
    state = ConversionHandle(
        job_id=case.job_id,
        phase="validation",
        status=RunStatus.RUNNING,
        created_at=datetime.now(UTC),
        batch_name=root._batch_name(case.job_id, "validation"),
        secret_id="fake-channel",
        auth_reconciled=True,
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        job.external_ref = state.model_dump_json()
        await prepare(case.service, session, job)
        runner = await case.service._prepared_launch_runner(job, session)
        await session.commit()
        await runner._launch(state)
    await root._save(state)
    channels.batch.set_state(state.batch_name, "SUCCEEDED")
    await channels.named.write(
        object_name(case.job_id, "validation", "done.json"),
        json.dumps({"job_id": str(case.job_id), "phase": "validation"}).encode(),
    )
    current = await root.cancel(root._handle(state))
    assert current.status is RunStatus.SUCCEEDED
    assert channels.batch.jobs[state.batch_name].state == "SUCCEEDED"
