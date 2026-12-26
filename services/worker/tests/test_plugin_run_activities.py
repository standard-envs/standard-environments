"""`PluginRunActivities` over the test database: a launch hands the job only an order
and a per-run secret, a cancel stops the execution, and a finish files the run, hands a
refreshed sign-in back, and deletes the secret whatever happened."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from gateway_route_stubs import GatewayRouteLifecycleStubs
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.activity import ActivityCancellationDetails
from temporalio.exceptions import ApplicationError
from test_cli_model_listing import SALT, _access_expiry

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    ComputeUsageAttempt,
    PluginRunGatewayRoute,
    PluginSettings,
    User,
    UserCredential,
)
from ge_api.services.credentials import (
    register_credential,
)
from ge_core.adapters.cloud_run_jobs import (
    CloudRunJobError,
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
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
    LoginModelRegistration,
)
from ge_core.ports.secrets import SecretNotFound
from ge_core.run_plugins import DEFAULT_ROLE, plugin, role_route_id
from ge_core.storage_stream import CorruptObject
from ge_worker import plugin_runs
from ge_worker.metering import plugin_run_attempt_key
from ge_worker.plugin_runs import (
    STARTED_CANCELLED,
    STARTED_FAILURE,
    Launched,
    PluginRunActivities,
    PluginRunDeps,
    PluginRunUnavailable,
    Seen,
)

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
        self.organizations: list[str | None] = []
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
        organization_id: str | None = None,
    ) -> str:
        """Record the launch, its lane, user, and organization, then start one run."""
        await record(self.shape)
        self.runs.append((env, timeout_seconds))
        self.lanes.append(lane)
        self.users.append(user_id)
        self.organizations.append(organization_id)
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


class LeakedJobs:
    """A lane holding one execution whose launch response was lost (STA-456): only
    its own attempt key finds it, and it runs until cancelled."""

    def __init__(self, key: str, name: str) -> None:
        """Execution *name*, launched under attempt *key*, still running."""
        self.key, self.name = key, name
        self.asked: list[str] = []
        self.cancelled: list[str] = []

    async def launched(self, attempt_key: str) -> str | None:
        """The execution for its own key; nothing for any other."""
        self.asked.append(attempt_key)
        return self.name if attempt_key == self.key else None

    async def cancel(self, name: str) -> None:
        """Record the cancel."""
        self.cancelled.append(name)

    async def get(self, name: str) -> ExecutionView | None:
        """Cancelled once cancelled, running until then."""
        stopped = name in self.cancelled
        state = ExecutionState.CANCELLED if stopped else ExecutionState.RUNNING
        return ExecutionView(name, state)


class RefusingJobs:
    """A lane that refuses the lost-launch lookup, as a 403 on its listing would."""

    def __init__(self) -> None:
        """No lookup asked and nothing cancelled yet."""
        self.asked: list[str] = []
        self.cancelled: list[str] = []

    async def launched(self, attempt_key: str) -> str | None:
        """Refuse the lookup for any key."""
        self.asked.append(attempt_key)
        raise CloudRunJobError("Cloud Run 403: permission denied")

    async def cancel(self, name: str) -> None:
        """Record the cancel."""
        self.cancelled.append(name)

    async def get(self, name: str) -> ExecutionView | None:
        """No execution to read."""
        return None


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
def store(tmp_path) -> LocalFileSecretStore:
    """A file secret store under the test directory."""
    return LocalFileSecretStore(tmp_path / "vault")


def _producer() -> str:
    """The producer the shipped run-analysis plugin stamps, as a launch writes it."""
    from ge_core.run_plugins import plugins_root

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


async def test_round_staging_keeps_private_previous_recommendations_private(
    store, tmp_path, monkeypatch
) -> None:
    """The round-specific publication guard cannot widen inherited private context."""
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


async def test_source_staging_propagates_owner_only_to_dependent_comparisons(
    store, tmp_path, monkeypatch
) -> None:
    """When staging flips a source run owner_only, queued dependent comparisons flip
    in the same transaction so neither analyses nor plugin_history_runs drifts."""
    source_id = uuid4()
    row = SimpleNamespace(
        analysis_id=source_id,
        status=AnalysisStatus.QUEUED,
        target_kind=AnalysisTarget.RUN_GROUP,
        producer=_producer(),
        round_id=None,
        submitted_by=LAUNCHER,
        owner_only=False,
        public_inputs=True,
        deployment=None,
        execution=None,
    )
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.get = AsyncMock(return_value=row)
    session.execute = AsyncMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(plugin_runs, "queued_run_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin_runs, "staging_target", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        plugin_runs, "stage_plugin_run", AsyncMock(return_value=("cas:skill", {}))
    )
    monkeypatch.setattr(plugin_runs, "owner_only_inputs", AsyncMock(return_value=True))
    deps = _deps(lambda: session, store, tmp_path, FakeJobs(), FakeSecrets())

    assert await PluginRunActivities(deps).stage(str(source_id)) == "cas:skill"
    assert row.owner_only is True
    assert session.execute.await_count == 1
    sql = str(session.execute.await_args.args[0])
    assert "UPDATE analyses SET owner_only=" in sql
    assert "analysis_sources" in sql
    assert "source_analysis_id" in sql
    assert "analyses.owner_only IS false" in sql


async def test_comparison_staging_inherits_owner_only_from_private_source(
    store, tmp_path, monkeypatch
) -> None:
    """A comparison launched while a source was flipping picks up owner_only when it
    stages, even though comparison_inputs records no /jobs routes."""
    comparison_id, src_a, src_b = uuid4(), uuid4(), uuid4()
    row = SimpleNamespace(
        analysis_id=comparison_id,
        status=AnalysisStatus.QUEUED,
        target_kind=AnalysisTarget.COMPARISON,
        producer=_producer(),
        round_id=None,
        submitted_by=LAUNCHER,
        owner_only=False,
        public_inputs=False,
        deployment=None,
        execution=None,
    )
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.get = AsyncMock(return_value=row)
    session.scalars = AsyncMock(
        return_value=[
            SimpleNamespace(status=AnalysisStatus.READY),
            SimpleNamespace(status=AnalysisStatus.READY),
        ]
    )
    session.scalar = AsyncMock(return_value=True)
    session.execute = AsyncMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(plugin_runs, "queued_run_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(
        plugin_runs,
        "staging_target",
        AsyncMock(
            return_value=SimpleNamespace(
                spec=SimpleNamespace(analysis_ids=(src_a, src_b))
            )
        ),
    )
    monkeypatch.setattr(
        plugin_runs, "stage_plugin_run", AsyncMock(return_value=("cas:skill", {}))
    )
    monkeypatch.setattr(plugin_runs, "owner_only_inputs", AsyncMock(return_value=False))
    deps = _deps(lambda: session, store, tmp_path, FakeJobs(), FakeSecrets())

    assert await PluginRunActivities(deps).stage(str(comparison_id)) == "cas:skill"
    assert row.owner_only is True
    assert session.scalar.await_count == 1
    sql = str(session.scalar.await_args.args[0])
    assert "analysis_sources" in sql
    assert "analyses.owner_only" in sql
    assert "analyses.target_kind" in sql
    assert "analyses.skill_overlay_id IS NOT NULL" in sql
    assert session.execute.await_count == 0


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


ANALYSIS_ID = "00000000-0000-0000-0000-0000000004a6"
BATCH_JOB = "ge-plugin-batch-0a6c3d2e"


@pytest.mark.parametrize(
    ("key", "execution"),
    [
        (plugin_run_attempt_key(ANALYSIS_ID), EXECUTION),
        (BATCH_JOB, f"projects/p/locations/us-east1/jobs/{BATCH_JOB}"),
    ],
    ids=["cloud-run", "batch"],
)
async def test_finish_without_a_handle_stops_the_launch_its_attempt_marks(
    key: str, execution: str
) -> None:
    """STA-456: a worker that died after the launch left no handle on the run; finish
    finds the execution by its open attempt on either lane, stops it, and closes it."""
    started = datetime(2026, 12, 5, 16, 0, tzinfo=UTC)
    attempt = ComputeUsageAttempt(
        attempt_key=key,
        subject_kind="analysis",
        subject_id=ANALYSIS_ID,
        started_at=started,
    )
    jobs = LeakedJobs(key, execution)
    session = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session: the run row has no handle and is gone."""
        yield session

    session.begin = MagicMock(side_effect=lambda: sessions())
    session.scalar.return_value = None
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[attempt]))
    deps = SimpleNamespace(
        sessions=sessions,
        jobs=jobs,
        named=SimpleNamespace(delete_prefix=AsyncMock()),
        secrets=AsyncMock(),
    )
    with (
        patch.object(plugin_runs, "release_gateway", AsyncMock()),
        patch.object(plugin_runs, "read_plugin_result", AsyncMock(return_value=None)),
        patch.object(plugin_runs, "close_cloud_run", AsyncMock()) as close,
    ):
        await PluginRunActivities(deps, deployment="dev").finish(  # type: ignore[arg-type]
            ANALYSIS_ID, Seen(state=ExecutionState.FAILED, message="launch lost")
        )

    assert jobs.cancelled == [execution]
    close.assert_awaited_once()
    assert close.await_args.args[2:] == (key, execution)
    assert jobs.asked[:1] == [key]


