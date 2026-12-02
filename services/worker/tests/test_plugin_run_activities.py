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




def edited_auth(refresh_token: str) -> str:
    """A sign-in for another account: the secret an edit stores in its place."""
    auth = json.loads(_codex_auth(refresh_token))
    auth["tokens"]["account_id"] = "acct-2"
    return json.dumps(auth)
























async def test_no_plugin_job_configured_fails_the_run_saying_so() -> None:
    """A deployment that names no plugin job refuses to launch with the setting."""
    from ge_worker.plugin_runs import PluginRunUnavailable

    with pytest.raises(PluginRunUnavailable, match="GE_WORKER_PLUGIN_RUN_PROJECT"):
        await PluginRunActivities(None).launch("a1", "cas:x/y")


def test_launched_round_trips_as_the_workflow_carries_it() -> None:
    """The launch's record crosses Temporal as JSON and back unchanged."""
    launched = Launched(execution=EXECUTION, secret_version="v", secret_ref="r")

    assert Launched.model_validate_json(launched.model_dump_json()) == launched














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
























