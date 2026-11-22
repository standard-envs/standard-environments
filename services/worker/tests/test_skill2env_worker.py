"""Exercise conversion lifecycle integration without executing untrusted skills."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobCredential, JobSubmission, UserCredential
from ge_api.db.tables.skill2env import Skill2EnvGeneration, Skill2EnvSource
from ge_api.services.skill2env import Skill2EnvRefused
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.plugins.skill2env.contracts import GENERATION_KIND, GenerationResult
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker.settings import WorkerSettings


class ConversionRunner(FakeRunner):
    """Record phase polling, rotation disposal, and conversion-only collection."""

    def __init__(self, job_id, *, rotation=None):
        """Initialize a durable validation-phase handle and optional rotation."""
        super().__init__()
        self.rotation = rotation
        self.released = []
        self.collected = []
        self.state = ConversionHandle(
            job_id=job_id,
            phase="validation",
            status=RunStatus.RUNNING,
            created_at=datetime.now(UTC),
            batch_name="projects/test/jobs/conversion",
            secret_id="private-rotation-channel",
        )
        self.result = GenerationResult(
            job_id=job_id,
            owner_id="dev-contributor",
            source_bundle_digest="a" * 64,
            candidates=[],
        ).model_dump(mode="json")

    def handle(self, status=RunStatus.RUNNING):
        """Return the actual conversion journal shape understood by the worker."""
        return RunHandle(
            job_id=self.state.job_id,
            status=status,
            external_ref=self.state.model_copy(
                update={"status": status}
            ).model_dump_json(),
        )

    async def submit(self, spec):
        """Return the conversion journal as the ref, as the production runner does."""
        started = await super().submit(spec)
        return started.model_copy(update={"external_ref": self.handle().external_ref})

    async def status(self, handle):
        """Expose the next phase and status as a real kind runner does."""
        return self.handle(self.status_value)

    async def read_auth_rotation(self, job_id):
        """Return the pending login channel until the worker releases it."""
        return self.rotation

    async def release_auth_rotation(self, job_id):
        """Erase the pending channel after publication or permanent refusal."""
        if self.rotation is None:
            return
        self.released.append(job_id)
        self.rotation = None

    async def collect(self, handle):
        """Record collection for successful and unsuccessful conversion outcomes."""
        self.collected.append(handle.job_id)
        return await super().collect(handle)


async def conversion(session, *, credentials=()):
    """Create the same linked source, job, and generation rows admission writes."""
    source = Skill2EnvSource(
        owner_id="dev-contributor", manifest_digest="sha256:" + "a" * 64, snapshot={}
    )
    job = JobSubmission(
        submitted_by="dev-contributor",
        kind=GENERATION_KIND,
        environment="gcpbatch",
        status=RunStatus.RUNNING,
        harbor_job_config={},
        credentials=list(credentials),
        max_attempts=1,
        attempts=1,
    )
    session.add_all([source, job])
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id="dev-contributor",
        idempotency_key=str(uuid4()),
        options={},
    )
    session.add(generation)
    await session.commit()
    await session.scalar(
        sa.select(JobSubmission).where(JobSubmission.job_id == job.job_id)
    )
    return job, generation


def service_for(session, runner, *, secrets=None):
    """Keep the ordinary Harbor runner distinct from the conversion runner."""
    service = make_service(
        session, FakeRunner(), WorkerSettings(max_attempts=2), secrets=secrets
    )
    service._services = replace(
        service._services, kind_runners={GENERATION_KIND: runner}
    )
    return service


@pytest.mark.parametrize(
    "rotated",
    [
        "",
        "not-json-material-long-enough-to-pass-scrubbing",
        json.dumps(
            {
                "tokens": {
                    "account_id": "foreign-account",
                    "access_token": "foreign-access-token-material-123456789",
                    "refresh_token": "foreign-refresh-token-material-123456789",
                }
            }
        ),
    ],
)
@pytest.mark.parametrize("operation", ["status", "cancel"])
async def test_rejected_rotation_keeps_vault_and_releases_channel(
    session, users, tmp_path, rotated, operation
):
    """Poisoned native login state cannot prevent status or cancellation progress."""
    original = json.dumps(
        {
            "tokens": {
                "account_id": "selected-account",
                "access_token": "saved-access-token-material-123456789",
                "refresh_token": "saved-refresh-token-material-123456789",
            }
        }
    )
    secrets = LocalFileSecretStore(tmp_path / "vault")
    credential = UserCredential(
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="Codex",
        secret_ref=await secrets.put(original),
        fingerprint=uuid4().hex,
        hint="auth.json",
    )
    session.add(credential)
    await session.flush()
    saved_ref = credential.secret_ref
    job, generation = await conversion(
        session,
        credentials=[
            JobCredential(
                role=CredentialRole.AGENT, credential_id=credential.credential_id
            )
        ],
    )
    runner = ConversionRunner(job.job_id, rotation=(original, rotated))
    service = service_for(session, runner, secrets=secrets)

    current = await (
        service._runner_status(job, runner.handle())
        if operation == "status"
        else service._runner_cancel(job, runner.handle())
    )

    assert current.status is (
        RunStatus.RUNNING if operation == "status" else RunStatus.CANCELLED
    )
    assert runner.released == [job.job_id]
    assert await secrets.get(saved_ref) == original
    await session.refresh(credential)
    assert credential.secret_ref == saved_ref
    if operation == "status":
        await session.refresh(generation)
        assert generation.stage == "validation"
        runner.status_value = RunStatus.FAILED
        current = await service._runner_status(job, runner.handle())
    outcome = await service._finish_terminal(session, job, runner.handle(), current)
    assert outcome.status is (
        RunStatus.FAILED if operation == "status" else RunStatus.CANCELLED
    )
    assert runner.discarded == [job.job_id]


async def test_transient_rotation_storage_failure_retries_without_release(
    session, users, monkeypatch
):
    """A storage outage retains rotation bytes for a later successful reconciliation."""
    job, _ = await conversion(session)
    runner = ConversionRunner(job.job_id, rotation=("original", "rotated"))
    reconcile = AsyncMock(side_effect=OSError("temporary secret store outage"))
    monkeypatch.setattr(
        "ge_api.services.skill2env.reconcile_generation_credential", reconcile
    )
    with pytest.raises(OSError, match="temporary"):
        await service_for(session, runner)._runner_status(job, runner.handle())
    assert runner.released == []
    assert runner.rotation == ("original", "rotated")


@pytest.mark.parametrize("operation", ["status", "cancel"])
async def test_accepted_rotation_reconciles_before_channel_release(
    session, users, monkeypatch, operation
):
    """Both polling and cancellation publish native rotation before erasing it."""
    job, _ = await conversion(session)
    runner = ConversionRunner(job.job_id, rotation=("launch-login", "rotated-login"))

    async def reconcile(credential_session, secrets, submitted_job, original, rotated):
        """Assert the channel survives until credential publication completes."""
        assert runner.released == []
        assert (original, rotated) == ("launch-login", "rotated-login")
        assert submitted_job.job_id == job.job_id
        return True

    publication = AsyncMock(side_effect=reconcile)
    monkeypatch.setattr(
        "ge_api.services.skill2env.reconcile_generation_credential", publication
    )
    service = service_for(session, runner)
    if operation == "status":
        await service._runner_status(job, runner.handle())
    else:
        await service._runner_cancel(job, runner.handle())
    publication.assert_awaited_once()
    assert runner.released == [job.job_id]


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_running_conversion_checkpoints_its_phase(session, users, phase):
    """Phase transitions remain visible through durable owner generation rows."""
    job, generation = await conversion(session)
    assert generation.stage == "queued"
    runner = ConversionRunner(job.job_id)
    runner.state = runner.state.model_copy(update={"phase": phase})
    await service_for(session, runner)._runner_status(job, runner.handle())
    await session.refresh(generation)
    assert generation.stage == phase


@pytest.mark.parametrize(
    "status", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
)
async def test_terminal_conversion_collects_and_cleans_kind_runner(
    session, users, monkeypatch, status
):
    """All terminal phases collect and clean; only success imports candidates."""
    job, generation = await conversion(session)
    runner = ConversionRunner(job.job_id)
    importer = AsyncMock()
    monkeypatch.setattr("ge_api.services.skill2env.complete_generation", importer)
    service = service_for(session, runner)
    await service._runner_status(job, runner.handle())
    if status is RunStatus.SUCCEEDED:
        runner.status_value = status
        await service._runner_status(job, runner.handle())
        await session.refresh(generation)
        assert generation.stage == "importing"
    outcome = await service._finish_terminal(
        session, job, runner.handle(), runner.handle(status)
    )
    assert outcome.status is status
    assert job.status is status
    assert runner.collected == [job.job_id]
    assert runner.discarded == [job.job_id]
    assert importer.await_count == (1 if status is RunStatus.SUCCEEDED else 0)


async def test_importer_refusal_retries_then_fails_with_cleanup(
    session, users, monkeypatch
):
    """Refused receipts retry within a bound, then fail with credential cleanup."""
    job, _ = await conversion(session)
    job.workflow_run_id = str(uuid4())
    await session.commit()
    runner = ConversionRunner(job.job_id)
    importer = AsyncMock(
        side_effect=Skill2EnvRefused("receipt differs from exact bytes")
    )
    monkeypatch.setattr("ge_api.services.skill2env.complete_generation", importer)
    service = service_for(session, runner)
    current = runner.handle(RunStatus.SUCCEEDED)
    outcome = await service._finish_terminal(session, job, runner.handle(), current)
    assert outcome.status is RunStatus.RUNNING
    assert runner.discarded == []
    outcome = await service._finish_terminal(session, job, runner.handle(), current)
    assert outcome.status is RunStatus.FAILED
    assert job.status is RunStatus.FAILED
    assert runner.discarded == [job.job_id]
    assert job.failure_reason == "terminal_result_processing_failed"


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED])
async def test_conversion_without_result_still_terminalizes(session, users, status):
    """A failed or cancelled VM need not have produced a validation receipt."""
    job, _ = await conversion(session)
    runner = ConversionRunner(job.job_id)
    runner.collect_error = FileNotFoundError("validation never produced results")
    outcome = await service_for(session, runner)._finish_terminal(
        session, job, runner.handle(), runner.handle(status)
    )
    assert outcome.status is status
    assert runner.discarded == [job.job_id]


async def test_failed_conversion_retries_incomplete_cleanup(session, users):
    """A failed VM waits for credential disposal before acknowledging its outcome."""
    job, _ = await conversion(session)
    runner = ConversionRunner(job.job_id)
    cleanup_results = [False, True]

    def discard(job_id):
        """Simulate a bounded credential disposal that succeeds on the second pass."""
        runner.discarded.append(job_id)
        return EvidenceCleanupResult(complete=cleanup_results.pop(0), progressed=False)

    runner.discard_secrets = discard
    service = service_for(session, runner)
    current = runner.handle(RunStatus.FAILED)
    outcome = await service._finish_terminal(session, job, runner.handle(), current)
    assert outcome.status is RunStatus.RUNNING
    assert job.status is RunStatus.RUNNING
    outcome = await service._finish_terminal(session, job, runner.handle(), current)
    assert outcome.status is RunStatus.FAILED
    assert job.status is RunStatus.FAILED
    assert runner.discarded == [job.job_id, job.job_id]


@pytest.mark.parametrize(
    ("creator_status", "hours_left", "expected_calls", "launches"),
    [
        (RunStatus.RUNNING, 0.5, 0, True),
        (RunStatus.RUNNING, -1, 0, False),
        (RunStatus.SUCCEEDED, 0.5, 1, True),
        (RunStatus.PENDING, 0.5, 1, True),
    ],
)
async def test_launch_respects_a_running_native_creators_sign_in(
    session,
    users,
    tmp_path,
    monkeypatch,
    creator_status,
    hours_left,
    expected_calls,
    launches,
) -> None:
    """A running native creator owns refresh rotation until it finishes."""
    from datetime import timedelta

    from test_cli_model_listing import _codex_auth, _jwt
    from test_durability import _bind

    from ge_api.services.credentials import register_credential
    from ge_core.credentials import oauth_refresh
    from ge_worker.testing import launch_next

    expires_at = datetime.now(UTC) + timedelta(hours=hours_left)
    secret = json.loads(_codex_auth())
    secret["tokens"]["access_token"] = _jwt(int(expires_at.timestamp()))
    vault = LocalFileSecretStore(tmp_path / "vault")
    credential = await register_credential(
        session,
        vault,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=json.dumps(secret),
        salt="test-salt",
        label="shared sign-in",
        expires_at=expires_at,
    )
    creator, _ = await conversion(
        session,
        credentials=[
            JobCredential(
                role=CredentialRole.AGENT, credential_id=credential.credential_id
            )
        ],
    )
    creator.status = creator_status
    await session.flush()
    calls: list[str] = []

    async def exchange(url, **kwargs):
        """Count the provider calls and return a new access token."""
        calls.append(url)
        return {
            "access_token": _jwt(
                int((datetime.now(UTC) + timedelta(days=10)).timestamp())
            ),
            "refresh_token": "rt-new",
            "id_token": "id-new",
        }

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    before = credential.secret_ref
    runner = FakeRunner()
    service = make_service(
        session, runner, WorkerSettings(max_attempts=2), secrets=vault
    )
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)
    await launch_next(service, session, job_ids=[job.job_id])

    assert len(calls) == expected_calls
    assert (credential.secret_ref != before) is bool(expected_calls)
    assert len(runner.submissions) == int(launches)
    if not launches:
        await session.refresh(job)
        assert "expired" in (job.last_error or "")


async def test_native_creator_refreshes_its_own_due_sign_in_at_launch(
    session, users, tmp_path, monkeypatch
) -> None:
    """The creator's own claimed row must not prevent its first refresh."""
    from datetime import timedelta

    from test_cli_model_listing import _codex_auth, _jwt

    from ge_api.services.credentials import register_credential
    from ge_core.credentials import oauth_refresh
    from ge_worker.testing import _mark_prepared

    expires_at = datetime.now(UTC) + timedelta(minutes=30)
    secret = json.loads(_codex_auth())
    secret["tokens"]["access_token"] = _jwt(int(expires_at.timestamp()))
    vault = LocalFileSecretStore(tmp_path / "vault")
    credential = await register_credential(
        session,
        vault,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=json.dumps(secret),
        salt="test-salt",
        label="creator sign-in",
        expires_at=expires_at,
    )
    creator, _ = await conversion(
        session,
        credentials=[
            JobCredential(
                role=CredentialRole.AGENT, credential_id=credential.credential_id
            )
        ],
    )
    creator.status = RunStatus.PENDING
    await session.flush()
    await _mark_prepared(session, creator.job_id)
    creator.status = RunStatus.RUNNING
    await session.flush()
    calls: list[str] = []

    async def exchange(url, **kwargs):
        """Return the refreshed provider token."""
        calls.append(url)
        return {
            "access_token": _jwt(
                int((datetime.now(UTC) + timedelta(days=10)).timestamp())
            ),
            "refresh_token": "rt-new",
            "id_token": "id-new",
        }

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    monkeypatch.setattr(
        "ge_worker.service.lifecycle_for",
        lambda kind: SimpleNamespace(prepare=AsyncMock()),
    )
    runner = ConversionRunner(creator.job_id)
    service = service_for(session, runner, secrets=vault)
    await service.claim_and_launch(session, claimed_job=creator)

    assert len(calls) == 1
    assert len(runner.submissions) == 1, creator.last_error


