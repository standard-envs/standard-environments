"""The worker claims only the lanes it serves (ticket 121)."""

from __future__ import annotations

from uuid import uuid4

from ge_api.db.tables.jobs import JobSubmission
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import apply_provider_metadata
from ge_worker.testing import claim, drive, synthetic_preparation_identity


async def _enqueue(session, environment: str) -> JobSubmission:
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.PENDING,
        environment=environment,
        runner_image_workflow_id=synthetic_preparation_identity()
        if environment == "gcpbatch"
        else None,
        runner_image_digest="registry.test/ge/runner@sha256:" + "a" * 64
        if environment == "gcpbatch"
        else None,
        sandbox_project_id="p" if environment == "gcpbatch" else None,
        sandbox_region="r" if environment == "gcpbatch" else None,
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(job)
    await session.commit()
    return job


async def test_claim_leaves_unserved_lanes_for_another_worker(session, users) -> None:
    batch = await _enqueue(session, "gcpbatch")
    local = await _enqueue(session, "docker")

    claimed = await claim(session, environments=["docker"])
    assert claimed is not None and claimed.job_id == local.job_id
    await session.commit()

    assert await claim(session, environments=["docker"]) is None
    await session.commit()

    claimed = await claim(session, environments=["docker", "gcpbatch"])
    assert claimed is not None and claimed.job_id == batch.job_id
    assert claimed.environment_kwargs == {"project_id": "p", "region": "r"}


async def test_provider_metadata_lands_as_phase_rows(session, users) -> None:
    job = await _enqueue(session, "gcpbatch")
    await session.refresh(job, attribute_names=["provider_phases"])
    apply_provider_metadata(
        job,
        {
            "provider": "gcpbatch",
            "machine_type": "e2-standard-4",
            "artifact_ref": "gs://b/jobs/x/",
            "phases": {
                "agent": {
                    "job_name": "projects/p/locations/r/jobs/ge-x-agent",
                    "uid": "u1",
                    "state": "SUCCEEDED",
                    "created_at": "2026-08-28T19:43:19+00:00",
                    "running_at": "2026-08-28T19:44:32+00:00",
                    "capacity_acquired_at": "2026-08-28T19:44:01+00:00",
                    "ended_at": "2026-08-28T19:45:42+00:00",
                    "harbor_status": "succeeded",
                    "harbor_exit_code": 0,
                    "output_digest": "sha256:" + "a" * 64,
                },
                "grader": {"job_name": "projects/p/locations/r/jobs/ge-x-grader"},
            },
        },
    )
    await session.commit()
    await session.refresh(job, attribute_names=["provider_phases", "artifact_ref"])
    rows = {row.phase: row for row in job.provider_phases}
    assert set(rows) == {"agent", "grader"}
    assert rows["agent"].running_at is not None and rows["agent"].harbor_exit_code == 0
    # 183: capacity acquired (reservation held) is distinct from running (boot).
    assert rows["agent"].capacity_acquired_at is not None
    assert rows["agent"].capacity_acquired_at < rows["agent"].running_at
    assert rows["agent"].machine_type == "e2-standard-4"
    assert rows["grader"].state is None
    assert job.artifact_ref == "gs://b/jobs/x/"
    # Idempotent on replay: the same report updates rather than duplicates.
    apply_provider_metadata(job, {"phases": {"agent": {"job_name": "n", "state": "X"}}})
    await session.commit()
    await session.refresh(job, attribute_names=["provider_phases"])
    assert len(job.provider_phases) == 2


async def test_the_task_org_selects_the_dataset_template(session, users) -> None:
    from ge_api.db.tables import Task

    task = Task(
        org="agencybench",
        name="backend-scenario1",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Backend scenario 1",
    )
    session.add(task)
    await session.flush()
    job = await _enqueue(session, "gcpbatch")
    job.task_id = task.task_id
    await session.flush()

    assert await store.task_org(session, job) == "agencybench"
    assert await store.task_org(session, await _enqueue(session, "docker")) is None