async def test_a_refused_lookup_still_closes_the_attempt_and_deletes_the_secret() -> (
    None
):
    """STA-456 review: a lane refusing the lost-launch lookup leaves nothing to stop;
    finish still closes the attempt with no handle, deletes the run's files and key."""
    key = plugin_run_attempt_key(ANALYSIS_ID)
    attempt = ComputeUsageAttempt(
        attempt_key=key,
        subject_kind="analysis",
        subject_id=ANALYSIS_ID,
        started_at=datetime(2026, 12, 5, 16, 0, tzinfo=UTC),
    )
    jobs = RefusingJobs()
    session = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session: the run row has no handle and is gone."""
        yield session

    session.begin = MagicMock(side_effect=lambda: sessions())
    session.scalar.return_value = None
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[attempt]))
    deps = SimpleNamespace(
        sessions=sessions,
        jobs=jobs,
        named=SimpleNamespace(delete_prefix=AsyncMock()),
        secrets=AsyncMock(),
    )
    with (
        patch.object(plugin_runs, "release_gateway", AsyncMock()),
        patch.object(plugin_runs, "read_plugin_result", AsyncMock(return_value=None)),
        patch.object(plugin_runs, "close_cloud_run", AsyncMock()) as close,
    ):
        await PluginRunActivities(deps, deployment="dev").finish(  # type: ignore[arg-type]
            ANALYSIS_ID, Seen(state=ExecutionState.FAILED, message="launch lost")
        )

    assert jobs.asked == [key]
    assert jobs.cancelled == []
    close.assert_awaited_once()
    assert close.await_args.args[3] == ""
    deps.named.delete_prefix.assert_awaited_once()
    deps.secrets.delete_secret.assert_awaited_once_with(
        f"{plugin_runs.SECRET_PREFIX}{ANALYSIS_ID}"
    )


@dataclass(frozen=True)
class _Role:
    """The fields of an activated role `launch` reads after its first transaction."""

    role: str
    credential_id: UUID
    secret_ref: str
    pick: object
    model: str
    credential: object
    base_url: str | None
    run: object = None
    provider: object = None
    kind: object = None
    runtime: object = None
    proxy: object = None


#: A cancel during launch, as the SDK reports it, and what the launch must raise.
LAUNCH_CANCELS = pytest.mark.parametrize(
    ("details", "failure_type", "message"),
    [
        (ActivityCancellationDetails(cancel_requested=True), STARTED_CANCELLED, ""),
        (
            ActivityCancellationDetails(worker_shutdown=True),
            STARTED_FAILURE,
            "launch cancelled (worker shutdown)",
        ),
        (None, STARTED_FAILURE, "launch cancelled (no reason given)"),
    ],
    ids=["requested", "drain", "no-details"],
)


async def _launch_stopped_after_run(
    details: ActivityCancellationDetails | None,
    write: BaseException | None = None,
    stop: BaseException | None = None,
    store: MagicMock | None = None,
    secrets: MagicMock | None = None,
) -> ApplicationError:
    """What a plugin run's launch raises when the handle write after `:run` raises
    *write* (a cancel with *details* by default) and the stop raises *stop*."""
    analysis = SimpleNamespace(
        analysis_id=uuid4(),
        submitted_by=LAUNCHER,
        organization_id=None,
        producer="run-analysis@1.0.0",
        target_kind="job",
        agent="codex",
        status=AnalysisStatus.QUEUED,
        deployment="dev",
        execution=None,
    )
    found = SimpleNamespace(
        name="run-analysis",
        version="1.0.0",
        role_names=(DEFAULT_ROLE,),
        manifest=SimpleNamespace(step=None, lane="cloud-run", resources=None),
    )
    role = _Role(
        DEFAULT_ROLE, uuid4(), "sec-ref", SimpleNamespace(agent="codex", effort=None),
        "gpt-6", None, None,
    )  # fmt: skip
    session = MagicMock()
    session.get = AsyncMock(side_effect=[analysis, write or asyncio.CancelledError()])

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session; the handle write after `:run` raises."""
        yield session

    session.begin = MagicMock(side_effect=lambda: sessions())
    jobs = MagicMock(
        run=AsyncMock(return_value=EXECUTION), cancel=AsyncMock(side_effect=stop)
    )
    deps = SimpleNamespace(
        sessions=sessions,
        jobs=jobs,
        store=store or MagicMock(get=AsyncMock(return_value="{}")),
        secrets=secrets or MagicMock(ensure_secret=AsyncMock(return_value="v1")),
        job_account=JOB_ACCOUNT,
        secret_project="p",
        cas_bucket="cas",
        cas_project="p",
    )
    with (
        patch.object(plugin_runs, "_refresh_sign_ins", AsyncMock(return_value=set())),
        patch.object(plugin_runs, "_plugin", return_value=found),
        patch.object(plugin_runs, "queued_run_refusal", AsyncMock(return_value=None)),
        patch.object(
            plugin_runs, "analysis_picks", AsyncMock(return_value={DEFAULT_ROLE: None})
        ),
        patch.object(plugin_runs, "_checked_role", AsyncMock()),
        patch.object(plugin_runs, "_unrotated", return_value=False),
        patch.object(plugin_runs, "_activate_role", AsyncMock(return_value=role)),
        patch.object(plugin_runs, "_job_ids", AsyncMock(return_value=[])),
        patch.object(plugin_runs, "_target_ids", return_value=[]),
        patch.object(plugin_runs, "execution_timeout", return_value=600),
        patch.object(
            plugin_runs, "claim_credential_use", AsyncMock(return_value="sec-ref")
        ),
        patch.object(plugin_runs, "agent_secret", side_effect=lambda *args: args[-1]),
        patch.object(plugin_runs, "PluginOrder", MagicMock()),
        patch.object(plugin_runs, "_unset_fields", return_value=set()),
        patch.object(plugin_runs, "cloud_run_recorder"),
        patch("temporalio.activity.cancellation_details", return_value=details),
        pytest.raises(ApplicationError) as caught,
    ):
        await PluginRunActivities(deps, deployment="dev").launch(  # type: ignore[arg-type]
            str(analysis.analysis_id), "sha256:" + "a" * 64
        )

    jobs.cancel.assert_awaited_once_with(EXECUTION)
    return caught.value