async def test_remote_sweep_filters_conversion_kind_but_preserves_other_deployments(
    session, users
):
    """Runner sweeps include their kind's rows across deployments of one database."""
    conversion_job, _ = await conversion(session)
    conversion_job.deployment = "another-stack"
    ordinary = JobSubmission(
        submitted_by="dev-contributor",
        kind="harbor_run",
        environment="gcpbatch",
        harbor_job_config={},
        status=RunStatus.RUNNING,
    )
    finished, _ = await conversion(session)
    finished.status = RunStatus.FAILED
    session.add(ordinary)
    await session.flush()
    report = SimpleNamespace(deleted_jobs=[], deleted_secrets=[])
    runner = ConversionRunner(conversion_job.job_id)
    runner.reconcile = AsyncMock(return_value=report)
    ordinary_runner = FakeRunner()
    ordinary_runner.reconcile = AsyncMock(return_value=report)
    service = service_for(session, runner)
    service._services = replace(
        service._services, runners={"gcpbatch": ordinary_runner}
    )
    await service._maybe_reconcile_remote_lanes(session)
    active, known = runner.reconcile.await_args.args
    assert active == [conversion_job.job_id]
    assert set(known) == {conversion_job.job_id, finished.job_id}
    assert ordinary.job_id not in known


async def test_kind_only_runner_still_reconciles_remote_estate(session, users):
    """Conversion resource cleanup runs even without a generic remote runner."""
    job, _ = await conversion(session)
    runner = ConversionRunner(job.job_id)
    runner.reconcile = AsyncMock(
        return_value=SimpleNamespace(deleted_jobs=[], deleted_secrets=[])
    )
    service = service_for(session, runner)
    service._services = replace(service._services, runners={})
    await service._maybe_reconcile_remote_lanes(session)
    runner.reconcile.assert_awaited_once_with([job.job_id], [job.job_id])