async def test_a_gate_job_launches_with_its_tasks_dataset(
    session, users, bundle_storage, tmp_path
) -> None:
    """A gate job carries no task_id; the runner still receives its task's org as the
    dataset, so the gate boots the same template as that task's runs."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service
    from test_gate_runs import CONTRIBUTOR

    from ge_api.db.tables import ValidityGateRun
    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.bundle import task_reference
    from ge_worker.settings import WorkerSettings

    ingested = await ingest_bundle(
        session,
        bundle_storage,
        CONTRIBUTOR,
        write_bundle(tmp_path / "bundle", name="benchmark-conversion/tau"),
    )
    task = ingested.task
    gate = await _enqueue(session, "gcpbatch")
    gate.kind = "validity_gate"
    gate.harbor_job_config = {
        "tasks": [{"path": task_reference(task.archive_digest)}],
        "agents": [{"name": "nop"}, {"name": "oracle"}],
        "n_attempts": 1,
    }
    session.add(
        ValidityGateRun(job_id=gate.job_id, task_id=task.task_id, digest=task.digest)
    )
    await session.commit()
    remote_runner = FakeRunner()
    service = make_service(
        session,
        FakeRunner(),
        WorkerSettings(poll_interval_seconds=0.01),
        storage=bundle_storage,
    )
    service._services = replace(service._services, runners={"gcpbatch": remote_runner})

    await drive(service)

    assert gate.task_id is None
    [spec] = remote_runner.submissions
    assert spec.environment_kwargs["dataset"] == "benchmark-conversion"


async def test_a_draft_gate_jobs_task_org_is_the_drafts_org(
    session, users, bundle_storage
) -> None:
    """A draft revision's gate job boots its draft's dataset template."""
    from test_gate_runs import CONTRIBUTOR

    from ge_api.db.tables import DraftRevision, ValidityGateRun
    from ge_api.services.authoring import create_or_resume_new_draft

    draft = await create_or_resume_new_draft(
        session, bundle_storage, CONTRIBUTOR, org="runtime", name="gate-boot-image"
    )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    job = await _enqueue(session, "gcpbatch")
    job.kind = "validity_gate"
    session.add(
        ValidityGateRun(
            job_id=job.job_id,
            draft_revision_id=revision.revision_id,
            digest=revision.harbor_digest,
        )
    )
    await session.flush()

    assert await store.task_org(session, job) == "runtime"


async def test_a_draft_runs_task_org_is_the_drafts_org(
    session, users, bundle_storage
) -> None:
    """An ordinary run of a draft revision has no task_id and no gate run; its
    DraftRevisionRun names the revision, so it boots its draft's dataset template."""
    from test_gate_runs import CONTRIBUTOR

    from ge_api.db.tables import DraftRevision, DraftRevisionRun
    from ge_api.services.authoring import create_or_resume_new_draft

    draft = await create_or_resume_new_draft(
        session, bundle_storage, CONTRIBUTOR, org="runtime", name="draft-run-image"
    )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    job = await _enqueue(session, "gcpbatch")
    session.add(
        DraftRevisionRun(
            job_id=job.job_id,
            revision_id=revision.revision_id,
            digest=revision.harbor_digest,
        )
    )
    await session.flush()

    assert job.task_id is None
    assert await store.task_org(session, job) == "runtime"


async def test_a_full_local_cap_still_claims_remote_lane_jobs(session, users) -> None:
    """Batch jobs hold slots for a VM lifetime; they get their own cap (121)."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    runner = FakeRunner()
    remote_runner = FakeRunner()
    settings = WorkerSettings(poll_interval_seconds=0.01, max_running_jobs=1)
    service = make_service(session, runner, settings)
    service._services = replace(service._services, runners={"gcpbatch": remote_runner})

    local_running = await _enqueue(session, "docker")
    local_running.status = RunStatus.RUNNING
    local_running.external_ref = "4242"  # launched: it holds the local slot
    await _enqueue(session, "docker")
    batch = await _enqueue(session, "gcpbatch")
    await session.flush()

    await drive(service)
    assert [spec.job_id for spec in remote_runner.submissions] == [batch.job_id]
    assert runner.submissions == []


async def test_a_runner_classified_capacity_failure_keeps_its_reason(
    session, users
) -> None:
    """164 KTD11: the runner's reason survives. 182: capacity_unavailable is
    in the registry, so its retryable=True survives too (launch 14e197cc)."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(poll_interval_seconds=0.01, max_running_jobs=1)
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job = await _enqueue(session, "gcpbatch")

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="capacity_unavailable",
            failure_retryable=True,
        ),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "capacity_unavailable"
    assert job.failure_retryable is True


