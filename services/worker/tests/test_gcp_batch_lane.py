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




