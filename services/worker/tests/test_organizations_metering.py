"""Unit tests for `organization_id` across worker metering and allocation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose, JobSubmission
from ge_core.adapters.cloud_run_jobs import JobShape
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import PLATFORM_COMPUTE_ACCOUNT, UsageSource
from ge_core.ports.runner import LaunchRecord, RunHandle, RunStatus
from ge_worker.metering import (
    JobUsageMeter,
    Launch,
    cloud_run_recorder,
    record_close,
    record_launch,
)
from ge_worker.usage_allocate import _Attempt
from ge_worker.usage_backfill import backfill_analyses, backfill_jobs

ORG_UUID = UUID("2a4e8c10-9b3d-4f6a-81c2-7d5e9f0a1b2c")
ORG = str(ORG_UUID)
NOW = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)


class _SessionCtx:
    """Async context manager wrapping a mock session for sessionmaker stubs."""

    def __init__(self, session: MagicMock) -> None:
        """Store the mock session returned on enter."""
        self._session = session

    async def __aenter__(self) -> MagicMock:
        """Return the mock session."""
        return self._session

    async def __aexit__(self, *args: object) -> None:
        """Exit cleanly without suppressing errors."""
        del args


class _FakeMeterSession:
    """In-memory async session stub capturing executed SQLAlchemy statements."""

    def __init__(
        self,
        *,
        attempt: ComputeUsageAttempt | None = None,
        closed_id: UUID | None = None,
    ) -> None:
        """Initialize optional attempt lookup and close returning id."""
        self.attempt = attempt
        self.closed_id = closed_id
        self.executed: list[object] = []

    async def scalar(self, stmt: object) -> object:
        """Return existing attempt on select, or closed_id on close insert."""
        sql = str(stmt)
        if "INSERT INTO compute_usage_closes" in sql:
            return self.closed_id
        if "FROM compute_usage_attempts" in sql:
            return self.attempt
        return None

    async def scalars(self, stmt: object) -> list[object]:
        """Return an empty list for price/closed-month queries."""
        del stmt
        return []

    async def execute(self, stmt: object) -> MagicMock:
        """Record the executed SQLAlchemy statement."""
        self.executed.append(stmt)
        return MagicMock()


def _attempt_row(
    *, user_id: str | None = "alice", organization_id: str | None = ORG
) -> ComputeUsageAttempt:
    """Build an unsaved `ComputeUsageAttempt` ORM row for unit tests."""
    return ComputeUsageAttempt(
        attempt_id=uuid4(),
        attempt_key="ge-job-agent",
        source=UsageSource.LIVE,
        user_id=user_id,
        organization_id=organization_id,
        feature="harbor_run",
        lane="gcpbatch",
        subject_kind="job",
        subject_id=str(uuid4()),
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        cost_micros_per_second=Decimal("10000"),
        charge_micros_per_second=Decimal("20000"),
        started_at=NOW,
    )


async def test_record_launch_persists_organization_id() -> None:
    """`record_launch` writes `organization_id` on `compute_usage_attempts` inserts."""
    session = _FakeMeterSession()
    await record_launch(
        session,  # type: ignore[arg-type]
        Launch(
            attempt_key="ge-job-agent",
            user_id="alice",
            organization_id=ORG,
            feature="harbor_run",
            lane="gcpbatch",
            subject_kind="job",
            subject_id=str(uuid4()),
            machine_type="n2-standard-4",
            region="us-east1",
            provisioning_model="STANDARD",
            started_at=NOW,
        ),
    )

    assert len(session.executed) == 1
    compiled = session.executed[0].compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    assert compiled.params["organization_id"] == ORG
    assert compiled.params["user_id"] == "alice"


async def test_job_usage_meter_forwards_job_organization_id_and_none() -> None:
    """`JobUsageMeter._launched` forwards `str(job.organization_id)` or `None`."""
    job_id = uuid4()
    record = LaunchRecord(
        job_id=job_id,
        attempt_key="ge-job-agent",
        phase="agent",
        attempt=0,
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        boot_disk_gib=50,
    )
    captured: list[Launch] = []

    async def capture(_session: object, launch: Launch) -> None:
        """Capture each `Launch` handed to `record_launch`."""
        captured.append(launch)

    for org_value in (ORG_UUID, None):
        session = MagicMock()
        session.get = AsyncMock(
            return_value=SimpleNamespace(
                submitted_by="alice",
                organization_id=org_value,
                kind="harbor_run",
                environment="gcpbatch",
            )
        )
        session.commit = AsyncMock()
        meter = JobUsageMeter(lambda s=session: _SessionCtx(s), clock=lambda: NOW)  # type: ignore[arg-type]
        with patch("ge_worker.metering.record_launch", side_effect=capture):
            await meter.launched(record)

    assert [launch.organization_id for launch in captured] == [ORG, None]


async def test_cloud_run_recorder_forwards_organization_id() -> None:
    """`cloud_run_recorder` carries `organization_id` onto the recorded `Launch`."""
    captured: list[Launch] = []

    async def capture(_session: object, launch: Launch) -> None:
        """Capture each `Launch` handed to `record_launch`."""
        captured.append(launch)

    session = MagicMock()
    session.commit = AsyncMock()
    recorder = cloud_run_recorder(
        lambda: _SessionCtx(session),  # type: ignore[arg-type]
        attempt_key="plugin_run:123",
        user_id="alice",
        organization_id=ORG,
        feature="run-analysis",
        subject_kind="analysis",
        subject_id="123",
        clock=lambda: NOW,
    )
    with patch("ge_worker.metering.record_launch", side_effect=capture):
        await recorder(JobShape("ge-plugin-run", "us-east1", Decimal(2), 4096))

    assert len(captured) == 1
    assert captured[0].organization_id == ORG


async def test_launch_paths_forward_the_vms_public_address() -> None:
    """The Batch meter and the plugin recorder carry `external_ip` onto the `Launch`."""
    captured: list[Launch] = []

    async def capture(_session: object, launch: Launch) -> None:
        """Capture each `Launch` handed to `record_launch`."""
        captured.append(launch)

    session = MagicMock()
    session.commit = AsyncMock()
    session.get = AsyncMock(
        return_value=SimpleNamespace(
            submitted_by="alice",
            organization_id=None,
            kind="harbor_run",
            environment="gcpbatch",
        )
    )
    meter = JobUsageMeter(lambda: _SessionCtx(session), clock=lambda: NOW)  # type: ignore[arg-type]
    recorder = cloud_run_recorder(
        lambda: _SessionCtx(session),  # type: ignore[arg-type]
        attempt_key="plugin_run:123",
        user_id="alice",
        feature="run-analysis",
        subject_kind="analysis",
        subject_id="123",
        clock=lambda: NOW,
    )
    with patch("ge_worker.metering.record_launch", side_effect=capture):
        for external_ip in (True, False):
            await meter.launched(
                LaunchRecord(
                    job_id=uuid4(),
                    attempt_key=f"ge-job-agent-{external_ip}",
                    phase="agent",
                    attempt=0,
                    machine_type="n2-standard-4",
                    region="us-east1",
                    provisioning_model="STANDARD",
                    external_ip=external_ip,
                )
            )
            await recorder(
                JobShape(
                    "ge-plugin-batch-0a6c",
                    "us-east1",
                    None,
                    None,
                    lane="gcpbatch",
                    machine_type="e2-standard-4",
                    external_ip=external_ip,
                )
            )

    assert [launch.external_ip for launch in captured] == [True, True, False, False]


async def test_record_close_books_estimate_to_organization_fallback_or_platform() -> (
    None
):
    """Estimate rows post to `organization:<id>`, fallback `user:<id>`, or platform."""
    cases = [
        ("alice", ORG, AttemptOutcome.COMPLETED, f"organization:{ORG}"),
        ("alice", None, AttemptOutcome.COMPLETED, "user:alice"),
        ("alice", ORG, AttemptOutcome.NEVER_STARTED, PLATFORM_COMPUTE_ACCOUNT),
        (None, ORG, AttemptOutcome.COMPLETED, PLATFORM_COMPUTE_ACCOUNT),
    ]
    for user_id, org_id, outcome, expected_account in cases:
        attempt = _attempt_row(user_id=user_id, organization_id=org_id)
        session = _FakeMeterSession(attempt=attempt, closed_id=attempt.attempt_id)
        captured_rows: list[list[dict[str, object]]] = []

        async def capture_estimates(
            _session: object,
            rows: list[dict[str, object]],
            *,
            sink: list[list[dict[str, object]]] = captured_rows,
        ) -> None:
            """Capture estimate amount dicts passed to `insert_estimate_amounts`."""
            sink.append(rows)

        with patch(
            "ge_worker.metering.insert_estimate_amounts", side_effect=capture_estimates
        ):
            ok = await record_close(
                session,  # type: ignore[arg-type]
                attempt.attempt_key,
                running_at=None if outcome is AttemptOutcome.NEVER_STARTED else NOW,
                ended_at=NOW + timedelta(seconds=60),
                outcome=outcome,
                closed_months=frozenset(),
            )
        assert ok is True
        assert captured_rows[0][0]["account"] == expected_account


def test_usage_allocate_attempt_account_uses_organization_or_fallback_or_platform() -> (
    None
):
    """`_Attempt.account` picks `organization:<id>`, `user:<id>`, or platform."""
    user_close = ComputeUsageClose(
        attempt_id=uuid4(),
        running_at=NOW,
        ended_at=NOW + timedelta(seconds=60),
        outcome=AttemptOutcome.COMPLETED,
        payer=Payer.USER,
        payer_rule_version=PAYER_RULE_VERSION,
    )
    platform_close = ComputeUsageClose(
        attempt_id=uuid4(),
        running_at=None,
        ended_at=NOW,
        outcome=AttemptOutcome.NEVER_STARTED,
        payer=Payer.PLATFORM,
        payer_rule_version=PAYER_RULE_VERSION,
    )

    assert _Attempt(
        _attempt_row(user_id="alice", organization_id=ORG), user_close
    ).account == (f"organization:{ORG}")
    assert (
        _Attempt(
            _attempt_row(user_id="alice", organization_id=None), user_close
        ).account
        == "user:alice"
    )
    assert (
        _Attempt(
            _attempt_row(user_id="alice", organization_id=ORG), platform_close
        ).account
        == PLATFORM_COMPUTE_ACCOUNT
    )
    assert (
        _Attempt(_attempt_row(user_id=None, organization_id=ORG), None).account
        == PLATFORM_COMPUTE_ACCOUNT
    )


async def test_usage_backfill_forwards_organization_id_for_jobs_and_analyses() -> None:
    """`backfill_jobs` and `backfill_analyses` copy `organization_id` onto `Launch`."""
    captured: list[Launch] = []

    async def capture(_session: object, launch: Launch, **_kw: object) -> None:
        """Record each backfilled `Launch`."""
        captured.append(launch)

    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="alice",
        organization_id=ORG_UUID,
        kind="harbor_run",
        environment="gcpbatch",
        status=RunStatus.SUCCEEDED,
        failure_reason=None,
        submitted_at=NOW,
        finished_at=NOW + timedelta(seconds=60),
        sandbox_machine_type="n2-standard-4",
        sandbox_vcpus=4,
        sandbox_memory_mib=16384,
        sandbox_region="us-east1",
        sandbox_provisioning_model="STANDARD",
        sandbox_disk_gib=50,
    )
    phase = SimpleNamespace(
        external_job_name="projects/p/locations/us-east1/jobs/ge-job-agent",
        phase="agent",
        machine_type="n2-standard-4",
        created_at=NOW,
        scheduled_at=NOW,
        running_at=NOW,
        ended_at=NOW + timedelta(seconds=60),
        state="SUCCEEDED",
    )
    job_session = MagicMock()
    job_result = MagicMock()
    job_result.tuples.return_value = [(job, phase)]
    job_session.execute = AsyncMock(return_value=job_result)

    analysis = SimpleNamespace(
        analysis_id=uuid4(),
        submitted_by="alice",
        organization_id=ORG_UUID,
        producer="run-analysis@1.0.0",
        status="ready",
        execution="projects/p/locations/us-east1/jobs/ge-plugin-run/executions/e1",
        started_at=NOW,
        ended_at=NOW + timedelta(seconds=30),
    )
    analysis_session = MagicMock()
    analysis_session.scalars = AsyncMock(return_value=[analysis])

    with patch("ge_worker.usage_backfill._record", side_effect=capture):
        assert await backfill_jobs(job_session, NOW - timedelta(days=1), NOW) == 1
        assert (
            await backfill_analyses(
                analysis_session,
                NOW - timedelta(days=1),
                JobShape("ge-plugin-run", "us-east1", Decimal(2), 4096),
            )
            == 1
        )

    assert [launch.organization_id for launch in captured] == [ORG, ORG]


async def test_plugin_run_launch_forwards_analysis_organization_id() -> None:
    """`PluginRunActivities.launch` forwards `analysis.organization_id` everywhere."""
    from ge_worker import plugin_runs

    analysis_id = uuid4()
    analysis = SimpleNamespace(
        analysis_id=analysis_id,
        submitted_by="alice",
        organization_id=ORG_UUID,
        producer="run-analysis@1.0.0",
        target_kind="job",
        agent="codex",
        status=plugin_runs.AnalysisStatus.QUEUED,
        deployment="dev",
        execution=None,
    )
    plugin_found = SimpleNamespace(
        name="run-analysis",
        version="1.0.0",
        role_names=("default",),
        manifest=SimpleNamespace(step=None, lane="gcpbatch", resources=None),
    )

    @dataclass(frozen=True)
    class _RoleLaunch:
        """Minimal dataclass standing in for `_ActivatedRole` in `launch()`."""

        role: str
        credential_id: UUID
        secret_ref: str
        pick: object
        model: str
        credential: object
        base_url: str

    role_launch = _RoleLaunch(
        role="default",
        credential_id=uuid4(),
        secret_ref="sec-ref",
        pick=SimpleNamespace(agent="codex", effort=None),
        model="gpt-6",
        credential=SimpleNamespace(kind="api_key", value="sk"),
        base_url="https://gw.example",
    )

    class _TxCtx:
        """Async context manager standing in for `session.begin()`."""

        async def __aenter__(self) -> None:
            """Enter transaction."""

        async def __aexit__(self, *args: object) -> None:
            """Exit transaction."""
            del args

    session = MagicMock()
    session.begin.return_value = _TxCtx()
    session.get = AsyncMock(return_value=analysis)
    jobs = MagicMock()
    jobs.run = AsyncMock(return_value="projects/p/locations/us-east1/jobs/j1")
    secrets = MagicMock()
    secrets.ensure_secret = AsyncMock(return_value="projects/p/secrets/s/versions/1")
    deps = SimpleNamespace(
        sessions=lambda: _SessionCtx(session),
        jobs=jobs,
        secrets=secrets,
        job_account="sa@proj.iam.gserviceaccount.com",
        secret_project="proj",
        cas_bucket="cas-bucket",
        cas_project="proj",
    )
    activities = plugin_runs.PluginRunActivities(deps, deployment="dev")  # type: ignore[arg-type]
    recorder_calls: list[dict[str, object]] = []

    def fake_recorder(_sessions: object, **kwargs: object) -> object:
        """Capture kwargs passed to `cloud_run_recorder`."""
        recorder_calls.append(kwargs)
        return object()

    with (
        patch.object(plugin_runs, "_refresh_sign_ins", AsyncMock(return_value=set())),
        patch.object(plugin_runs, "_plugin", return_value=plugin_found),
        patch.object(plugin_runs, "queued_run_refusal", AsyncMock(return_value=None)),
        patch.object(
            plugin_runs, "analysis_picks", AsyncMock(return_value={"default": None})
        ),
        patch.object(
            plugin_runs,
            "_checked_role",
            AsyncMock(return_value=SimpleNamespace(credential=None)),
        ),
        patch.object(plugin_runs, "_unrotated", return_value=False),
        patch.object(
            plugin_runs, "_activate_role", AsyncMock(return_value=role_launch)
        ),
        patch.object(plugin_runs, "_job_ids", AsyncMock(return_value=[])),
        patch.object(plugin_runs, "_target_ids", return_value=[]),
        patch.object(plugin_runs, "execution_timeout", return_value=600),
        patch.object(
            plugin_runs,
            "claim_credential_use",
            AsyncMock(return_value=role_launch.secret_ref),
        ),
        patch.object(
            plugin_runs, "_role_secret", AsyncMock(return_value=(role_launch, "{}"))
        ),
        patch.object(plugin_runs, "PluginOrder", MagicMock()),
        patch.object(plugin_runs, "_unset_fields", return_value=set()),
        patch.object(plugin_runs, "cloud_run_recorder", side_effect=fake_recorder),
    ):
        await activities.launch(str(analysis_id), "sha256:" + "a" * 64)

    assert len(recorder_calls) == 1
    assert recorder_calls[0]["organization_id"] == ORG
    assert jobs.run.await_args.kwargs["organization_id"] == ORG
    assert jobs.run.await_args.kwargs["user_id"] == "alice"


async def test_claim_and_launch_forwards_job_organization_id_to_spec() -> None:
    """`JobService.claim_and_launch` passes `job.organization_id` into `JobSpec`."""
    from ge_worker import store
    from ge_worker.service import HARBOR_RUN_KIND, JobService

    submitted_specs: list[object] = []

    for org_value, expected in ((ORG_UUID, ORG), (None, None)):
        job = JobSubmission(
            job_id=uuid4(),
            kind=HARBOR_RUN_KIND,
            environment="gcpbatch",
            attempts=1,
            status=RunStatus.RUNNING,
            submitted_by="alice",
            organization_id=org_value,
            harbor_job_config={"tasks": [], "agents": [{"name": "nop"}]},
        )
        session = AsyncMock()
        session.scalar.return_value = job
        runner = MagicMock()
        runner.submit = AsyncMock(
            return_value=RunHandle(job_id=job.job_id, external_ref="{}")
        )
        service = object.__new__(JobService)
        service._services = SimpleNamespace(  # type: ignore[assignment]
            settings=SimpleNamespace(bundle_root=None), storage=MagicMock()
        )
        service._bundle_sweep_after = 0
        with (
            patch.object(
                service, "_stopped_before_launch", AsyncMock(return_value=False)
            ),
            patch.object(service, "_owner_suspended", AsyncMock(return_value=False)),
            patch.object(
                service, "_prepare_pledge_quote", AsyncMock(return_value=None)
            ),
            patch.object(service, "_gateway_runtime", AsyncMock(return_value=None)),
            patch.object(
                service, "_judge_gateway_runtime", AsyncMock(return_value=None)
            ),
            patch.object(
                service, "_require_launch_owner", AsyncMock(return_value=None)
            ),
            patch.object(service, "_placement_observer", return_value=None),
            patch.object(
                service, "_capture_log_redaction_context", AsyncMock(return_value=None)
            ),
            patch.object(service, "_runner_for", return_value=runner),
            patch.object(
                service, "_prepared_launch_runner", AsyncMock(return_value=runner)
            ),
            patch.object(store, "record_handle", AsyncMock()),
        ):
            await service.claim_and_launch(session, claimed_job=job, run_id="owner")
        spec = runner.submit.await_args.args[0]
        submitted_specs.append((spec.submitted_by, spec.organization_id))
        assert spec.organization_id == expected

    assert submitted_specs == [("alice", ORG), ("alice", None)]
