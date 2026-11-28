"""`PluginRunActivities` over the test database: a launch hands the job only an order
and a per-run secret, a cancel stops the execution, and a finish files the run, hands a
refreshed sign-in back, and deletes the secret whatever happened."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from gateway_route_stubs import GatewayRouteLifecycleStubs
from sqlalchemy.ext.asyncio import async_sessionmaker
from temporalio.exceptions import ApplicationError
from test_cli_model_listing import SALT, _access_expiry, _codex_auth

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    DeletedAnalysisRun,
    GatewayLoginModel,
    Identity,
    IdentityDeletion,
    JobSubmission,
    PluginRunGatewayRoute,
    PluginSettings,
    User,
    UserCredential,
)
from ge_api.services.credentials import (
    CredentialUnusable,
    register_credential,
    replace_credential_secret,
    revoke_credential,
)
from ge_core.adapters.cloud_run_jobs import (
    ExecutionState,
    ExecutionView,
    JobShape,
    LaunchRecorder,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_core.plugin_exec import (
    FINISH_RESERVE_SEC,
    ORDER_ENV,
    STAGE_RESERVE_SEC,
    PluginOrder,
    PluginResult,
    result_name,
)
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
    LoginModelRegistration,
)
from ge_core.ports.model_gateway import CatalogModel, ModelPrice
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import DEFAULT_ROLE, plugin, role_route_id
from ge_core.storage_stream import CorruptObject
from ge_worker.plugin_runs import (
    Launched,
    PluginRunActivities,
    PluginRunDeps,
    PluginRunUnavailable,
    Seen,
)
from ge_worker.service import JobService

ADMIN = "plugin-admin"
LAUNCHER = "plugin-launcher"
JOB_ACCOUNT = "ge-plugin-run@p.iam.gserviceaccount.com"
EXECUTION = (
    "projects/p/locations/us-east1/jobs/ge-plugin-run/executions/ge-plugin-run-x1"
)
OPENAI_KEY = "sk-proj-" + "Lb4Rt8v" * 7


class FakeJobs:
    """Cloud Run as the adapter sees it: records each run's env and each cancel."""

    def __init__(self, state: ExecutionState = ExecutionState.RUNNING) -> None:
        """An execution that stands at *state*."""
        self.state = state
        self.runs: list[tuple[dict[str, str], int]] = []
        self.cancelled: list[str] = []
        self.lanes: list[str] = []
        self.users: list[str | None] = []
        #: The recorded 2026-10-18 template's shape and execution times.
        self.shape = JobShape("ge-plugin-run", "us-east1", Decimal(2), 8192)
        self.start_time: datetime | None = None
        self.completion_time: datetime | None = None

    async def run(
        self,
        env: dict[str, str],
        *,
        timeout_seconds: int,
        record: LaunchRecorder,
        lane: str = "cloud-run",
        resources=None,  # noqa: ANN001
        user_id: str | None = None,
    ) -> str:
        """Record the launch, its lane and its user, then start one execution."""
        await record(self.shape)
        self.runs.append((env, timeout_seconds))
        self.lanes.append(lane)
        self.users.append(user_id)
        return EXECUTION

    async def get(self, name: str) -> ExecutionView | None:
        """The execution as it stands."""
        return ExecutionView(
            name,
            self.state,
            start_time=self.start_time,
            completion_time=self.completion_time,
        )

    async def cancel(self, name: str) -> None:
        """Stop the execution."""
        self.cancelled.append(name)
        self.state = ExecutionState.CANCELLED


class FakeSecrets:
    """Secret Manager as the run uses it: versions by secret, and who may read them."""

    def __init__(self) -> None:
        """No secrets yet."""
        self.versions: dict[str, list[bytes]] = {}
        self.readers: dict[str, str] = {}
        self.deleted: list[str] = []

    async def ensure_secret(
        self,
        secret_id: str,
        payload: bytes,
        *,
        accessor: str,
        labels: dict[str, str],
        allow_version_add: bool = False,
    ) -> str:
        """Create the secret with its first version."""
        self.versions[secret_id] = [payload]
        self.readers[secret_id] = accessor
        return f"projects/p/secrets/{secret_id}/versions/1"

    async def read_secret_version(self, name: str) -> bytes:
        """One version, `latest` the newest."""
        secret_id, version = name.split("/secrets/")[1].split("/versions/")
        from ge_core.ports.secrets import SecretNotFound

        if secret_id not in self.versions:
            raise SecretNotFound(secret_id)
        versions = self.versions[secret_id]
        return versions[-1] if version == "latest" else versions[int(version) - 1]

    async def delete_secret(self, secret_id: str) -> None:
        """Remove the secret."""
        self.deleted.append(secret_id)
        self.versions.pop(secret_id, None)


@pytest.fixture
def sessions(isolated_engine):
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


@pytest.fixture
def store(tmp_path) -> LocalFileSecretStore:
    """A file secret store under the test directory."""
    return LocalFileSecretStore(tmp_path / "vault")


def _producer() -> str:
    """The producer the shipped run-analysis plugin stamps, as a launch writes it."""
    from ge_core.run_plugins import plugin, plugins_root

    root = plugins_root()
    assert root is not None
    return f"run-analysis@{plugin('run-analysis', root).version}"


def _deps(sessions, store, tmp_path: Path, jobs: FakeJobs, secrets: FakeSecrets):  # noqa: ANN001, ANN202
    """The run's deps over the test database, with the fakes for Google."""
    return PluginRunDeps(
        sessions=sessions,
        reads=None,  # type: ignore[arg-type]  -- staging is not exercised here
        store=store,
        storage=LocalFileStorage(tmp_path / "cas"),
        jobs=jobs,
        secrets=secrets,
        named=LocalNamedObjectStore(tmp_path / "named"),
        job_account=JOB_ACCOUNT,
        cas_bucket="cas-bucket",
        cas_project="p",
        secret_project="p",
        gateway=FakeGateway(),
        byok_enabled=True,
    )


async def _seed(
    sessions,  # noqa: ANN001
    store,  # noqa: ANN001
    *,
    kind: CredentialKind = CredentialKind.API_KEY,
    provider: CredentialProvider = CredentialProvider.OPENAI,
    secret: str = OPENAI_KEY,
    status: AnalysisStatus = AnalysisStatus.QUEUED,
    expires_at: datetime | None = None,
    routed: bool | None = None,
) -> UUID:
    """An Admins-only card on the admin's credential and one dev's queued launch; an API
    key is admitted with its gateway route (`routed`), as launch admission writes it."""
    async with sessions() as session, session.begin():
        session.add_all(
            [
                User(user_id=ADMIN, role=Role.ADMIN, is_active=True),
                User(user_id=LAUNCHER, role=Role.DEV, is_active=True),
            ]
        )
        await session.flush()
        credential = await register_credential(
            session,
            store,
            user_id=ADMIN,
            provider=provider,
            kind=kind,
            secret=secret,
            salt=SALT,
            label="analysis",
            expires_at=expires_at or _access_expiry(secret),
        )
        session.add(
            PluginSettings(
                plugin="run-analysis",
                launch=PluginLaunch.ADMINS,
                agent="codex",
                model="openai/gpt-6-luna",
                picked_model="gpt-6-luna",
                agent_options={"reasoning_effort": "high"},
                credential_id=credential.credential_id,
            )
        )
        analysis = Analysis(
            target_kind=AnalysisTarget.JOBS,
            producer=_producer(),
            submitted_by=LAUNCHER,
            status=status,
            agent="codex",
            model="openai/gpt-6-luna",
            picked_model="gpt-6-luna",
            effort="high",
            credential_id=credential.credential_id,
        )
        session.add(analysis)
        await session.flush()
        if kind is CredentialKind.API_KEY if routed is None else routed:
            session.add(_route_row(analysis.analysis_id, credential, FakeGateway()))
        return analysis.analysis_id


async def test_a_launch_hands_the_job_an_order_and_a_secret_only_it_reads(
    sessions, store, tmp_path
) -> None:
    """The secret holds the run's gateway key, not the admin's, and names the job's
    account as reader; the env carries the order alone, with the CLI's id and effort."""
    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    skill = "cas:sha256:" + "b" * 64 + "/analyze-runs"

    launched = await activities.launch(str(analysis_id), skill)

    secret_id = f"ge-plugin-{analysis_id}"
    assert secrets.versions[secret_id] == [b"sk-run-key"]
    assert secrets.readers[secret_id] == JOB_ACCOUNT
    ((env, timeout),) = jobs.runs
    assert list(env) == [ORDER_ENV] and OPENAI_KEY not in env[ORDER_ENV]
    order = PluginOrder.model_validate_json(env[ORDER_ENV])
    assert (order.cli, order.model, order.effort, order.credential) == (
        "codex",
        "gpt-6-luna",
        "high",
        "api_key",
    )
    assert (order.skill, order.secret_version) == (skill, launched.secret_version)
    # Devin (PR 827): the agent's 6 hours, plus staging, its check and upload.
    assert timeout == 21600 + STAGE_RESERVE_SEC + FINISH_RESERVE_SEC
    # A plugin that names no lane runs on the Cloud Run job, as before.
    assert jobs.lanes == ["cloud-run"]
    # #1796: the lane labels a Batch VM with whoever launched the run.
    assert jobs.users == [LAUNCHER]
    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
    assert row is not None and (row.execution, launched.execution) == (
        EXECUTION,
        EXECUTION,
    )
    assert row.started_at is not None


async def test_a_launch_records_that_the_run_used_its_key(
    sessions, store, tmp_path
) -> None:
    """Settings shows when a key last ran, so a plugin run counts as a use."""
    analysis_id = await _seed(sessions, store)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    await activities.launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )
    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
        assert row is not None
        credential = await session.get(UserCredential, row.credential_id)
    assert credential is not None and credential.last_used_at is not None


async def test_a_launch_stamping_its_key_holds_no_lock_a_revoke_waits_on(
    sessions, store, tmp_path
) -> None:
    """A revoke locks the credential and then its runs, so a launch that stamped the key
    while holding its run would deadlock with it and could strand a deleted secret."""
    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    async with sessions() as revoke, revoke.begin():
        row = await revoke.get(Analysis, analysis_id)
        assert row is not None
        await revoke.get(UserCredential, row.credential_id, with_for_update=True)
        launching = asyncio.create_task(
            activities.launch(
                str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
            )
        )
        await asyncio.sleep(0.5)
        await revoke.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
        await revoke.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id)
            .values(status=row.status)
        )
    await launching


def park_claim(module, monkeypatch):  # noqa: ANN001, ANN201
    """Stop `module`'s launch just before it claims the credential's use: the first
    event is set when it gets there, and setting the second lets it go on."""
    real = module.claim_credential_use
    reached, release = asyncio.Event(), asyncio.Event()

    async def parked(session, credential_id, *rest, **kwargs) -> str:  # noqa: ANN001, ANN002, ANN003
        """Hold the launch between its transactions, then claim as it would."""
        reached.set()
        await release.wait()
        return await real(session, credential_id, *rest, **kwargs)

    monkeypatch.setattr(module, "claim_credential_use", parked)
    return reached, release


async def launch_after_edit(  # noqa: ANN001, ANN201
    module, monkeypatch, sessions, store, credential_id: UUID, secret: str, launch
):
    """Park `launch` before its claim, commit a real edit of the credential's secret and
    delete the replaced blob as the route does, then let it go and return its result."""
    reached, release = park_claim(module, monkeypatch)
    launching = asyncio.create_task(launch())
    await asyncio.wait_for(reached.wait(), 10)
    async with sessions() as editor, editor.begin():
        _, replaced = await replace_credential_secret(
            editor,
            store,
            credential_id=credential_id,
            user_id=ADMIN,
            secret=secret,
            salt=SALT,
        )
    assert replaced is not None
    await store.delete(replaced)
    release.set()
    return await launching


async def launch_during_revoke(  # noqa: ANN001, ANN201
    module, monkeypatch, sessions, store, credential_id: UUID, launch
):
    """Park `launch` just before it claims the credential's use, begin a revoke, let it
    go and return its task once the revoke commits; the launch must have waited."""
    reached, release = park_claim(module, monkeypatch)
    launching = asyncio.create_task(launch())
    await asyncio.wait_for(reached.wait(), 10)
    async with sessions() as revoker, revoker.begin():
        await revoke_credential(revoker, credential_id=credential_id, user_id=ADMIN)
        release.set()
        finished, _ = await asyncio.wait({launching}, timeout=0.5)
        assert not finished, "the launch did not wait for the revoke"
    return launching