async def test_a_run_launches_on_what_replaced_the_sign_in_it_claimed() -> None:
    """A sign-in replaced between the claim and the vault read is claimed again, and
    the launch records the new ref, which a refreshed sign-in is handed back to."""
    store = MagicMock(get=AsyncMock(side_effect=[SecretNotFound("sec-ref"), "new"]))
    secrets = MagicMock(ensure_secret=AsyncMock(return_value="v1"))
    with patch(
        "ge_api.services.credentials.claim_credential_use",
        AsyncMock(return_value="new-ref"),
    ):
        raised = await _launch_stopped_after_run(None, store=store, secrets=secrets)

    assert [call.args for call in store.get.await_args_list] == [
        ("sec-ref",),
        ("new-ref",),
    ]
    assert secrets.ensure_secret.await_args.args[1] == b"new"
    assert Launched.model_validate(raised.details[0]).secret_ref == "new-ref"


@LAUNCH_CANCELS
async def test_a_cancel_after_the_run_starts_is_a_user_cancel_only_when_asked(
    details, failure_type, message
) -> None:
    """STA-457: a cancel while the handle is saved stops the execution; only one the
    workflow asked for files as a user cancel, and a drain fails the run saying why."""
    raised = await _launch_stopped_after_run(details)

    assert (raised.type, raised.message) == (failure_type, message)
    assert raised.non_retryable
    assert Launched.model_validate(raised.details[0]).execution == EXECUTION