async def test_registered_creation_kind_checkpoints_without_worker_feature_branch(
    session, users, monkeypatch
):
    """A second registered job kind receives lifecycle dispatch without feature code."""
    job, _ = await conversion(session)
    job.kind = "another_creation_tool"
    from ge_core.plugins.skill2env.plugin import PLUGIN

    plugin = replace(PLUGIN, plugin_id="another", job_kind=job.kind)
    monkeypatch.setattr(
        "ge_core.plugins.registry.task_creation_plugins", lambda: (plugin,)
    )
    runner = ConversionRunner(job.job_id)
    checkpoint = AsyncMock()
    reconcile = AsyncMock()
    lifecycle = SimpleNamespace(checkpoint=checkpoint, reconcile_credential=reconcile)
    monkeypatch.setattr(
        "ge_worker.service.lifecycle_for",
        lambda kind: lifecycle if kind == job.kind else None,
        raising=False,
    )
    service = service_for(session, runner)
    service._services = replace(service._services, kind_runners={job.kind: runner})
    current = await service._runner_status(job, runner.handle())
    checkpoint.assert_awaited_once()
    assert checkpoint.await_args.args[1:] == (job, current)
    reconcile.assert_awaited_once()


async def test_terminal_status_publishes_rotation_created_during_poll(
    session, users, monkeypatch
):
    """A status-produced terminal receipt publishes its newly captured login."""
    job, _ = await conversion(session)
    runner = ConversionRunner(job.job_id)

    async def terminal(handle):
        """Capture rotation while recovering a stopped local creator."""
        runner.rotation = ("launch-login", "rotated-login")
        return runner.handle(RunStatus.FAILED)

    runner.status = terminal
    publication = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "ge_api.services.skill2env.reconcile_generation_credential", publication
    )
    current = await service_for(session, runner)._runner_status(job, runner.handle())
    assert current.status is RunStatus.FAILED
    publication.assert_awaited_once()
    assert runner.released == [job.job_id]