async def test_a_launch_overlapping_a_revoke_waits_for_it_and_starts_nothing(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A revoke begun after the launch's first transaction holds it even when its stamp
    is not due; once the revoke commits the launch is refused before it starts."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, analysis_id)
        assert row is not None
        credential_id = row.credential_id
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .values(last_used_at=datetime.now(UTC) - timedelta(seconds=30))
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launching = await launch_during_revoke(
        plugin_runs,
        monkeypatch,
        sessions,
        store,
        credential_id,
        lambda: activities.launch(
            str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
        ),
    )

    with pytest.raises(CredentialUnusable):
        await launching
    assert (jobs.runs, secrets.versions) == ([], {})


def edited_auth(refresh_token: str) -> str:
    """A sign-in for another account: the secret an edit stores in its place."""
    auth = json.loads(_codex_auth(refresh_token))
    auth["tokens"]["account_id"] = "acct-2"
    return json.dumps(auth)


async def test_a_launch_reads_the_secret_an_edit_replaced_after_its_first_transaction(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """An edit that commits, and deletes the old blob, between the launch's two
    transactions does not fail it: it reads the ref its claim saw."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, analysis_id)
        assert row is not None
        credential_id = row.credential_id
        old = await session.get_one(UserCredential, credential_id)
        old_ref = old.secret_ref
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launched = await launch_after_edit(
        plugin_runs,
        monkeypatch,
        sessions,
        store,
        credential_id,
        edited_auth("rt-edited"),
        lambda: activities.launch(
            str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
        ),
    )

    async with sessions() as session:
        current = await session.get_one(UserCredential, credential_id)
        new_ref = current.secret_ref
    assert new_ref != old_ref and launched.secret_ref == new_ref
    handed = json.loads(secrets.versions[f"ge-plugin-{analysis_id}"][0])
    assert handed["tokens"]["account_id"] == "acct-2"


async def test_refinement_launch_renders_execution_identity(sessions, store, tmp_path):
    """The refinement manifest receives the execution ID through the launch order."""
    found = plugin("trace-to-skill", Path(__file__).parents[3] / "packages/plugins")
    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        analysis.target_kind = AnalysisTarget.REFINEMENT
        analysis.producer = f"{found.name}@{found.version}"
        analysis.submitted_by = ADMIN
        session.add(
            PluginSettings(
                plugin=found.name,
                launch=PluginLaunch.ADMINS,
                agent="codex",
                model=analysis.model,
                picked_model=analysis.picked_model,
                credential_id=analysis.credential_id,
            )
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    await activities.launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/trace-to-skill"
    )
    ((env, _),) = jobs.runs
    order = PluginOrder.model_validate_json(env[ORDER_ENV])
    assert order.target_ids == (str(analysis_id),)
    instruction = found.instruction(
        order.target,
        list(order.target_ids),
        model=order.model,
        skill_dir="/skill",
        out="/out",
    )
    assert f"This is execution {analysis_id};" in instruction


async def test_a_launch_after_a_deploy_changed_the_plugin_starts_nothing(
    sessions, store, tmp_path
) -> None:
    """Codex (PR 827): a skill staged by one manifest version is never run under
    another's contract; the run fails and asks for a new launch."""
    from ge_worker.plugin_runs import PluginRunUnavailable

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None
        analysis.producer = "run-analysis@0.0.0-old"
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    with pytest.raises(PluginRunUnavailable, match="staged this run"):
        await activities.launch(str(analysis_id), "cas:sha256:" + "b" * 64 + "/x")

    assert jobs.runs == []


async def test_a_launch_after_a_cancel_starts_nothing(
    sessions, store, tmp_path
) -> None:
    """An analysis cancelled before launch gets no secret and no execution."""
    analysis_id = await _seed(sessions, store, status=AnalysisStatus.CANCELLED)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launched = await activities.launch(str(analysis_id), "cas:x/y")

    assert launched.execution == ""
    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_poll_stops_an_execution_its_launcher_cancelled(
    sessions, store, tmp_path
) -> None:
    """Cancel marks the row; the look cancels the execution and ends the wait, since no
    event reaches a row past `queued` and `finish` waits out the stop."""
    analysis_id = await _seed(sessions, store, status=AnalysisStatus.CANCELLED)
    jobs = FakeJobs(ExecutionState.RUNNING)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    seen = await activities.poll(str(analysis_id), EXECUTION)

    assert seen.state is ExecutionState.CANCELLED
    assert jobs.cancelled == [EXECUTION]


@pytest.mark.parametrize("status", [AnalysisStatus.FAILED, AnalysisStatus.READY])
async def test_a_poll_stops_an_execution_whose_analysis_was_filed(
    sessions, store, tmp_path, status
) -> None:
    """A second execution still running once its analysis was filed (2f4c470b) is
    stopped by the next look, so it spends nothing after the report."""
    analysis_id = await _seed(sessions, store)
    filed = {"status": status, "ended_at": sa.func.now()}
    if status is AnalysisStatus.READY:
        # A ready analysis has its report tree, as filing stores it.
        filed |= {"manifest_digest": "sha256:" + "0" * 64, "file_count": 1}
        filed |= {"unpacked_bytes": 1}
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id)
            .values(**filed)
        )
    jobs = FakeJobs(ExecutionState.RUNNING)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    )

    seen = await activities.poll(str(analysis_id), EXECUTION)

    assert seen.state is ExecutionState.CANCELLED
    assert jobs.cancelled == [EXECUTION]


async def test_a_finish_files_the_result_and_deletes_the_secret(
    sessions, store, tmp_path
) -> None:
    """A result document with exit 0 but no report files the analysis failed, and the
    run's secret is gone either way."""
    analysis_id = await _seed(sessions, store)
    secrets = FakeSecrets()
    deps = _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    await deps.named.write(
        result_name(analysis_id),
        PluginResult(exit_code=0, usage={"output_tokens": 9})
        .model_dump_json()
        .encode(),
    )
    activities = PluginRunActivities(deps)

    await activities.finish(str(analysis_id), Seen(state=ExecutionState.SUCCEEDED))

    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
    assert row is not None
    assert (row.status, row.error, row.output_tokens) == (
        AnalysisStatus.FAILED,
        "report folder missing",
        9,
    )
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


async def test_a_finish_keeps_the_reports_findings_after_filing_it(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """Findings are projected once the report is filed, so a filed run is never held
    up by them; `keep_findings` itself is covered by `test_analysis_findings`."""
    analysis_id = await _seed(sessions, store)
    deps = _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    kept: list[tuple[UUID, AnalysisStatus]] = []

    async def keep(found_sessions, storage, found_id) -> None:  # noqa: ANN001
        """Record what the run's row said when findings were asked for."""
        async with found_sessions() as session:
            row = await session.get(Analysis, found_id)
        assert storage is deps.storage and row is not None
        kept.append((found_id, row.status))

    monkeypatch.setattr("ge_worker.plugin_runs.keep_findings", keep)

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED)
    )

    assert kept == [(analysis_id, AnalysisStatus.FAILED)]


async def test_a_finish_without_a_result_keeps_cloud_runs_reason(
    sessions, store, tmp_path
) -> None:
    """An execution that died before writing a result is filed with its own reason."""
    analysis_id = await _seed(sessions, store)
    secrets = FakeSecrets()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    )

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit code: 137")
    )

    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
    assert row is not None and (row.status, row.error) == (
        AnalysisStatus.FAILED,
        "exit code: 137",
    )
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


async def test_a_sign_in_the_run_refreshed_is_stored_on_the_credential(
    sessions, store, tmp_path
) -> None:
    """A newer version of the run's secret than the one it was handed is the CLI's
    refresh, published back as model listing publishes one."""
    signed_in = _codex_auth("rt-seeded")
    analysis_id = await _seed(
        sessions, store, kind=CredentialKind.OAUTH_SUBSCRIPTION, secret=signed_in
    )
    secrets = FakeSecrets()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    )
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    refreshed = _codex_auth("rt-rotated-by-cli")
    secrets.versions[f"ge-plugin-{analysis_id}"].append(refreshed.encode())

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED), launched
    )

    async with sessions() as session:
        settings = await session.get(PluginSettings, "run-analysis")
        assert settings is not None and settings.credential_id is not None
        credential = await session.get(UserCredential, settings.credential_id)
    assert credential is not None and credential.secret_ref != launched.secret_ref
    stored = json.loads(await store.get(credential.secret_ref))
    assert stored["tokens"]["refresh_token"] == "rt-rotated-by-cli"


async def test_a_refused_sign_in_hand_back_still_files_the_run(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """Devin (PR 827): the refreshed sign-in is optional and the report is not; when
    the store refuses the hand-back (a credential revoked or replaced meanwhile), the
    run's report is still filed ready on the first attempt."""
    from ge_api.services.credentials import CredentialUnusable
    from ge_core.plugin_exec import store_report
    from ge_core.run_plugins import plugin, plugins_root
    from ge_worker import plugin_runs

    signed_in = _codex_auth("rt-seeded")
    analysis_id = await _seed(
        sessions, store, kind=CredentialKind.OAUTH_SUBSCRIPTION, secret=signed_in
    )
    secrets = FakeSecrets()
    deps = _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    activities = PluginRunActivities(deps)
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    secrets.versions[f"ge-plugin-{analysis_id}"].append(
        _codex_auth("rt-rotated-by-cli").encode()
    )
    out = tmp_path / "analysis"
    out.mkdir()
    (out / "SUMMARY.md").write_text("# Summary\n")
    root = plugins_root()
    assert root is not None
    report = await store_report(plugin("run-analysis", root), out, deps.storage)
    await deps.named.write(
        result_name(analysis_id),
        PluginResult(exit_code=0, report=report).model_dump_json().encode(),
    )

    async def refused(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        """The store refuses the sign-in, as it does for a changed credential."""
        raise CredentialUnusable("credential changed or was revoked during refresh")

    monkeypatch.setattr(plugin_runs, "publish_rotated_sign_in", refused)

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED), launched
    )

    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
    assert analysis is not None and analysis.status == AnalysisStatus.READY


async def test_no_plugin_job_configured_fails_the_run_saying_so() -> None:
    """A deployment that names no plugin job refuses to launch with the setting."""
    from ge_worker.plugin_runs import PluginRunUnavailable

    with pytest.raises(PluginRunUnavailable, match="GE_WORKER_PLUGIN_RUN_PROJECT"):
        await PluginRunActivities(None).launch("a1", "cas:x/y")


def test_launched_round_trips_as_the_workflow_carries_it() -> None:
    """The launch's record crosses Temporal as JSON and back unchanged."""
    launched = Launched(execution=EXECUTION, secret_version="v", secret_ref="r")

    assert Launched.model_validate_json(launched.model_dump_json()) == launched


@pytest.mark.parametrize(
    "rewrite",
    ["rt-seeded", "another-account"],
)
async def test_a_newer_version_that_is_no_refresh_is_never_stored(
    sessions, store, tmp_path, rewrite
) -> None:
    """The worker checks a handed-back sign-in as model listing does before storing
    it: the same refresh token, or another account's, leaves the credential alone."""
    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    secrets = FakeSecrets()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    )
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    planted = json.loads(_codex_auth("rt-planted"))
    if rewrite == "rt-seeded":
        planted["tokens"]["refresh_token"] = "rt-seeded"
        planted["tokens"]["access_token"] = "swapped"
    else:
        planted["tokens"]["account_id"] = "acct-other"
    secrets.versions[f"ge-plugin-{analysis_id}"].append(json.dumps(planted).encode())

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED), launched
    )

    async with sessions() as session:
        settings = await session.get(PluginSettings, "run-analysis")
        assert settings is not None and settings.credential_id is not None
        credential = await session.get(UserCredential, settings.credential_id)
    assert credential is not None and credential.secret_ref == launched.secret_ref