@pytest.mark.parametrize(
    ("details", "failure_type", "reason"),
    [
        (ActivityCancellationDetails(cancel_requested=True), STARTED_CANCELLED, ""),
        (
            ActivityCancellationDetails(worker_shutdown=True),
            STARTED_FAILURE,
            "launch cancelled (worker shutdown)",
        ),
    ],
    ids=["requested", "drain"],
)
async def test_a_cancel_raised_by_the_stop_is_a_user_cancel_only_if_asked(
    details, failure_type, reason
) -> None:
    """STA-457 review: a cancel the stop raises after a failed handle write files as a
    user cancel only if the workflow asked for it; a drain fails the run saying why."""
    raised = await _launch_stopped_after_run(
        details, ConnectionError("database down"), asyncio.CancelledError()
    )

    assert (raised.type, raised.message) == (
        failure_type,
        f"database down; cancellation failed: {reason}",
    )
    assert Launched.model_validate(raised.details[0]).execution == EXECUTION


async def test_publish_rotation_handles_google_secret_client_not_found() -> None:
    """`_publish_rotation` treats `GoogleSecretClient`'s missing-version error as
    `NotFound` so an already-deleted secret never escapes before filing results."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from google.api_core.exceptions import NotFound

    from ge_core.gcp_batch.client import GoogleSecretClient, SecretVersionMissing
    from ge_worker import plugin_runs

    assert issubclass(SecretVersionMissing, NotFound)
    adapter = GoogleSecretClient.__new__(GoogleSecretClient)
    adapter._client = Mock(access_secret_version=Mock(side_effect=NotFound("missing")))
    deps = SimpleNamespace(secrets=adapter)
    launched = SimpleNamespace(secret_version="projects/p/secrets/s/versions/1")

    await plugin_runs._publish_rotation(deps, "analysis-1", launched)  # type: ignore[arg-type]