async def test_a_quota_paced_capacity_failure_keeps_its_retryable_reason(
    session, users
) -> None:
    """180 addendum 2: KTD11's blanket non-retryable rule excepts exactly the
    globally-paced capacity reason, unlike a plain capacity_unavailable."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(poll_interval_seconds=0.01, max_running_jobs=1)
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job = await _enqueue(session, "gcpbatch")

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="grader",
            failure_reason="capacity_unavailable_quota_paced",
            failure_retryable=True,
        ),
    )

    assert job.failure_stage == "grader"
    assert job.failure_reason == "capacity_unavailable_quota_paced"
    assert job.failure_retryable is True


async def test_a_prompt_no_capacity_refusal_keeps_its_retryable_reason(
    session, users
) -> None:
    """fodP5: the runner reports `placement_no_capacity` retryably; KTD11's
    blanket non-retryable rule must except it too, not just the quota-paced
    reason, or a placeable job never gets the standalone retry it earned."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(poll_interval_seconds=0.01, max_running_jobs=1)
    service = make_service(session, FakeRunner(), settings)
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job = await _enqueue(session, "gcpbatch")

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="placement_no_capacity",
            failure_retryable=True,
        ),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "placement_no_capacity"
    assert job.failure_retryable is True


async def test_an_unclassified_failed_handle_still_reports_missing_results(
    session, users
) -> None:
    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(poll_interval_seconds=0.01, max_running_jobs=1)
    service = make_service(session, FakeRunner(), settings)
    job = await _enqueue(session, "docker")

    await service._record_terminal_failure(
        session, job, RunHandle(job_id=job.job_id, status=RunStatus.FAILED)
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "run_result_missing"
    assert job.failure_retryable is False


async def test_a_zero_reconcile_interval_never_sweeps_the_estate(
    session, users
) -> None:
    """`reconcile_interval_seconds=0` disables the provider-first sweep (121): a
    worker on a copied database must never delete jobs it cannot see."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    class SweepingRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.sweeps = 0

        async def reconcile(self, active, known):
            self.sweeps += 1
            return None

    remote = SweepingRunner()
    service = make_service(
        session, FakeRunner(), WorkerSettings(reconcile_interval_seconds=0)
    )
    service._services = replace(service._services, runners={"gcpbatch": remote})

    await service.reconcile_remote_lanes()

    assert remote.sweeps == 0


async def test_a_lane_reconcile_calls_its_provider_with_no_transaction_open(
    session, users
) -> None:
    """A lane's `reconcile` (about 20 s of provider calls a pass) runs after its reads
    commit, so no pool connection idles in a transaction during those calls."""
    from dataclasses import replace
    from types import SimpleNamespace

    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    open_during_reconcile: list[bool] = []

    class SweepingRunner(FakeRunner):
        """A gcpbatch runner whose sweep records whether a transaction is open."""

        async def reconcile(self, active, known):
            """Record whether the session holds a transaction as the sweep begins."""
            open_during_reconcile.append(session.in_transaction())
            return SimpleNamespace(deleted_jobs=[], deleted_secrets=[])

    service = make_service(session, FakeRunner(), WorkerSettings())
    # Two lanes, as production registers: each lane's reads begin a new transaction.
    service._services = replace(
        service._services,
        runners={"gcpbatch": SweepingRunner(), "other": SweepingRunner()},
    )

    await service._maybe_reconcile_remote_lanes(session)

    assert open_during_reconcile == [False, False]


async def test_lane_reconcile_lists_only_live_jobs_and_looks_up_known_lazily(
    tmp_path,
) -> None:
    """Idle passes skip any `known` query; a live ghost is looked up by id and
    cancelled while terminal jobs and foreign live jobs stay untouched."""
    from contextlib import asynccontextmanager
    from datetime import timedelta
    from types import SimpleNamespace

    from ge_core.gcp_batch.client import RUNNING, SUCCEEDED
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.gcp_batch.testing import Harness
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    h = Harness(tmp_path)
    past = h.spec()
    await h.launch(past)
    past_name = h.job_name(past.job_id, BatchPhase.AGENT)
    h.batch.set_state(past_name, SUCCEEDED, at=h.now - timedelta(days=2))
    h.secrets.payloads.clear()

    active_queries: list[str] = []
    lookup_queries: list[str] = []
    known_ids = {past.job_id}

    class _ActiveSession:
        """Records the active-rows read without touching Postgres."""

        async def scalars(self, stmt) -> list[object]:
            """Record the active query and return no active rows."""
            active_queries.append(str(stmt))
            return []

        async def commit(self) -> None:
            """Match `AsyncSession.commit`."""

    class _LookupSession:
        """Records lazy `known` lookups and returns matching ids."""

        async def scalars(self, stmt) -> list[object]:
            """Record the `IN` lookup query and return known ids asked for."""
            lookup_queries.append(str(stmt))
            return [job_id for job_id in known_ids]

    @asynccontextmanager
    async def sessionmaker():
        """Yield a lightweight lookup session."""
        yield _LookupSession()

    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(_env_file=None, reconcile_interval_seconds=300)
    service._services = SimpleNamespace(runners={"gcpbatch": h.runner})
    service._sessionmaker = sessionmaker  # type: ignore[assignment]

    await service._maybe_reconcile_remote_lanes(_ActiveSession())  # type: ignore[arg-type]

    assert len(active_queries) == 1
    assert "status IN" in active_queries[0]
    assert lookup_queries == []
    assert past_name in h.batch.jobs

    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)
    known_ids.add(ghost.job_id)

    foreign = h.spec()
    await h.launch(foreign)
    foreign_name = h.job_name(foreign.job_id, BatchPhase.AGENT)
    h.batch.set_state(foreign_name, RUNNING)

    await service._maybe_reconcile_remote_lanes(_ActiveSession())  # type: ignore[arg-type]

    assert len(lookup_queries) == 1
    assert "job_submissions.job_id IN" in lookup_queries[0]
    assert ghost_name in h.batch.cancelled
    assert foreign_name not in h.batch.cancelled
    assert past_name in h.batch.jobs


async def test_lazy_known_lookup_excludes_live_rows_submitted_after_active_snapshot(
    tmp_path,
) -> None:
    """A job created as PENDING/RUNNING after the active snapshot must not be treated
    as a lost lease during the lazy ownership lookup."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from ge_core.gcp_batch.client import RUNNING
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.gcp_batch.testing import Harness
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    h = Harness(tmp_path)
    new_job = h.spec()
    await h.launch(new_job)
    new_name = h.job_name(new_job.job_id, BatchPhase.AGENT)
    h.batch.set_state(new_name, RUNNING)

    ghost = h.spec()
    await h.launch(ghost)
    ghost_name = h.job_name(ghost.job_id, BatchPhase.AGENT)
    h.batch.set_state(ghost_name, RUNNING)

    rows = {new_job.job_id: RunStatus.RUNNING, ghost.job_id: RunStatus.CANCELLED}
    lookup_sql: list[str] = []

    class _ActiveSession:
        """Simulates the active snapshot taken before `new_job` existed."""

        async def scalars(self, _stmt) -> list[object]:
            """Return no active rows at snapshot time."""
            return []

        async def commit(self) -> None:
            """Match `AsyncSession.commit`."""

    class _LookupSession:
        """Filters returned ids according to whether the query excludes live rows."""

        async def scalars(self, stmt) -> list[object]:
            """Record SQL and honor a `status NOT IN` exclusion when present."""
            sql = str(stmt)
            lookup_sql.append(sql)
            if "NOT IN" in sql:
                return [
                    jid
                    for jid, st in rows.items()
                    if st not in (RunStatus.PENDING, RunStatus.RUNNING)
                ]
            return list(rows)

    @asynccontextmanager
    async def sessionmaker():
        """Yield the lookup session."""
        yield _LookupSession()

    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(_env_file=None, reconcile_interval_seconds=300)
    service._services = SimpleNamespace(runners={"gcpbatch": h.runner})
    service._sessionmaker = sessionmaker  # type: ignore[assignment]

    await service._maybe_reconcile_remote_lanes(_ActiveSession())  # type: ignore[arg-type]

    assert lookup_sql and "status NOT IN" in lookup_sql[0]
    assert ghost_name in h.batch.cancelled
    assert f"ge-job-{ghost.job_id}" not in h.secrets.payloads
    assert new_name not in h.batch.cancelled
    assert f"ge-job-{new_job.job_id}" in h.secrets.payloads


async def test_legacy_runner_without_live_only_still_receives_iterable_known() -> None:
    """A runner using the older `reconcile(active, known)` signature gets a list."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    known_id = uuid4()
    seen: list[object] = []

    class _LegacyRunner:
        """Implements `reconcile(active, known)` without `live_only`."""

        async def reconcile(self, active, known):
            """Iterate *known* as a legacy runner does."""
            seen.append(list(known))
            return SimpleNamespace(deleted_jobs=[], deleted_secrets=[])

    class _Session:
        """Serves active then eager known rows."""

        def __init__(self) -> None:
            self.calls = 0

        async def scalars(self, _stmt) -> list[object]:
            """Return no active rows first, then one known id."""
            self.calls += 1
            return [] if self.calls == 1 else [known_id]

        async def commit(self) -> None:
            """Match `AsyncSession.commit`."""

    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(_env_file=None, reconcile_interval_seconds=300)
    service._services = SimpleNamespace(runners={"legacy": _LegacyRunner()})

    await service._maybe_reconcile_remote_lanes(_Session())  # type: ignore[arg-type]

    assert seen == [[known_id]]


async def test_the_vm_ceiling_counts_vms_every_kind_holds(session, users) -> None:
    """Devin, PR 503: `max_concurrent_vms` is deployment-wide, so a VM another
    kind holds counts against it even for a dispatcher serving other kinds."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
    from ge_worker.settings import WorkerSettings
    from ge_worker.testing import make_admissible

    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        WorkerSettings(kinds=["harbor_run"], max_concurrent_vms=1),
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})
    other_kind = await _enqueue(session, "gcpbatch")
    other_kind.kind = "validity_gate"
    other_kind.status = RunStatus.RUNNING
    # `GcpBatchHandle.model_dump_json()`, as `GcpBatchRunner.submit` records it.
    other_kind.external_ref = GcpBatchHandle(
        job_id=other_kind.job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=BatchPhase.AGENT,
        agent=PhaseRecord(job_name="ge-x-agent", state="RUNNING"),
    ).model_dump_json()
    waiting = await _enqueue(session, "gcpbatch")
    await make_admissible(session)
    await session.commit()

    assert await service.admit() == []
    await session.refresh(waiting)
    assert waiting.status is RunStatus.PENDING


async def test_the_vm_ceiling_binds_a_default_lane_that_holds_vms(
    session, users
) -> None:
    """With `GE_RUNNER__ENVIRONMENT=gcpbatch` the VM lane is this worker's default, so
    its claims take the local branch; `max_concurrent_vms` bounds that branch too."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_core.config import Settings
    from ge_worker.settings import WorkerSettings
    from ge_worker.testing import make_admissible

    service = make_service(
        session,
        FakeRunner(),
        WorkerSettings(kinds=["harbor_run"], max_concurrent_vms=1, max_running_jobs=10),
    )
    service._services = replace(
        service._services,
        settings=Settings(runner={"environment": "gcpbatch"}),
        runners={},
    )
    first = await _enqueue(session, "gcpbatch")
    second = await _enqueue(session, "gcpbatch")
    await make_admissible(session)
    await session.commit()

    admitted = await service.admit()

    assert len(admitted) == 1 and set(admitted) <= {first.job_id, second.job_id}