@pytest.mark.parametrize("who", [LAUNCHER, ADMIN, "revoked"])
async def test_a_launch_refuses_a_suspended_launcher_owner_or_dead_credential(
    sessions, store, tmp_path, who
) -> None:
    """As the run lane refused, a run whose launcher or paying owner is suspended, or
    whose credential was revoked after the click, never starts."""
    from datetime import UTC, datetime

    from ge_worker.plugin_runs import PluginRunUnavailable

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        if who == "revoked":
            settings = await session.get(PluginSettings, "run-analysis")
            assert settings is not None and settings.credential_id is not None
            credential = await session.get(UserCredential, settings.credential_id)
            assert credential is not None
            credential.revoked_at = datetime.now(UTC)
        else:
            user = await session.get(User, who)
            assert user is not None
            user.is_active = False
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    with pytest.raises(PluginRunUnavailable):
        await activities.launch(str(analysis_id), "cas:x/y")

    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_queued_run_a_revoke_skipped_is_refused_at_launch(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A run row held during a probe rejection stays queued, and its launch reads the
    committed revocation and starts nothing."""
    from ge_api.services import credentials as credentials_module
    from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict
    from ge_worker.plugin_runs import PluginRunUnavailable

    async def reject(provider, kind, secret, *, http):  # noqa: ANN001, ANN202
        """The provider turns the credential's secret down."""
        return ProbeResult(ProbeVerdict.REJECTED, "401 authentication_error")

    monkeypatch.setattr(credentials_module, "probe_credential", reject)
    wakes: list[None] = []
    monkeypatch.setattr(
        credentials_module, "wake_dispatcher", lambda: wakes.append(None)
    )
    analysis_id = await _seed(sessions, store)
    async with sessions() as holder, holder.begin():
        held = await holder.get(Analysis, analysis_id, with_for_update=True)
        async with sessions() as session:
            with pytest.raises(credentials_module.CredentialUnusable):
                await credentials_module.preflight_probe(
                    session,
                    store,
                    user_id=ADMIN,
                    credential_ids=[held.credential_id],
                )
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
        credential = await session.get(UserCredential, analysis.credential_id)
        assert analysis.status == AnalysisStatus.QUEUED
        assert credential.revoked_at is not None
    assert len(wakes) == 1
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    with pytest.raises(PluginRunUnavailable):
        await activities.launch(str(analysis_id), "cas:x/y")

    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_queued_run_launches_on_the_pick_it_was_queued_with(
    sessions, store, tmp_path
) -> None:
    """Codex (PR 827): an admin changing the model or effort after the click does not
    change the queued run's."""
    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        settings = await session.get(PluginSettings, "run-analysis")
        assert settings is not None
        settings.model = "openai/gpt-6-sol"
        settings.picked_model = "gpt-6-sol"
        settings.agent_options = {"reasoning_effort": "low"}
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await activities.launch(str(analysis_id), "cas:x/y")

    order = PluginOrder.model_validate_json(jobs.runs[0][0][ORDER_ENV])
    assert (order.model, order.effort) == ("gpt-6-luna", "high")
    assert secrets.versions[f"ge-plugin-{analysis_id}"] == [b"sk-run-key"]


async def test_a_launch_refuses_a_payer_whose_identity_was_deleted(
    sessions, store, tmp_path
) -> None:
    """Codex security (PR 827): a deletion tombstone leaves `is_active` true, so the
    payer is read as principal resolution reads them, and the run never starts."""
    from datetime import UTC, datetime

    from ge_worker.plugin_runs import PluginRunUnavailable

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        session.add(Identity(provider="workos", subject="admin-sub", user_id=ADMIN))
        session.add(
            IdentityDeletion(
                provider="workos",
                subject="admin-sub",
                event_id="evt-1",
                deleted_at=datetime.now(UTC),
            )
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    with pytest.raises(PluginRunUnavailable):
        await activities.launch(str(analysis_id), "cas:x/y")

    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_worker_with_no_plugin_job_fails_queued_runs_saying_why(
    sessions, store
) -> None:
    """Codex (PR 827): with no plugin job configured, a queued launch is failed with
    the missing setting instead of staying queued forever."""
    analysis_id = await _seed(sessions, store)

    started = await PluginRunActivities(None, sessions=sessions).start_workflows()

    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
    assert started == 0
    assert analysis is not None and analysis.status == AnalysisStatus.FAILED
    assert (
        analysis.error is not None and "GE_WORKER_PLUGIN_RUN_PROJECT" in analysis.error
    )
    assert analysis.ended_at is not None


class _Starts:
    """A Temporal client that records which plugin runs it was asked to start."""

    def __init__(self) -> None:
        """No starts yet."""
        self.ids: list[str] = []

    async def start_workflow(self, _name: str, analysis_id: str, **_: object) -> None:
        """Record the start."""
        self.ids.append(analysis_id)


async def _two_stacks(sessions, store) -> tuple[UUID, UUID]:  # noqa: ANN001
    """A queued run launched on this laptop (`local-djb`) and one on the VM (`prod`)."""
    mine = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        first = await session.get(Analysis, mine)
        assert first is not None
        first.deployment = "local-djb"
        theirs = Analysis(
            target_kind=first.target_kind,
            producer=first.producer,
            submitted_by=first.submitted_by,
            status=AnalysisStatus.QUEUED,
            agent=first.agent,
            model=first.model,
            picked_model=first.picked_model,
            effort=first.effort,
            credential_id=first.credential_id,
            deployment="prod",
        )
        session.add(theirs)
        await session.flush()
        for analysis in (first, theirs):  # a JOBS launch links the jobs it reads
            job = JobSubmission(
                harbor_job_config={},
                submitted_by=first.submitted_by,
                status=RunStatus.SUCCEEDED,
            )
            session.add(job)
            await session.flush()
            session.add(
                AnalysisJob(analysis_id=analysis.analysis_id, job_id=job.job_id)
            )
    return mine, theirs.analysis_id


async def test_a_worker_starts_only_the_plugin_runs_its_own_stack_launched(
    sessions, store
) -> None:
    """Principal (2026-10-12): a laptop worker and the VM's share one database but not
    one Temporal, so each starts only its own deployment's runs, never both."""
    mine, theirs = await _two_stacks(sessions, store)
    client = _Starts()

    ready = SimpleNamespace(sessions=sessions)  # start_workflows reads only sessions
    started = await PluginRunActivities(
        ready,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        "control",
        deployment="local-djb",
    ).start_workflows()

    assert (started, client.ids) == (1, [str(mine)])


async def test_a_run_an_older_api_wrote_is_claimed_by_the_first_worker_only(
    sessions, store
) -> None:
    """Codex (PR 888): a row written while the migration ran ahead of the API's deploy
    has no owner; the first worker to look takes it, and the next starts nothing."""
    mine, _ = await _two_stacks(sessions, store)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == mine)
            .values(deployment=None)
        )
    ready = SimpleNamespace(sessions=sessions)  # start_workflows reads only sessions
    first, second = _Starts(), _Starts()

    for client, name in ((first, "prod"), (second, "local-djb")):
        await PluginRunActivities(
            ready,  # type: ignore[arg-type]
            client,  # type: ignore[arg-type]
            "control",
            deployment=name,
        ).start_workflows()

    async with sessions() as session:
        owner = (await session.get(Analysis, mine)).deployment
    assert (owner, str(mine) in first.ids, str(mine) in second.ids) == (
        "prod",
        True,
        False,
    )


async def test_a_workflow_on_the_wrong_stack_touches_neither_the_row_nor_its_secret(
    sessions, store, tmp_path
) -> None:
    """Codex (PR 888): a workflow an older worker started for another stack's run
    stages nothing, launches nothing, and at finish stops only its own execution."""
    _, theirs = await _two_stacks(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, secrets), deployment="local-djb"
    )
    own = Launched(execution="exec-mine", secret_version="1", secret_ref="ref")

    staged = await activities.stage(str(theirs))
    launched = await activities.launch(str(theirs), "cas:x/y")
    await activities.finish(str(theirs), Seen(state=ExecutionState.FAILED), own)

    async with sessions() as session:
        row = await session.get(Analysis, theirs)
    assert (staged, launched.execution, jobs.runs) == ("", "", [])
    assert (jobs.cancelled, secrets.deleted) == (["exec-mine"], [])
    assert row is not None and row.status == AnalysisStatus.QUEUED


async def test_an_unclaimed_run_in_flight_at_the_upgrade_still_launches(
    sessions, store, tmp_path
) -> None:
    """Self-review (PR 888): a pre-migration row whose workflow was already running
    has no owner; the upgraded worker still launches it instead of cancelling it."""
    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id)
            .values(deployment=None)
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, secrets), deployment="local-djb"
    )

    launched = await activities.launch(str(analysis_id), "cas:x/y")

    assert launched.execution and len(jobs.runs) == 1


async def test_two_stacks_launching_one_unclaimed_run_launch_it_once(
    sessions, store, tmp_path
) -> None:
    """Codex (PR 888): workflows two stacks started before the migration both reach
    launch; the first claims the row under its lock and the second launches nothing."""
    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id)
            .values(deployment=None)
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    stacks = [
        PluginRunActivities(
            _deps(sessions, store, tmp_path, jobs, secrets), deployment=name
        )
        for name in ("prod", "local-djb")
    ]

    first = await stacks[0].launch(str(analysis_id), "cas:x/y")
    second = await stacks[1].launch(str(analysis_id), "cas:x/y")

    async with sessions() as session:
        owner = (await session.get(Analysis, analysis_id)).deployment
    assert (bool(first.execution), second.execution, len(jobs.runs), owner) == (
        True,
        "",
        1,
        "prod",
    )


async def test_an_unclaimed_run_already_launched_is_left_to_its_own_workflow(
    sessions, store, tmp_path
) -> None:
    """Security review (PR 888): a pre-upgrade row with an execution is never claimed,
    so another stack neither launches it again nor strands its secret and filing."""
    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(Analysis)
            .where(Analysis.analysis_id == analysis_id)
            .values(deployment=None, execution=EXECUTION, producer="run-analysis@0.3.0")
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, secrets), deployment="local-djb"
    )

    launched = await activities.launch(str(analysis_id), "cas:x/y")

    async with sessions() as session:
        owner = (await session.get(Analysis, analysis_id)).deployment
    assert (launched.execution, jobs.runs, owner) == ("", [], None)


async def test_a_stack_with_no_plugin_job_fails_only_its_own_queued_runs(
    sessions, store
) -> None:
    """Principal (2026-10-12): a stack that cannot run plugins never fails a run another
    stack launched and can run."""
    mine, theirs = await _two_stacks(sessions, store)

    await PluginRunActivities(
        None, sessions=sessions, deployment="local-djb"
    ).start_workflows()

    async with sessions() as session:
        statuses = {
            analysis_id: (await session.get(Analysis, analysis_id)).status
            for analysis_id in (mine, theirs)
        }
    assert statuses == {mine: AnalysisStatus.FAILED, theirs: AnalysisStatus.QUEUED}


@pytest.mark.parametrize(
    "change", ["off", "withdrawn", "replaced", "everyone", "demoted"]
)
async def test_switching_off_or_withdrawing_the_credential_stops_a_queued_run(
    sessions, store, tmp_path, change
) -> None:
    """Security review (PR 827): the frozen pick never outlives the launch's rules; a
    switch or role the launcher no longer passes, or a lost credential, stops it."""
    from ge_worker.plugin_runs import PluginRunUnavailable

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        settings = await session.get(PluginSettings, "run-analysis")
        assert settings is not None
        if change == "off":
            settings.launch = PluginLaunch.OFF
        elif change == "everyone":
            settings.launch = PluginLaunch.EVERYONE
        elif change == "demoted":
            launcher = await session.get(User, LAUNCHER)
            assert launcher is not None
            launcher.role = Role.CONTRIBUTOR
        elif change == "withdrawn":
            settings.credential_id = None
        else:
            other = await register_credential(
                session,
                store,
                user_id=ADMIN,
                provider=CredentialProvider.OPENAI,
                kind=CredentialKind.API_KEY,
                secret="sk-proj-" + "Zq7Wm2x" * 7,
                salt=SALT,
                label="another",
            )
            settings.credential_id = other.credential_id
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    with pytest.raises(PluginRunUnavailable):
        await activities.launch(str(analysis_id), "cas:x/y")

    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_run_open_to_everyone_starts_on_its_launchers_own_credential(
    sessions, store, tmp_path
) -> None:
    """On Everyone a queued run spends only its launcher's credential, and it starts."""
    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        settings = await session.get(PluginSettings, "run-analysis")
        analysis = await session.get(Analysis, analysis_id)
        assert settings is not None and analysis is not None
        settings.launch = PluginLaunch.EVERYONE
        analysis.submitted_by = ADMIN
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await activities.launch(str(analysis_id), "cas:x/y")

    assert len(jobs.runs) == 1


async def test_the_party_check_holds_no_lock_a_deletion_would_wait_on(
    sessions, store
) -> None:
    """Security review (PR 827): a launch goes on to call Secret Manager and Cloud Run,
    so its launcher and payer check takes no lock that would hold off a tombstone."""
    import sqlalchemy as sa

    from ge_api.services.plugin_runs import parties_active

    await _seed(sessions, store)
    async with sessions() as checking, checking.begin():
        assert await parties_active(checking, LAUNCHER, ADMIN)
        async with sessions() as deleting, deleting.begin():
            locked = await deleting.execute(
                sa.select(User.user_id)
                .where(User.user_id.in_([LAUNCHER, ADMIN]))
                .with_for_update(nowait=True)
            )
            assert sorted(locked.scalars()) == sorted([LAUNCHER, ADMIN])


async def test_staging_obeys_the_launch_rules_before_it_reads_the_target(
    sessions, store, tmp_path
) -> None:
    """Security review (PR 827): staging reads the target's files as its launcher, so a
    plugin switched off since the click stops it before any read."""
    from ge_worker.plugin_runs import PluginRunUnavailable

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        settings = await session.get(PluginSettings, "run-analysis")
        assert settings is not None
        settings.launch = PluginLaunch.OFF
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    with pytest.raises(ApplicationError) as refused:
        await activities.stage(str(analysis_id))
    assert (refused.value.type, refused.value.non_retryable) == (
        PluginRunUnavailable.__name__,
        True,
    )


async def test_staging_holds_no_transaction_while_it_reads_and_uploads(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """Codex (PR 827): staging can take an hour, so the analysis is read and written in
    short transactions and no connection sits idle in one during the upload."""
    import sqlalchemy as sa

    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    idle: list[int] = []

    async def staged(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        """Stand in for the recording and upload; count open transactions meanwhile."""
        async with sessions() as looking:
            idle.append(
                await looking.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname ="
                        " current_database() AND state LIKE 'idle in transaction%'"
                    )
                )
            )
        return "cas:x/y", {}

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", staged)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    await activities.stage(str(analysis_id))

    assert idle == [0]


async def test_a_run_whose_following_failed_is_stopped_before_its_secret_goes(
    sessions, store, tmp_path
) -> None:
    """A polling outage requests cancellation but retains the secret until finish
    can verify shutdown and complete the credential hand-back."""
    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")

    async def outage(name: str) -> ExecutionView | None:
        """The look that failed is still failing."""
        raise RuntimeError("503 Service Unavailable")

    jobs.get = outage  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="503 Service Unavailable"):
        await activities.finish(
            str(analysis_id),
            Seen(state=ExecutionState.FAILED, message="503 Service Unavailable"),
            launched,
        )

    assert jobs.cancelled == [EXECUTION]
    assert secrets.deleted == []
    assert f"ge-plugin-{analysis_id}" in secrets.versions


async def test_an_execution_the_launch_could_not_record_is_stopped(
    sessions, store, tmp_path
) -> None:
    """Security review (PR 827): when the launch's transaction fails after Cloud Run
    started the execution, nothing would follow it, so the launch cancels it."""
    import sqlalchemy as sa

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    started = jobs.run

    async def run_then_lose_the_row(
        env, *, timeout_seconds, record, lane="cloud-run", resources=None, user_id=None
    ):  # noqa: ANN001, ANN202
        """Start the execution, then drop the row so the launch cannot record it."""
        name = await started(env, timeout_seconds=timeout_seconds, record=record)
        async with sessions() as other, other.begin():
            await other.execute(
                sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
            )
        return name

    jobs.run = run_then_lose_the_row  # type: ignore[method-assign]
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launched = await activities.launch(str(analysis_id), "cas:x/y")

    assert launched.execution == EXECUTION
    assert jobs.cancelled == [EXECUTION]
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED), launched
    )
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


async def test_a_cancelled_run_is_stopped_before_its_secret_goes(
    sessions, store, tmp_path
) -> None:
    """Review (PR 827): a run whose workflow was cancelled while it still ran has its
    execution cancelled by finish, not only its secret deleted."""
    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.CANCELLED), launched
    )

    assert jobs.cancelled == [EXECUTION]
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


async def test_revoking_the_credential_stops_a_run_already_executing(
    sessions, store, tmp_path
) -> None:
    """CI review (PR 827): revoking cancels a running analysis too; the next look
    sees it and cancels the live execution."""
    from ge_api.services.credentials import revoke_credential

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    async with sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None and analysis.credential_id is not None
        await revoke_credential(
            session, credential_id=analysis.credential_id, user_id=ADMIN
        )

    await activities.poll(str(analysis_id), launched.execution)

    assert jobs.cancelled == [EXECUTION]


@pytest.mark.parametrize("starts", ["before the read", "between read and write"])
async def test_recovery_stops_a_revoked_run_whose_execution_is_or_turns_live(
    sessions, store, tmp_path, starts: str
) -> None:
    """Recovery cuts a revoked run its revoke's cancel skipped, at the next pass when
    the execution is recorded after a read, and the poll then stops it."""
    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
        assert row is not None
        deployment = row.deployment
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = sessions
    service._services = SimpleNamespace(settings=SimpleNamespace(deployment=deployment))

    async def revoke_without_its_cancel() -> None:
        """Commit the revocation alone, as when its cancel skips a locked row."""
        async with sessions() as session, session.begin():
            await session.execute(
                sa.update(UserCredential).values(revoked_at=datetime.now(UTC))
            )

    started = jobs.run

    async def run_as_recovery_passes(env, **options):  # noqa: ANN001, ANN003, ANN202
        """Revoke and run a whole recovery pass before the execution is recorded."""
        await revoke_without_its_cancel()
        assert await service.mark_revoked_runs() == ([], [])
        return await started(env, **options)

    if starts == "between read and write":
        jobs.run = run_as_recovery_passes  # type: ignore[method-assign]
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    if starts == "before the read":
        await revoke_without_its_cancel()
    assert jobs.cancelled == []

    assert await service.mark_revoked_runs() == ([analysis_id], [])
    seen = await activities.poll(str(analysis_id), launched.execution)

    assert (seen.state, jobs.cancelled) == (ExecutionState.CANCELLED, [EXECUTION])
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
    assert analysis is not None and analysis.status == AnalysisStatus.CANCELLED


@pytest.mark.parametrize("deleted", [ADMIN, LAUNCHER])
async def test_a_deleted_launcher_or_payer_stops_a_run_already_executing(
    sessions, store, tmp_path, deleted: str
) -> None:
    """Codex security (PR 827): a deletion while the run executes is read on the next
    look, as launch reads it, and the live execution is cancelled."""
    from datetime import UTC, datetime

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    async with sessions() as session, session.begin():
        session.add(Identity(provider="workos", subject="sub", user_id=deleted))
        session.add(
            IdentityDeletion(
                provider="workos",
                subject="sub",
                event_id="evt-1",
                deleted_at=datetime.now(UTC),
            )
        )

    await activities.poll(str(analysis_id), launched.execution)

    assert jobs.cancelled == [EXECUTION]
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None
        # Cancelled like a revoke, so a report the run still writes is never filed.
        assert (analysis.status, analysis.ended_at is not None) == (
            AnalysisStatus.CANCELLED,
            True,
        )


async def test_a_switch_off_or_a_role_change_leaves_an_executing_run_running(
    sessions, store, tmp_path
) -> None:
    """Both writes refuse a new launch, and the poll reads neither for a run already
    executing, so their writers mark chats only."""
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.plugin_runs import (
        PluginPick,
        queued_run_refusal,
        save_settings,
    )
    from ge_api.services.user_roles import set_role

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(ExecutionState.RUNNING), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    async with sessions() as session, session.begin():
        admin = await DatabasePrincipalRepository.read_principal(session, ADMIN)
        assert admin is not None
        await save_settings(
            session,
            admin,
            "run-analysis",
            launch=PluginLaunch.OFF,
            pick=PluginPick(None, None, None),
        )
        await set_role(session, LAUNCHER, Role.CONTRIBUTOR)
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None
        assert await queued_run_refusal(session, analysis, "run-analysis") is not None

    seen = await activities.poll(str(analysis_id), launched.execution)

    assert seen.state is ExecutionState.RUNNING
    assert jobs.cancelled == []
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None and analysis.status == AnalysisStatus.QUEUED


async def test_a_run_whose_analysis_is_gone_is_stopped(
    sessions, store, tmp_path
) -> None:
    """Background review (PR 827): an analysis deleted while its run executes leaves
    nothing to file for, so the next look cancels the execution."""
    import sqlalchemy as sa

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(AnalysisJob).where(AnalysisJob.analysis_id == analysis_id)
        )
        await session.execute(
            sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
        )

    await activities.poll(str(analysis_id), launched.execution)

    assert jobs.cancelled == [EXECUTION]


async def test_a_launch_holds_no_transaction_across_the_cloud_calls(
    sessions, store, tmp_path
) -> None:
    """CI review (PR 827): Secret Manager and Cloud Run can be slow, so no connection
    sits idle in a transaction while the execution starts."""
    import sqlalchemy as sa

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    started = jobs.run
    idle: list[int] = []

    async def counting(
        env, *, timeout_seconds, record, lane="cloud-run", resources=None, user_id=None
    ):  # noqa: ANN001, ANN202
        """Start the execution, counting open transactions meanwhile."""
        async with sessions() as looking:
            idle.append(
                await looking.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname ="
                        " current_database() AND state LIKE 'idle in transaction%'"
                    )
                )
            )
        return await started(env, timeout_seconds=timeout_seconds, record=record)

    jobs.run = counting  # type: ignore[method-assign]
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launched = await activities.launch(str(analysis_id), "cas:x/y")

    assert idle == [0]
    assert launched.execution == EXECUTION


async def test_a_run_cancelled_while_it_starts_is_recorded_and_stopped_by_the_poll(
    sessions, store, tmp_path
) -> None:
    """Security review (PR 827): a cancel (a revoke, say) landing while Cloud Run
    starts the execution does not lose it; the poll's retried cancel stops it."""
    import sqlalchemy as sa

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    started = jobs.run

    async def run_then_cancel(
        env, *, timeout_seconds, record, lane="cloud-run", resources=None, user_id=None
    ):  # noqa: ANN001, ANN202
        """Start the execution, then cancel the analysis as a revoke would."""
        name = await started(env, timeout_seconds=timeout_seconds, record=record)
        async with sessions() as other, other.begin():
            await other.execute(
                sa.update(Analysis)
                .where(Analysis.analysis_id == analysis_id)
                .values(status=AnalysisStatus.CANCELLED)
            )
        return name

    async def refused(name: str) -> None:
        """Cloud Run refusing the one-shot cancel."""
        raise RuntimeError("503 Service Unavailable")

    jobs.run = run_then_cancel  # type: ignore[method-assign]
    cancel = jobs.cancel
    jobs.cancel = refused  # type: ignore[method-assign]
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    launched = await activities.launch(str(analysis_id), "cas:x/y")
    jobs.cancel = cancel  # type: ignore[method-assign]
    await activities.poll(str(analysis_id), launched.execution)

    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
    assert launched.execution == EXECUTION
    assert analysis is not None and analysis.execution == EXECUTION
    assert jobs.cancelled == [EXECUTION]


async def test_filing_reads_and_stores_the_report_before_it_locks_the_row(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """CI review (PR 827): the report's reads, scan and manifest upload can be slow,
    so no transaction is open while the manifest is stored."""
    import sqlalchemy as sa

    from ge_core.plugin_exec import store_report
    from ge_core.run_plugins import plugin, plugins_root

    analysis_id = await _seed(sessions, store)
    deps = _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    out = tmp_path / "analysis"
    (out / "sections").mkdir(parents=True)
    (out / "SUMMARY.md").write_text("# Summary\n")
    root = plugins_root()
    assert root is not None
    report = await store_report(plugin("run-analysis", root), out, deps.storage)
    await deps.named.write(
        result_name(analysis_id),
        PluginResult(exit_code=0, report=report).model_dump_json().encode(),
    )
    idle: list[int] = []
    put_bytes = type(deps.storage).put_bytes

    async def counting(self, data, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Store the manifest, counting open transactions meanwhile."""
        async with sessions() as looking:
            idle.append(
                await looking.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname ="
                        " current_database() AND state LIKE 'idle in transaction%'"
                    )
                )
            )
        return await put_bytes(self, data, **kwargs)

    monkeypatch.setattr(type(deps.storage), "put_bytes", counting)

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED)
    )

    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
    assert row is not None and row.status == AnalysisStatus.READY, row and row.error
    assert idle == [0]


async def test_finish_stops_an_execution_the_launch_recorded_but_never_returned(
    sessions, store, tmp_path
) -> None:
    """Codex (PR 827): a worker that died after recording the execution leaves the
    workflow with no handle; finish reads it from the analysis and stops it."""
    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    await activities.launch(str(analysis_id), "cas:x/y")

    await activities.finish(
        str(analysis_id),
        Seen(state=ExecutionState.FAILED, message="the launch did not return"),
        None,
    )

    assert jobs.cancelled == [EXECUTION]
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


@pytest.mark.parametrize("source_status", ["queued", "failed", "cancelled", "ready"])
async def test_comparison_stage_checks_actual_source_states(
    sessions, store, tmp_path, monkeypatch, source_status
) -> None:
    """Staging waits or refuses before paid execution, and ready sources proceed."""
    from ge_api.db.tables import AnalysisSource
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        row = await session.get(Analysis, analysis_id)
        row.target_kind = AnalysisTarget.COMPARISON
        sources = [
            Analysis(
                target_kind="jobs",
                producer=_producer(),
                agent="codex",
                submitted_by=LAUNCHER,
                status=state,
                manifest_digest="sha256:" + "a" * 64 if state == "ready" else None,
                file_count=1 if state == "ready" else None,
                unpacked_bytes=1 if state == "ready" else None,
            )
            for state in (source_status, "ready")
        ]
        session.add_all(sources)
        await session.flush()
        row.baseline_analysis_id = sources[0].analysis_id
        session.add_all(
            AnalysisSource(analysis_id=analysis_id, source_analysis_id=s.analysis_id)
            for s in sources
        )
    staged = []

    async def stage(target, found, **kwargs):
        """Record crossing the storage boundary after the real state checks."""
        staged.append(target)
        return "cas:skill", {}

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    if source_status in ("failed", "cancelled"):
        with pytest.raises(ApplicationError, match="retry that source"):
            await activities.stage(str(analysis_id))
    else:
        assert await activities.stage(str(analysis_id)) == (
            plugin_runs.STAGE_WAIT if source_status == "queued" else "cas:skill"
        )
    assert len(staged) == (1 if source_status == "ready" else 0)


async def _comparison_of(sessions, source_id: UUID) -> UUID:  # noqa: ANN001
    """A queued comparison that lists *source_id* as its only source."""
    from ge_api.db.tables import AnalysisSource

    async with sessions() as session, session.begin():
        source = await session.get_one(Analysis, source_id)
        comparison = Analysis(
            target_kind=AnalysisTarget.COMPARISON,
            producer=_producer(),
            agent="codex",
            model=source.model,
            picked_model=source.picked_model,
            effort=source.effort,
            credential_id=source.credential_id,
            submitted_by=LAUNCHER,
            status=AnalysisStatus.QUEUED,
            baseline_analysis_id=source_id,
        )
        session.add(comparison)
        await session.flush()
        session.add(
            AnalysisSource(
                analysis_id=comparison.analysis_id, source_analysis_id=source_id
            )
        )
        return comparison.analysis_id


async def _look_of(sessions, analysis_id: UUID):  # noqa: ANN001, ANN202
    """The analysis's `look_at`."""
    async with sessions() as session:
        return await session.scalar(
            sa.select(Analysis.look_at).where(Analysis.analysis_id == analysis_id)
        )


@pytest.mark.parametrize("earlier", [False, True])
async def test_a_comparison_waiting_on_a_source_records_its_deadline_as_its_look(
    sessions, store, tmp_path, earlier
) -> None:
    """R8: the stage that finds a source queued leaves the 24 hour deadline as the row's
    look, so the dispatcher wakes it then; a look already due sooner is kept."""
    from ge_worker import plugin_runs

    source = await _seed(sessions, store)
    comparison = await _comparison_of(sessions, source)
    deadline = datetime.now(UTC) + timedelta(hours=24)
    soon = datetime.now(UTC) + timedelta(minutes=5)
    if earlier:
        async with sessions() as session, session.begin():
            await session.execute(
                sa.update(Analysis)
                .where(Analysis.analysis_id == comparison)
                .values(look_at=soon)
            )
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    result = await activities.stage(str(comparison), deadline.isoformat())

    assert result == plugin_runs.STAGE_WAIT
    assert await _look_of(sessions, comparison) == (soon if earlier else deadline)


async def test_a_source_that_ends_sets_a_look_on_the_comparisons_listing_it(
    sessions, store, tmp_path
) -> None:
    """R8: filing a source wakes its comparisons, in the transaction that files it."""
    source = await _seed(sessions, store)
    comparison = await _comparison_of(sessions, source)
    other = await _comparison_of(sessions, await _seed_other_source(sessions))
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    await activities.finish(str(source), Seen(state=ExecutionState.FAILED))

    assert await _look_of(sessions, comparison) is not None
    assert await _look_of(sessions, other) is None


async def _seed_other_source(sessions) -> UUID:  # noqa: ANN001
    """A second queued analysis no finished source relates to."""
    async with sessions() as session, session.begin():
        row = Analysis(
            target_kind=AnalysisTarget.JOBS,
            producer=_producer(),
            agent="codex",
            submitted_by=LAUNCHER,
            status=AnalysisStatus.QUEUED,
        )
        session.add(row)
        await session.flush()
        return row.analysis_id


async def test_round_staging_keeps_private_previous_recommendations_private(
    store, tmp_path, monkeypatch
) -> None:
    """The round-specific publication guard cannot widen inherited private context."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_worker import plugin_runs

    row = SimpleNamespace(
        status=AnalysisStatus.QUEUED,
        target_kind=AnalysisTarget.ROUND,
        producer=_producer(),
        round_id=uuid4(),
        submitted_by=LAUNCHER,
        public_inputs=False,
        deployment=None,
        execution=None,
    )
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock()
    session.get = AsyncMock(return_value=row)
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock()
    monkeypatch.setattr(plugin_runs, "queued_run_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin_runs, "staging_target", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        plugin_runs, "stage_plugin_run", AsyncMock(return_value=("cas:skill", {}))
    )
    monkeypatch.setattr(plugin_runs, "public_inputs", AsyncMock(return_value=True))
    deps = _deps(lambda: session, store, tmp_path, FakeJobs(), FakeSecrets())
    assert await PluginRunActivities(deps).stage(str(uuid4())) == "cas:skill"
    assert row.public_inputs is False


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (lambda: PluginRunUnavailable("the plugin's credential is not usable"), True),
        (
            lambda: ValueError("comparison inputs exceed 32 MiB; select fewer reports"),
            True,
        ),
        (lambda: HTTPException(status_code=403, detail="trial is not readable"), True),
        (lambda: HTTPException(status_code=503, detail="storage unavailable"), False),
        (lambda: ConnectionError("connection reset by peer"), False),
        (lambda: CorruptObject("object ended early for sha256:ab"), False),
    ],
    ids=[
        "refusal",
        "bad-input",
        "client-error",
        "server-error",
        "connection",
        "short-read",
    ],
)
async def test_a_stage_refusal_is_not_retried_and_a_fault_is(
    monkeypatch, store, tmp_path, error, refused
) -> None:
    """A refusal fails the run on its first attempt with its own message; a database,
    storage or 5xx fault stays retryable, so a restart or an outage never ends it."""
    raised = error()
    monkeypatch.setattr(
        PluginRunActivities, "_stage", AsyncMock(side_effect=raised), raising=True
    )
    deps = _deps(lambda: MagicMock(), store, tmp_path, FakeJobs(), FakeSecrets())

    with pytest.raises(ApplicationError if refused else type(raised)) as caught:
        await PluginRunActivities(deps).stage(str(uuid4()))

    if refused:
        assert caught.value.message == str(raised)
        assert caught.value.type == type(raised).__name__
        assert caught.value.non_retryable
    else:
        assert caught.value is raised


async def test_claude_subscription_launch_skips_unsupported_refresh(
    sessions, store, tmp_path
):
    """Raw Anthropic tokens reach one-shot jobs without Codex refresh."""
    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    analysis_id = await _seed(
        sessions,
        store,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=token,
    )
    async with sessions() as db, db.begin():
        analysis = await db.get(Analysis, analysis_id)
        settings = await db.get(PluginSettings, "run-analysis")
        for row in (analysis, settings):
            row.agent = "claude-code"
            row.model = "anthropic/claude-sonnet-5-5"
            row.picked_model = "claude-sonnet-5-5"
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    assert launched.execution == EXECUTION
    assert secrets.versions[f"ge-plugin-{analysis_id}"][0].decode() == token
    order = PluginOrder.model_validate_json(jobs.runs[0][0][ORDER_ENV])
    assert order.cli == "claude-code" and order.credential.value == "signin"


def _grok_session(expires_at: datetime) -> str:
    """A `grok login` session file, every field as grok 1.0.62 wrote it (2026-10-18)."""
    entry = {
        "key": "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjE3OTAwMDAwMDB9.sig",
        "auth_mode": "oidc",
        "create_time": "2026-10-18T23:02:20.040311Z",
        "user_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "email": "someone@example.com",
        "first_name": "Someone",
        "profile_image_asset_id": "users/41fa0659/profile-picture.webp",
        "principal_type": "User",
        "principal_id": "41fa0659-a97e-433f-b31c-892af80ce3c2",
        "team_id": "dd267197-2536-41a4-8d27-4850fa70c302",
        "coding_data_retention_opt_out": True,
        "refresh_token": "rt-old-86-characters",
        "expires_at": expires_at.isoformat().replace("+00:00", "Z"),
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    scope = "https://auth.x.ai::b1a00492-073a-47ea-816f-4c329264a828"
    return json.dumps({scope: entry}, indent=2)


async def _seed_grok(sessions, store, expires_at: datetime) -> UUID:  # noqa: ANN001
    """The admin's grok-build settings on their grok sign-in, and one queued launch."""
    analysis_id = await _seed(
        sessions,
        store,
        provider=CredentialProvider.XAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_grok_session(expires_at),
        expires_at=expires_at,
    )
    async with sessions() as db, db.begin():
        analysis = await db.get(Analysis, analysis_id)
        settings = await db.get(PluginSettings, "run-analysis")
        for row in (analysis, settings):
            row.agent = "grok-build"
            row.model = "xai/grok-4.7"
            row.picked_model = "grok-4.7"
    return analysis_id


async def test_a_grok_run_holds_its_sign_in_without_the_refresh_token(
    sessions, store, tmp_path
):
    """The run's copy is the trial's: the single-use refresh token stays in the vault,
    so a run can neither spend it nor carry it out of the sandbox."""
    from ge_core.credentials.grok_session import grok_trial_session

    expires_at = datetime.now(UTC) + timedelta(hours=6)
    analysis_id = await _seed_grok(sessions, store, expires_at)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await activities.launch(str(analysis_id), "cas:x/y")

    (handed,) = secrets.versions[f"ge-plugin-{analysis_id}"]
    assert handed.decode() == grok_trial_session(_grok_session(expires_at))
    assert b"refresh_token" not in handed and b"rt-old" not in handed
    order = PluginOrder.model_validate_json(jobs.runs[0][0][ORDER_ENV])
    assert (order.cli, order.model, order.credential.value) == (
        "grok-build",
        "grok-4.7",
        "signin",
    )


@pytest.mark.parametrize("hours_left", [3, -1])
async def test_a_grok_launch_refreshes_a_session_under_five_hours_left(
    sessions, store, tmp_path, monkeypatch, hours_left
):
    """A grok run cannot refresh its own token, so a launch refreshes one with under
    xAI's five-hour lead left, as a trial launch does; three hours is not enough."""
    import httpx

    from ge_api.services import credentials
    from ge_worker import plugin_runs

    def respond(request: httpx.Request) -> httpx.Response:
        """xAI's token endpoint answering a refresh as it did on 2026-10-18."""
        assert str(request.url) == "https://auth.x.ai/oauth2/token"
        return httpx.Response(
            200,
            json={
                "access_token": "eyJhbGciOiJSUzI1NiJ9.eyJuZXcifQ.sig",
                "token_type": "Bearer",
                "expires_in": 21600,
                "refresh_token": "rt-new",
                "scope": "openid offline_access grok-cli:access",
            },
        )

    async def refresh(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """The worker's refresh, answered by the recorded endpoint."""
        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport) as http:
            return await credentials.refresh_due_sign_ins(*args, **kwargs, http=http)

    monkeypatch.setattr(plugin_runs, "refresh_due_sign_ins", refresh)
    analysis_id = await _seed_grok(
        sessions, store, datetime.now(UTC) + timedelta(hours=hours_left)
    )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await activities.launch(str(analysis_id), "cas:x/y")

    (handed,) = secrets.versions[f"ge-plugin-{analysis_id}"]
    (entry,) = json.loads(handed).values()
    assert entry["key"] == "eyJhbGciOiJSUzI1NiJ9.eyJuZXcifQ.sig"
    assert "refresh_token" not in entry


@pytest.mark.parametrize("hours_left", [3, 20])
async def test_a_grok_launch_refuses_a_due_session_an_edit_replaced_before_its_claim(
    sessions, store, tmp_path, monkeypatch, hours_left
) -> None:
    """A session an edit commits between the launch's transactions with under five
    hours left (grok's lead, not OpenAI's one) is refused; one with more is run."""
    from ge_worker import plugin_runs

    analysis_id = await _seed_grok(
        sessions, store, datetime.now(UTC) + timedelta(hours=10)
    )
    async with sessions() as db:
        credential_id = (await db.get_one(Analysis, analysis_id)).credential_id
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    def launch():  # noqa: ANN202
        """The launch, parked before its claim by `launch_after_edit`."""
        return launch_after_edit(
            plugin_runs,
            monkeypatch,
            sessions,
            store,
            credential_id,
            _grok_session(datetime.now(UTC) + timedelta(hours=hours_left)),
            lambda: activities.launch(str(analysis_id), "cas:x/y"),
        )

    if hours_left == 3:
        with pytest.raises(CredentialUnusable, match="start it again"):
            await launch()
        assert (jobs.runs, secrets.versions) == ([], {})
        return
    launched = await launch()
    async with sessions() as db:
        current = await db.get_one(UserCredential, credential_id)
    assert launched.secret_ref == current.secret_ref
    assert len(jobs.runs) == 1


async def test_private_override_owner_is_checked_before_secret_materialization(
    sessions, store, tmp_path
):
    """Queued private instructions cannot use another user's sponsor secrets."""
    from ge_api.db.tables import SkillOverlay
    from ge_worker.plugin_runs import PluginRunUnavailable

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        overlay = SkillOverlay(
            owner_id=LAUNCHER,
            manifest_digest="sha256:" + "a" * 64,
            folders=["skill"],
            file_count=1,
            unpacked_bytes=1,
        )
        session.add(overlay)
        await session.flush()
        analysis = await session.get(Analysis, analysis_id)
        analysis.skill_overlay_id = overlay.overlay_id
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    with pytest.raises(PluginRunUnavailable, match="credential owner"):
        await activities.launch(str(analysis_id), "cas:sha256:" + "b" * 64 + "/skill")
    assert jobs.runs == []
    assert secrets.versions == {}


async def test_staging_retains_private_source_provenance(
    sessions, store, tmp_path, monkeypatch
):
    """A staged report retains private source provenance."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        job = JobSubmission(
            submitted_by=LAUNCHER,
            harbor_job_config={"skill_overlay": {"owner_only": True}},
        )
        session.add(job)
        await session.flush()
        job_id = job.job_id

    async def stage(*args, **kwargs):
        """Return the recorder's private source while bypassing artifact I/O."""
        return "cas:sha256:" + "b" * 64 + "/analyze-runs", {f"/jobs/{job_id}": {}}

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    assert await activities.stage(str(analysis_id))
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
        assert analysis.owner_only


async def test_staging_stamps_a_report_that_read_an_owner_only_trial(
    sessions, store, tmp_path, monkeypatch
):
    """A trial recorded owner-only after launch stamps the report its writer's alone
    at staging, though its run's config stays public, as a regrade of a private run."""
    from ge_api.db.tables import Job, Trial
    from ge_core.models.market import CredentialSource
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        job = JobSubmission(submitted_by=LAUNCHER, harbor_job_config={})
        session.add(job)
        await session.flush()
        session.add(Job(job_id=job.job_id, harbor_payload={}))
        await session.flush()
        trial = Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name="regrade",
            task_name="org/task",
            task_digest="sha256:" + "c" * 64,
            agent_name="codex",
            model_name="openai/gpt-5.6-terra",
            submitted_by=LAUNCHER,
            credential_source=CredentialSource.UNKNOWN,
            finished_at=datetime.now(UTC),
            harbor_payload={},
            owner_only=True,
        )
        session.add(trial)
        job_id, trial_id = job.job_id, trial.trial_id

    async def stage(*args, **kwargs):
        """Return the recorder's run and its trial while bypassing artifact I/O."""
        recorded = {f"/jobs/{job_id}": {}, f"/trials/{trial_id}": {}}
        return "cas:sha256:" + "b" * 64 + "/analyze-runs", recorded

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    assert await activities.stage(str(analysis_id))
    async with sessions() as session:
        analysis = await session.get(Analysis, analysis_id)
        assert analysis.owner_only


async def test_staging_records_the_trials_a_report_read_and_a_restage_replaces_them(
    sessions, store, tmp_path, monkeypatch
):
    """The trial routes a staging recorded become the report's input rows, without
    their file sub-routes, and staging the report again replaces them."""
    from ge_api.db.tables import AnalysisInputTrial
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    first, second, third = uuid4(), uuid4(), uuid4()
    reads = [
        {
            f"/jobs/{uuid4()}": {},
            f"/trials/{first}": {},
            f"/trials/{first}/files": {},
            f"/trials/{second}": {},
        },
        {f"/trials/{third}": {}},
    ]

    async def stage(*args, **kwargs):
        """Return the next staging's recorded reads while bypassing artifact I/O."""
        return "cas:sha256:" + "b" * 64 + "/analyze-runs", reads.pop(0)

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    recorded = []
    for _ in range(2):
        assert await activities.stage(str(analysis_id))
        async with sessions() as session:
            rows = await session.scalars(
                sa.select(AnalysisInputTrial.trial_id).where(
                    AnalysisInputTrial.analysis_id == analysis_id
                )
            )
            recorded.append(set(rows))
    assert recorded == [{first, second}, {third}]


async def test_staging_a_launch_narrowed_to_one_model_records_its_whole_job(
    sessions, store, tmp_path, monkeypatch
):
    """A launch narrowed to one model's trial still stages its job's root result.json
    and logs, which carry the other model's trial, so both are recorded as read."""
    from ge_api.db.tables import AnalysisInputTrial, Job, Trial
    from ge_core.models.market import CredentialSource
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    async with sessions() as session, session.begin():
        job = JobSubmission(submitted_by=LAUNCHER, harbor_job_config={})
        session.add(job)
        await session.flush()
        session.add(Job(job_id=job.job_id, harbor_payload={}))
        await session.flush()
        named, sibling = (
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name=f"task__{index}",
                task_name="org/task",
                task_digest="sha256:" + "c" * 64,
                agent_name="codex",
                model_name=model,
                submitted_by=LAUNCHER,
                credential_source=CredentialSource.UNKNOWN,
                finished_at=datetime.now(UTC),
                harbor_payload={},
            )
            for index, model in enumerate(
                ("openai/gpt-5.6-terra", "anthropic/claude-sonnet-5-5")
            )
        )
        session.add_all([named, sibling])
        job_id, named_id, sibling_id = job.job_id, named.trial_id, sibling.trial_id

    async def stage(*args, **kwargs):
        """Return what a launch narrowed to the first model records, bypassing I/O."""
        recorded = {f"/jobs/{job_id}": {}, f"/trials/{named_id}": {}}
        return "cas:sha256:" + "b" * 64 + "/analyze-runs", recorded

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    assert await activities.stage(str(analysis_id))
    async with sessions() as session:
        rows = await session.scalars(
            sa.select(AnalysisInputTrial.trial_id).where(
                AnalysisInputTrial.analysis_id == analysis_id
            )
        )
        assert set(rows) == {named_id, sibling_id}


async def test_staging_a_group_report_records_a_regrade_replaced_while_it_uploads(
    sessions, store, tmp_path, monkeypatch
):
    """A group's values include a regrade outside its lineage, so the report records the
    group's trials as staging read them, the regrade a later one replaced among them."""
    from test_run_group_concurrency import _seed_capped_group

    from ge_api.db.tables import AnalysisInputTrial, Job, Trial, TrialReward
    from ge_api.db.tables.jobs import REPLACE_GRADING
    from ge_api.plugin_inputs import _GROUP_TRIALS
    from ge_core.models.market import CredentialSource
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)

    def trial(job_id: UUID, name: str) -> Trial:
        """A finished trial of *job_id*, shaped as a Harbor result writes it."""
        return Trial(
            trial_id=uuid4(),
            job_id=job_id,
            trial_name=name,
            task_name="org/task",
            task_digest="sha256:" + "c" * 64,
            agent_name="codex",
            model_name="openai/gpt-5.6-terra",
            submitted_by=LAUNCHER,
            credential_source=CredentialSource.UNKNOWN,
            finished_at=datetime.now(UTC),
            harbor_payload={},
        )

    async def regrade_of(session, task_id: UUID, trial_id: UUID, name: str) -> Trial:
        """A scored regrade of *trial_id*, run outside the group's lineage."""
        job = JobSubmission(
            kind="harbor_run",
            submitted_by=LAUNCHER,
            task_id=task_id,
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            retry_of_trial_id=trial_id,
            grading_purpose=REPLACE_GRADING,
        )
        session.add(job)
        await session.flush()
        session.add(Job(job_id=job.job_id, harbor_payload={}))
        await session.flush()
        regrade = trial(job.job_id, name)
        session.add(regrade)
        await session.flush()
        session.add(
            TrialReward(trial_id=regrade.trial_id, dimension="reward", value=1.0)
        )
        return regrade

    async with sessions() as session, session.begin():
        group_id, (source_job,) = await _seed_capped_group(
            session, submitted_by=LAUNCHER, max_concurrency=None, count=1
        )
        source_job.status = RunStatus.SUCCEEDED
        session.add(Job(job_id=source_job.job_id, harbor_payload={}))
        await session.flush()
        source = trial(source_job.job_id, "task__source")
        session.add(source)
        await session.flush()
        regrade = await regrade_of(session, source_job.task_id, source.trial_id, "a")
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None
        analysis.target_kind = AnalysisTarget.RUN_GROUP
        analysis.group_id = group_id
        task_id, source_id, regrade_id = (
            source_job.task_id,
            source.trial_id,
            regrade.trial_id,
        )
    later: list[UUID] = []

    async def stage(*args, **kwargs):
        """Record the group as staging reads it, then regrade its regrade mid-upload."""
        recorded = {
            f"/run-groups/{group_id}": {},
            f"/trials/{source_id}": {},
            _GROUP_TRIALS: [str(source_id), str(regrade_id)],
        }
        async with sessions() as session, session.begin():
            later.append((await regrade_of(session, task_id, regrade_id, "b")).trial_id)
        return "cas:sha256:" + "b" * 64 + "/analyze-runs", recorded

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    assert await activities.stage(str(analysis_id))
    async with sessions() as session:
        rows = await session.scalars(
            sa.select(AnalysisInputTrial.trial_id).where(
                AnalysisInputTrial.analysis_id == analysis_id
            )
        )
        assert set(rows) == {source_id, regrade_id}
    assert later and later[0] not in {source_id, regrade_id}


async def test_staging_a_round_report_records_no_member_the_round_gains_meanwhile(
    sessions, store, tmp_path, monkeypatch
):
    """A round report records the members staging read, so a trial the round takes in
    while the inputs upload is not among them."""
    from test_run_group_concurrency import _seed_capped_group

    from ge_api.db.tables import AnalysisInputTrial, CompletedRound, Job, Trial
    from ge_api.db.tables.run_groups import RunGroup
    from ge_core.models.market import CredentialSource
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    digest = "sha256:" + "d" * 64

    def trial(job_id: UUID, name: str) -> Trial:
        """A finished trial of *job_id*, shaped as a Harbor result writes it."""
        return Trial(
            trial_id=uuid4(),
            job_id=job_id,
            trial_name=name,
            task_name="org/task",
            task_digest="sha256:" + "c" * 64,
            agent_name="codex",
            model_name="openai/gpt-5.6-terra",
            submitted_by=LAUNCHER,
            credential_source=CredentialSource.UNKNOWN,
            finished_at=datetime.now(UTC),
            harbor_payload={},
        )

    async with sessions() as session, session.begin():
        group_id, (member_job, gained_job) = await _seed_capped_group(
            session, submitted_by=LAUNCHER, max_concurrency=None, count=2
        )
        group = await session.get(RunGroup, group_id)
        assert group is not None
        for job in (member_job, gained_job):
            job.status = RunStatus.SUCCEEDED
            session.add(Job(job_id=job.job_id, harbor_payload={}))
        await session.flush()
        member, gained = trial(member_job.job_id, "m"), trial(gained_job.job_id, "g")
        session.add_all([member, gained])
        await session.flush()
        round_row = CompletedRound(
            dataset_id=group.dataset_id,
            config_digest=digest,
            round_pool="pool",
            round_number=1,
            member_trial_ids=[member.trial_id],
            membership_digest=digest,
            completed_at=datetime.now(UTC),
        )
        session.add(round_row)
        await session.flush()
        analysis = await session.get(Analysis, analysis_id)
        assert analysis is not None
        analysis.target_kind = AnalysisTarget.ROUND
        analysis.round_id = round_row.round_id
        analysis.round_revision = 1
        round_id, member_id, gained_id = (
            round_row.round_id,
            member.trial_id,
            gained.trial_id,
        )

    async def stage(*args, **kwargs):
        """Record the round's first revision, then let it take in a trial mid-upload."""
        recorded = {
            f"/rounds/{round_id}": {"revision": 1, "membership_digest": digest},
            f"/trials/{member_id}": {},
        }
        async with sessions() as session, session.begin():
            await session.execute(
                sa.update(CompletedRound)
                .where(CompletedRound.round_id == round_id)
                .values(member_trial_ids=[member_id, gained_id], revision=2)
            )
        return "cas:sha256:" + "b" * 64 + "/analyze-runs", recorded

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", stage)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    assert await activities.stage(str(analysis_id))
    async with sessions() as session:
        rows = await session.scalars(
            sa.select(AnalysisInputTrial.trial_id).where(
                AnalysisInputTrial.analysis_id == analysis_id
            )
        )
        assert set(rows) == {member_id}


async def test_staging_heartbeats_while_recorded_inputs_are_uploaded(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """The real staging activity stays live while its input upload is awaiting IO."""
    import asyncio
    from dataclasses import replace
    from datetime import timedelta

    from temporalio.testing import ActivityEnvironment

    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    heartbeat = asyncio.Event()
    pulses = 0

    async def upload(*args, **kwargs):
        """Keep upload pending until repeated activity heartbeats arrive."""
        await asyncio.wait_for(heartbeat.wait(), timeout=1)
        return "cas:x/y", {}

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", upload)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    env = ActivityEnvironment()
    env.info = replace(env.info, heartbeat_timeout=timedelta(milliseconds=40))

    def on_heartbeat(*details):
        """Release the pending upload only after three scheduled pulses."""
        nonlocal pulses
        pulses += 1
        if pulses >= 3:
            heartbeat.set()

    env.on_heartbeat = on_heartbeat
    assert await env.run(activities.stage, str(analysis_id)) == "cas:x/y"
    assert pulses >= 3
    completed = pulses
    await asyncio.sleep(0.03)
    assert pulses == completed


def test_plugin_activity_import_does_not_load_job_service():
    """Plugin activity imports do not initialize the job service stack."""
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import ge_worker.plugin_runs, sys; "
            "assert 'ge_worker.service' not in sys.modules",
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("phase", ["initial_lock", "final_provenance"])
async def test_staging_heartbeats_during_database_waits(
    sessions, store, tmp_path, monkeypatch, phase
):
    """Both staging transactions keep heartbeating during healthy database waits."""
    import asyncio
    from dataclasses import replace
    from datetime import timedelta

    from temporalio.testing import ActivityEnvironment

    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    waiting = phase == "initial_lock"
    pulses = 0
    ready, release = asyncio.Event(), asyncio.Event()

    async def upload(*args, **kwargs):
        """Keep artifact staging immediate to isolate transaction waits."""
        return "cas:x/y", {}

    async def provenance(*args, **kwargs):
        """Hold final provenance until repeated pulses are observed."""
        nonlocal waiting
        waiting = True
        await release.wait()
        return False

    def on_heartbeat(*details):
        """Count only pulses inside the selected database phase."""
        nonlocal pulses
        if waiting:
            pulses += 1
            if pulses >= 3:
                ready.set()

    monkeypatch.setattr(plugin_runs, "stage_plugin_run", upload)
    if phase == "final_provenance":
        monkeypatch.setattr(plugin_runs, "owner_only_inputs", provenance)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )
    env = ActivityEnvironment()
    env.info = replace(env.info, heartbeat_timeout=timedelta(milliseconds=40))
    env.on_heartbeat = on_heartbeat
    async with sessions() as locker:
        if phase == "initial_lock":
            await locker.get(Analysis, analysis_id, with_for_update=True)
        task = asyncio.create_task(env.run(activities.stage, str(analysis_id)))
        try:
            await asyncio.wait_for(ready.wait(), timeout=1)
            assert not task.done()
        finally:
            release.set()
            await locker.rollback()
            if not ready.is_set():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert await task == "cas:x/y"
        completed = pulses
        await asyncio.sleep(0.03)
        assert pulses == completed


async def _usage(sessions, analysis_id):  # noqa: ANN001, ANN202
    """The plugin run's attempt and its close, if any."""
    from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose

    async with sessions() as session:
        attempt = await session.scalar(
            sa.select(ComputeUsageAttempt).where(
                ComputeUsageAttempt.attempt_key == f"plugin_run:{analysis_id}"
            )
        )
        close = (
            await session.get(ComputeUsageClose, attempt.attempt_id)
            if attempt
            else None
        )
    return attempt, close


async def test_a_launch_records_its_usage_before_the_execution_starts(
    sessions, store, tmp_path
) -> None:
    """The attempt names the launcher, the plugin and the template's 2 vCPU / 8 GiB."""
    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    seen_before_run: list[object] = []
    record_run = jobs.run

    async def run(
        env, *, timeout_seconds, record, lane="cloud-run", resources=None, user_id=None
    ):  # noqa: ANN001, ANN202
        """Run with a recorder that also checks the attempt exists before `:run`."""

        async def watched(shape):  # noqa: ANN001, ANN202
            """Record, then read the usage books as `:run` would find them."""
            await record(shape)
            seen_before_run.append((await _usage(sessions, analysis_id))[0])

        return await record_run(env, timeout_seconds=timeout_seconds, record=watched)

    jobs.run = run  # type: ignore[method-assign]
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))

    await activities.launch(str(analysis_id), "cas:x/y")

    (attempt,) = seen_before_run
    assert attempt is not None and jobs.runs  # recorded, then the execution started
    assert (attempt.user_id, attempt.feature, attempt.lane) == (
        LAUNCHER,
        "run-analysis",
        "cloudrun",
    )
    assert (attempt.vcpus, attempt.memory_mib, attempt.region) == (
        Decimal(2),
        8192,
        "us-east1",
    )


async def test_a_batch_launch_whose_create_failed_still_closes_its_attempt(
    sessions, store, tmp_path
) -> None:
    """A Batch launch records under its job id before creating the job; when the
    create fails no handle comes back, so finish closes that attempt (PR 1773)."""
    from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()

    async def run(
        env, *, timeout_seconds, record, lane="cloud-run", resources=None, user_id=None
    ):  # noqa: ANN001, ANN202
        """Record a Batch job as BatchPluginJobs does, then fail its create call."""
        await record(
            JobShape(
                "ge-plugin-batch-abc",
                "us-east1",
                None,
                None,
                lane="gcpbatch",
                machine_type="e2-standard-4",
                boot_disk_gib=50,
            )  # fmt: skip
        )
        raise RuntimeError("batch create failed")

    jobs.run = run  # type: ignore[method-assign]
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    with pytest.raises(RuntimeError, match="batch create failed"):
        await activities.launch(str(analysis_id), "cas:x/y")

    await activities.finish(str(analysis_id), Seen(state=ExecutionState.FAILED))

    async with sessions() as session:
        attempt = await session.scalar(
            sa.select(ComputeUsageAttempt).where(
                ComputeUsageAttempt.attempt_key == "ge-plugin-batch-abc"
            )
        )
        assert attempt is not None
        close = await session.get(ComputeUsageClose, attempt.attempt_id)
    assert close is not None and close.running_at is None


async def test_a_finish_closes_the_attempt_from_the_executions_own_times(
    sessions, store, tmp_path
) -> None:
    """Covers AE4: the close uses Cloud Run's start and completion, not the clock."""
    from datetime import UTC

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(ExecutionState.SUCCEEDED), FakeSecrets()
    jobs.start_time = datetime(2026, 10, 17, 18, 34, 45, tzinfo=UTC)
    jobs.completion_time = datetime(2026, 10, 17, 18, 40, 13, tzinfo=UTC)
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED), launched
    )

    _, close = await _usage(sessions, analysis_id)
    assert close is not None
    assert (close.running_at, close.ended_at) == (jobs.start_time, jobs.completion_time)
    assert (close.payer, close.execution_name) == ("user", EXECUTION)


async def test_a_deleted_analysis_keeps_its_usage(sessions, store, tmp_path) -> None:
    """R20: an analysis deleted mid-run keeps its attempt; finish still closes it."""
    from datetime import UTC

    analysis_id = await _seed(sessions, store)
    jobs, secrets = FakeJobs(ExecutionState.SUCCEEDED), FakeSecrets()
    jobs.start_time = jobs.completion_time = datetime(2026, 10, 17, 18, tzinfo=UTC)
    activities = PluginRunActivities(_deps(sessions, store, tmp_path, jobs, secrets))
    launched = await activities.launch(str(analysis_id), "cas:x/y")
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(AnalysisJob).where(AnalysisJob.analysis_id == analysis_id)
        )
        await session.execute(
            sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
        )

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED), launched
    )

    attempt, close = await _usage(sessions, analysis_id)
    assert attempt is not None and close is not None


async def test_a_finish_collects_the_revision_behind_the_run(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """The report reaches its revision with no browser asking for it."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    collect = AsyncMock(return_value=True)
    monkeypatch.setattr(plugin_runs, "collect_run", collect)
    deps = _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    await deps.named.write(
        result_name(analysis_id), PluginResult(exit_code=0).model_dump_json().encode()
    )

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED)
    )

    collect.assert_awaited_once()
    assert collect.await_args.args[1:] == (deps.storage, analysis_id)


async def test_a_failed_collection_leaves_the_finish_complete(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """Filing and secret cleanup stand, and the activity does not retry them."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    monkeypatch.setattr(
        plugin_runs, "collect_run", AsyncMock(side_effect=RuntimeError("storage down"))
    )
    secrets = FakeSecrets()
    deps = _deps(sessions, store, tmp_path, FakeJobs(), secrets)
    await deps.named.write(
        result_name(analysis_id), PluginResult(exit_code=0).model_dump_json().encode()
    )

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.SUCCEEDED)
    )

    async with sessions() as session:
        row = await session.get(Analysis, analysis_id)
    assert row is not None
    assert row.status == AnalysisStatus.FAILED
    assert secrets.deleted == [f"ge-plugin-{analysis_id}"]


async def test_a_launch_tells_an_open_page_the_run_started(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """The recorded execution reaches the page as an event, with no timer behind it."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    announce = AsyncMock()
    monkeypatch.setattr(plugin_runs, "announce_run", announce)
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    await activities.launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    announce.assert_awaited_once()
    assert announce.await_args.args[1] == analysis_id


async def test_a_lost_notice_never_fails_a_launch(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """The run is started and recorded, so a page that missed it still reads it."""
    from ge_worker import plugin_runs

    analysis_id = await _seed(sessions, store)
    monkeypatch.setattr(
        plugin_runs, "announce_run", AsyncMock(side_effect=RuntimeError("row locked"))
    )
    activities = PluginRunActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets())
    )

    launched = await activities.launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    assert launched.execution


class FakeGateway(GatewayRouteLifecycleStubs):
    """The gateway lifecycle as a plugin run uses it: entries, minted keys, revokes."""

    def __init__(self) -> None:
        """No entries and no keys yet."""
        self.registered: list[LoginModelRegistration] = []
        self.forgotten: list[str] = []
        self.prepared: list[GatewayRouteRequest] = []
        self.released: list[GatewayRoute] = []

    @property
    def gateway_id(self) -> str:
        """This fake gateway's identifier."""
        return "gateway-test"

    @property
    def gateway_ids(self) -> frozenset[str]:
        """Reachable gateway identifiers for this fake."""
        return frozenset({self.gateway_id})

    def secret_ref(self, job_id: UUID) -> str:
        """Where a run's key is kept, as the real lifecycle names it."""
        return f"gateway-secret:{job_id}"

    async def register_login_model(self, registration: LoginModelRegistration) -> None:
        """Record the login's entry."""
        self.registered.append(registration)

    async def forget_login_model(self, alias: str) -> None:
        """Record the entry removed."""
        self.forgotten.append(alias)

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Mint the run's key."""
        self.prepared.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            secret_ref=self.secret_ref(request.job_id),
            token_id=f"token-{request.job_id}",
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        """The run's key and the gateway's runtime address."""
        return GatewayRuntime(key="sk-run-key", base_url="https://gateway.example")

    async def release(self, route: GatewayRoute) -> None:
        """Record the revoke."""
        self.released.append(route)

    async def usage(self, route: GatewayRoute) -> GatewayUsage | None:
        """No usage in these tests."""
        return None


def _route_row(
    run_id: UUID,
    credential: UserCredential,
    gateway: FakeGateway,
    role: str = DEFAULT_ROLE,
) -> PluginRunGatewayRoute:
    """The route `freeze_gateway_route` writes for codex on an OpenAI key (*role*)."""
    route_id = role_route_id(run_id, role)
    return PluginRunGatewayRoute(
        run_id=run_id,
        role=role,
        route_id=route_id,
        gateway_id=gateway.gateway_id,
        key_alias=f"ge-job-{route_id}",
        model="openai/gpt-6-luna",
        cli_model="gpt-6-luna",
        protocol="openai_compatible",
        secret_ref=gateway.secret_ref(route_id),
        credential_id=credential.credential_id,
        credential_secret_ref=credential.secret_ref,
        provider=CredentialProvider.OPENAI,
        upstream_model="openai/gpt-6-luna",
        deployment_alias="ge-own-test-gpt-6-luna",
        input_cost_per_token=1e-6,
        output_cost_per_token=4e-6,
        request_cost=0.0,
        request_cost_known=True,
        catalog_observed_at=datetime.now(UTC),
    )


async def _route(  # noqa: ANN001
    sessions, analysis_id: UUID, gateway: FakeGateway, *, run_id: UUID | None = None
) -> None:
    """Freeze an own-key route on the run (or *run_id*, a conversation paid by the
    analysis's credential), as launch admission writes one; it replaces a seeded one."""
    run_id = run_id or analysis_id
    async with sessions() as session, session.begin():
        analysis = await session.get(Analysis, analysis_id)
        credential = await session.get(UserCredential, analysis.credential_id)
        await session.merge(_route_row(run_id, credential, gateway))


async def test_a_gateway_routed_launch_hands_the_cli_its_run_key_not_the_stored_key(
    sessions, store, tmp_path
) -> None:
    """The login's entry gets the stored key, the run's secret holds only the key the
    gateway minted for the CLI's model, and the order names the gateway's address."""
    analysis_id = await _seed(sessions, store)
    gateway, jobs, secrets = FakeGateway(), FakeJobs(), FakeSecrets()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    assert secrets.versions[f"ge-plugin-{analysis_id}"] == [b"sk-run-key"]
    ((registration,),) = [gateway.registered]
    assert (registration.alias, registration.api_key.get_secret_value()) == (
        "ge-own-test-gpt-6-luna",
        OPENAI_KEY,
    )
    ((request,),) = [gateway.prepared]
    assert (request.model, request.deployment_alias, request.user_id) == (
        "gpt-6-luna",
        "ge-own-test-gpt-6-luna",
        ADMIN,
    )
    ((env, _),) = jobs.runs
    order = PluginOrder.model_validate_json(env[ORDER_ENV])
    assert order.gateway_base_url == "https://gateway.example"
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.token_id == f"token-{analysis_id}"
    assert route.minted_at is not None


@pytest.mark.parametrize("legacy", [False, True])
async def test_a_routes_expired_price_is_priced_again_before_its_key_is_minted(
    sessions, store, tmp_path, monkeypatch, legacy
) -> None:
    """A run queued past the price's freshness gets a fresh price for the CLI's model
    before its key is minted, so no key bills a stale price."""
    from ge_api.services.jobs import OwnKeyPrice
    from ge_worker import plugin_runs as plugin_runs_module

    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        if legacy:
            route.request_cost_known = False
        else:
            route.catalog_observed_at = datetime.now(UTC) - timedelta(days=2)
    asked: list[str] = []

    async def price(session, catalogs, row, credential, *, model_id):  # noqa: ANN001, ANN202
        """Today's price for the model the key serves."""
        asked.append(model_id)
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=2e-6,
            output_cost_per_token=8e-6,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(
                provider_model_id=model_id,
                harbor_model_name=f"openai/{model_id}",
                display_name=model_id,
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000002"),
                    output_usd_per_token=Decimal("0.000008"),
                    request_usd=Decimal("0.01"),
                    observed_at=datetime.now(UTC),
                ),
            ),
        )

    monkeypatch.setattr(plugin_runs_module, "admit_own_key_price", price)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
        catalogs=object(),  # type: ignore[arg-type]
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    assert asked == ["gpt-6-luna"]
    ((registration,),) = [gateway.registered]
    assert registration.input_cost_per_token == 2e-6
    assert registration.input_cost_per_request == pytest.approx(0.01)
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.input_cost_per_token == 2e-6
    assert route.request_cost == pytest.approx(0.01)
    assert route.request_cost_known


async def test_a_null_request_cost_is_priced_again_before_its_key_is_minted(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A stored null request fee refreshes before the key is minted, even when
    the price is fresh and the key was not replaced."""
    from ge_api.services.jobs import OwnKeyPrice
    from ge_worker import plugin_runs as plugin_runs_module

    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        route.request_cost = None
    asked: list[str] = []

    async def price(session, catalogs, row, credential, *, model_id):  # noqa: ANN001, ANN202
        """Today's price for the model the key serves."""
        asked.append(model_id)
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=2e-6,
            output_cost_per_token=8e-6,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(
                provider_model_id=model_id,
                harbor_model_name=f"openai/{model_id}",
                display_name=model_id,
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000002"),
                    output_usd_per_token=Decimal("0.000008"),
                    request_usd=Decimal("0.01"),
                    observed_at=datetime.now(UTC),
                ),
            ),
        )

    monkeypatch.setattr(plugin_runs_module, "admit_own_key_price", price)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
        catalogs=object(),  # type: ignore[arg-type]
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    assert asked == ["gpt-6-luna"]
    ((registration,),) = [gateway.registered]
    assert registration.input_cost_per_token == 2e-6
    assert registration.input_cost_per_request == pytest.approx(0.01)
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.input_cost_per_token == 2e-6
    assert route.request_cost == pytest.approx(0.01)
    assert route.request_cost_known


async def test_a_zero_request_cost_is_not_priced_again_at_launch(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A stored zero stays fee-free: a fresh price and an unchanged key do not
    reprice it at launch."""
    from ge_api.services.jobs import OwnKeyPrice
    from ge_worker import plugin_runs as plugin_runs_module

    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        route.request_cost = 0.0
    asked: list[str] = []

    async def price(session, catalogs, row, credential, *, model_id):  # noqa: ANN001, ANN202
        """A price that would show up if the zero were repriced."""
        asked.append(model_id)
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=2e-6,
            output_cost_per_token=8e-6,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(
                provider_model_id=model_id,
                harbor_model_name=f"openai/{model_id}",
                display_name=model_id,
                price=ModelPrice(
                    input_usd_per_token=Decimal("0.000002"),
                    output_usd_per_token=Decimal("0.000008"),
                    request_usd=Decimal("0.01"),
                    observed_at=datetime.now(UTC),
                ),
            ),
        )

    monkeypatch.setattr(plugin_runs_module, "admit_own_key_price", price)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
        catalogs=object(),  # type: ignore[arg-type]
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    assert asked == []
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.request_cost == 0.0
    assert route.input_cost_per_token == 1e-6


async def test_a_key_replaced_since_pricing_is_priced_again_at_launch(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A conversation whose credential's key was replaced while its price is still
    fresh is admitted again on the new key, rather than refused on the old one."""
    from ge_api.services.jobs import OwnKeyPrice
    from ge_worker import plugin_runs as plugin_runs_module

    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        route.credential_secret_ref = "local:replaced-key-version"
    asked: list[str] = []

    async def price(session, catalogs, row, credential, *, model_id):  # noqa: ANN001, ANN202
        """A fresh price on the credential's current key."""
        asked.append(model_id)
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=1e-6,
            output_cost_per_token=4e-6,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(
                provider_model_id=model_id,
                harbor_model_name=f"openai/{model_id}",
                display_name=model_id,
            ),
        )

    monkeypatch.setattr(plugin_runs_module, "admit_own_key_price", price)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
        catalogs=object(),  # type: ignore[arg-type]
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    assert asked == ["gpt-6-luna"]
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        credential = await session.get(UserCredential, route.credential_id)
    assert route.credential_secret_ref == credential.secret_ref


async def test_a_route_frozen_before_a_gateway_cutover_mints_on_the_new_gateway(
    sessions, store, tmp_path
) -> None:
    """A route with no live key that names a since-retired gateway moves to this one
    at activation, so a conversation outlives a cutover."""
    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        route.gateway_id = "https://retired-gateway.example"
        route.secret_ref = f"retired-secret:{analysis_id}"
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert (route.gateway_id, route.secret_ref) == (
        gateway.gateway_id,
        gateway.secret_ref(analysis_id),
    )


async def test_a_lapsed_key_on_a_retired_gateway_does_not_hold_the_route(
    sessions, store, tmp_path
) -> None:
    """A key past its lifetime whose revoke never reached the retired gateway is no
    longer live, so the route still moves to this gateway."""
    from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS

    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        route.gateway_id = "https://retired-gateway.example"
        route.secret_ref = f"retired-secret:{analysis_id}"
        route.minted_at = datetime.now(UTC) - timedelta(days=VIRTUAL_KEY_DAYS + 1)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps).launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route.gateway_id == gateway.gateway_id and len(gateway.prepared) == 1


async def test_a_sign_in_runs_order_leaves_the_gateway_field_out(
    sessions, store, tmp_path
) -> None:
    """A sign-in run has no gateway route and sends no `gateway_base_url`, so a job
    image older than that field, which forbids unknown fields, still reads it."""
    analysis_id = await _seed(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    jobs = FakeJobs()

    await PluginRunActivities(
        _deps(sessions, store, tmp_path, jobs, FakeSecrets())
    ).launch(str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs")

    ((env, _),) = jobs.runs
    assert "gateway_base_url" not in json.loads(env[ORDER_ENV])


async def test_an_api_key_run_with_no_route_never_reaches_the_runs_secret(
    sessions, store, tmp_path
) -> None:
    """A queued API-key run with no route (queued before routes were required) is
    refused: no secret, no execution."""
    analysis_id = await _seed(sessions, store, routed=False)
    jobs, secrets = FakeJobs(), FakeSecrets()

    with pytest.raises(PluginRunUnavailable, match="only through the gateway"):
        await PluginRunActivities(
            _deps(sessions, store, tmp_path, jobs, secrets)
        ).launch(str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs")

    assert (secrets.versions, jobs.runs) == ({}, [])


async def test_a_gateway_route_never_mints_a_key_with_user_funded_routing_off(
    sessions, store, tmp_path
) -> None:
    """The operator's switch for user-funded routing stops a queued run at launch, as
    it stops a queued job."""
    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=False,
    )

    with pytest.raises(PluginRunUnavailable, match="not enabled"):
        await PluginRunActivities(deps).launch(
            str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
        )
    assert gateway.prepared == []


async def test_a_key_whose_runtime_cannot_be_read_is_revoked_at_once(
    sessions, store, tmp_path
) -> None:
    """A launch that mints a key and then fails reading it back revokes that key, since
    the rolled-back route still reads as released and no finish would revoke it."""

    class Unreadable(FakeGateway):
        """A gateway whose minted key cannot be read back."""

        async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
            """Fail the read."""
            raise OSError("secret store unavailable")

    analysis_id = await _seed(sessions, store)
    gateway = Unreadable()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    with pytest.raises(OSError, match="secret store unavailable"):
        await PluginRunActivities(deps).launch(
            str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
        )

    ((released,),) = [gateway.released]
    assert released.token_id == f"token-{analysis_id}"


async def test_a_finish_revokes_a_gateway_routed_runs_key_once(
    sessions, store, tmp_path
) -> None:
    """Filing the run revokes its gateway key and marks the route released, so a
    retried finish revokes nothing twice."""
    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = PluginRunActivities(deps)

    for _ in range(2):
        await activities.finish(
            str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
        )

    ((released,),) = [gateway.released]
    assert released.key_alias == f"ge-job-{analysis_id}"
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.released_at is not None


async def _launched_run_on_a_login(sessions, store, tmp_path, gateway, *, revoked):  # noqa: ANN001, ANN202
    """A routed run that has launched, with its login revoked while it ran when
    *revoked*: its activities and its id."""
    analysis_id = await _seed(sessions, store)
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = PluginRunActivities(deps)
    await activities.launch(
        str(analysis_id), "cas:sha256:" + "b" * 64 + "/analyze-runs"
    )
    if revoked:
        async with sessions() as session, session.begin():
            analysis = await session.get(Analysis, analysis_id)
            credential = await session.get(UserCredential, analysis.credential_id)
            credential.revoked_at = datetime.now(UTC)
    return activities, analysis_id


async def test_a_finish_asks_for_the_cleanup_that_removes_a_revoked_logins_entry(
    sessions, store, tmp_path, cleanup_asks
) -> None:
    """A run's release deletes no entry and asks for a cleanup; the pass's sweep then
    removes the entry of a login revoked while the run ran."""
    from ge_api.db.background import drain_beside
    from ge_api.services.gateway_login_models import sweep_stale_login_models

    gateway = FakeGateway()
    activities, analysis_id = await _launched_run_on_a_login(
        sessions, store, tmp_path, gateway, revoked=True
    )
    cleanup_asks.clear()

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )
    await drain_beside()
    assert (cleanup_asks, gateway.forgotten) == ([1], [])
    async with sessions() as session, session.begin():
        removed = await sweep_stale_login_models(session, gateway)

    assert (removed, gateway.forgotten) == (1, ["ge-own-test-gpt-6-luna"])
    async with sessions() as session:
        entry = await session.get(GatewayLoginModel, "ge-own-test-gpt-6-luna")
    assert entry is not None and entry.removed_at is not None


async def test_a_finish_keeps_the_entry_of_a_login_that_is_still_valid(
    sessions, store, tmp_path
) -> None:
    """A login's next run reuses its entry, so a release leaves a valid one's alone."""
    gateway = FakeGateway()
    activities, analysis_id = await _launched_run_on_a_login(
        sessions, store, tmp_path, gateway, revoked=False
    )

    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )

    assert len(gateway.released) == 1 and gateway.forgotten == []
    async with sessions() as session:
        entry = await session.get(GatewayLoginModel, "ge-own-test-gpt-6-luna")
    assert entry is not None and entry.removed_at is None


async def test_a_failed_revoke_leaves_the_route_ended_for_the_reconcile(
    sessions, store, tmp_path
) -> None:
    """A gateway that cannot revoke at finish never fails the filed run; the route is
    marked ended and unreleased, which is what the worker's reconcile retries."""

    class Unreachable(FakeGateway):
        """A gateway whose revoke fails."""

        async def release(self, route: GatewayRoute) -> None:
            """Fail the revoke."""
            raise OSError("gateway unavailable")

    analysis_id = await _seed(sessions, store)
    gateway = Unreachable()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None
    assert route.ended_at is not None and route.released_at is None


# Review (module size): the release tests below share this module's `_seed`, `_route`
# and `FakeGateway` and extend the `finish` tests above them; no rule caps a test
# module's size, and a split would only move those imports.
async def test_a_refused_revoke_makes_the_release_step_raise_until_the_gateway_answers(
    sessions, store, tmp_path
) -> None:
    """The step after finish raises while the key is live, so Temporal retries it alone;
    once the gateway answers it revokes the key once and passes."""

    class Flaky(FakeGateway):
        """A gateway that refuses revokes until told otherwise."""

        refuse = True

        async def release(self, route: GatewayRoute) -> None:
            """Refuse while `refuse` holds."""
            if self.refuse:
                raise OSError("gateway unavailable")
            await super().release(route)

    analysis_id = await _seed(sessions, store)
    gateway = Flaky()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = PluginRunActivities(deps)
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )

    with pytest.raises(RuntimeError, match="not revoked"):
        await activities.release_gateway(str(analysis_id))
    gateway.refuse = False
    await activities.release_gateway(str(analysis_id))
    await activities.release_gateway(str(analysis_id))

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.released_at is not None
    assert len(gateway.released) == 1


async def test_a_refused_release_keeps_the_time_the_route_first_ended(
    sessions, store, tmp_path
) -> None:
    """Each retry of a refused release leaves `ended_at` where finish put it, so the
    route's age is the outage's length."""

    class Unreachable(FakeGateway):
        """A gateway whose revoke always fails."""

        async def release(self, route: GatewayRoute) -> None:
            """Fail the revoke."""
            raise OSError("gateway unavailable")

    analysis_id = await _seed(sessions, store)
    gateway = Unreachable()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = PluginRunActivities(deps)
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )
    first_ended = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        assert route is not None
        route.ended_at = first_ended
        await session.commit()

    for _ in range(2):
        with pytest.raises(RuntimeError, match="not revoked"):
            await activities.release_gateway(str(analysis_id))

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.released_at is None
    assert route.ended_at == first_ended


@pytest.mark.parametrize(
    ("lost", "errors"),
    [(None, [0, 0, 0, 0, 0, 1, 1, 1]), (6, [0, 0, 0, 0, 0, 1, 1])],
)
async def test_a_key_live_at_the_release_steps_ceiling_logs_one_error(
    sessions, store, tmp_path, caplog, lost, errors
) -> None:
    """The sixth try (after waits of 2, 4, 8, 16 and 32 s) logs the one ERROR for a key
    the gateway keeps refusing; if that try is lost unlogged, the next one does."""
    import logging

    from retrying_activity import RetryingActivity

    class Unreachable(FakeGateway):
        """A gateway whose revoke always fails."""

        async def release(self, route: GatewayRoute) -> None:
            """Fail the revoke."""
            raise OSError("gateway unavailable")

    analysis_id = await _seed(sessions, store)
    gateway = Unreachable()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = PluginRunActivities(deps)
    await activities.finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )
    retries, errors_after = RetryingActivity(), []
    caplog.clear()
    for attempt in (n for n in range(1, 9) if n != lost):
        with pytest.raises(RuntimeError, match="not revoked"):
            await retries.attempt(attempt, activities.release_gateway, str(analysis_id))
        errors_after.append(sum(r.levelno == logging.ERROR for r in caplog.records))

    assert errors_after == errors
    error = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert "requires operator attention" in error.getMessage()
    assert str(analysis_id) in error.getMessage()


async def test_the_release_step_leaves_another_stacks_run_alone(
    sessions, store, tmp_path
) -> None:
    """A run another stack owns keeps its route: this stack neither revokes its key nor
    raises over it."""
    _, theirs = await _two_stacks(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, theirs, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps, deployment="local-djb").release_gateway(str(theirs))

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (theirs, DEFAULT_ROLE))
    assert gateway.released == []
    assert route is not None and route.ended_at is None


@pytest.mark.parametrize(("owner", "revoked"), [("prod", False), ("local-djb", True)])
async def test_the_release_step_follows_a_deleted_runs_record_to_its_stack(
    sessions, store, tmp_path, owner, revoked
) -> None:
    """A run deleted while its key is live is owned by the stack its deleted-run record
    names: another stack's keeps the key, this stack's revokes it."""
    run_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, run_id, gateway)
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (run_id, DEFAULT_ROLE))
        route.minted_at = datetime.now(UTC)
        row = await session.get(Analysis, run_id)
        session.add(
            DeletedAnalysisRun(
                analysis_id=run_id,
                deleted_by=LAUNCHER,
                deployment=owner,
                status="cancelled",
            )
        )
        await session.delete(row)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps, deployment="local-djb").release_gateway(str(run_id))

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (run_id, DEFAULT_ROLE))
    assert route is not None
    assert (len(gateway.released), route.released_at is not None) == (
        (1, True) if revoked else (0, False)
    )


async def test_the_release_step_passes_for_a_run_that_minted_no_key_when_no_gateway(
    sessions, store, tmp_path
) -> None:
    """A run that ended before its launch minted nothing, so a worker with no gateway
    has no key to revoke and the step ends instead of retrying for ever."""
    analysis_id = await _seed(sessions, store)
    await _route(sessions, analysis_id, FakeGateway())
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()), gateway=None
    )

    await PluginRunActivities(deps).release_gateway(str(analysis_id))

    async with sessions() as session:
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
    assert route is not None and route.ended_at is not None and route.minted_at is None


async def test_the_release_step_raises_for_a_minted_key_when_no_gateway_can_revoke(
    sessions, store, tmp_path
) -> None:
    """A key that was minted stays live while the worker has no gateway, so the step
    says so on every retry."""
    analysis_id = await _seed(sessions, store)
    await _route(sessions, analysis_id, FakeGateway())
    async with sessions() as session, session.begin():
        route = await session.get(PluginRunGatewayRoute, (analysis_id, DEFAULT_ROLE))
        route.minted_at = datetime.now(UTC)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()), gateway=None
    )

    with pytest.raises(RuntimeError, match="not revoked"):
        await PluginRunActivities(deps).release_gateway(str(analysis_id))


async def test_a_stopped_runs_key_is_revoked_even_when_filing_fails(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """Once the execution has stopped its key is revoked, so a rotation or filing
    failure that retries finish never keeps the key alive meanwhile."""
    from ge_worker import plugin_runs as plugin_runs_module

    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    async def unavailable(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        """Secret Manager down while filing."""
        raise OSError("secret manager unavailable")

    monkeypatch.setattr(plugin_runs_module, "read_plugin_result", unavailable)

    with pytest.raises(OSError, match="secret manager unavailable"):
        await PluginRunActivities(deps).finish(
            str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
        )

    ((released,),) = [gateway.released]
    assert released.key_alias == f"ge-job-{analysis_id}"


async def test_a_run_deleted_while_it_executes_still_has_its_gateway_key_revoked(
    sessions, store, tmp_path
) -> None:
    """Deleting the analysis leaves its route, so the finish that drops the deleted
    run's files still revokes the key the run held."""
    analysis_id = await _seed(sessions, store)
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway)
    async with sessions() as session, session.begin():
        await session.execute(
            sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
        )
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )

    await PluginRunActivities(deps).finish(
        str(analysis_id), Seen(state=ExecutionState.FAILED, message="exit 1")
    )

    ((released,),) = [gateway.released]
    assert released.key_alias == f"ge-job-{analysis_id}"
