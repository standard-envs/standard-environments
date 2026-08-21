"""Runtime contract for gating one immutable draft revision.

Draft gating is deliberately below the public API in this slice.  The worker
must run Harbor against the exact CAS manifest the contributor saw, retain the
draft revision as the subject of every rung and evidence row, and never mint or
infer an immutable ``Task`` while doing so.
"""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result, rung_trial
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    DraftRevision,
    GateHistory,
    JobSubmission,
    Task,
    TaskDraft,
    Trial,
    User,
    ValidityGateRun,
)
from ge_api.services.authoring import (
    AuthoringConflict,
    AuthoringNotFound,
    create_or_resume_draft,
    create_or_resume_new_draft,
    read_draft_file,
    write_draft_file,
)
from ge_api.services.bundles import harbor_content_digest, ingest_bundle
from ge_api.services.gate import GATE_KIND, GateRunRefused, prepare_gate_run
from ge_api.testing import write_bundle
from ge_core.config import Settings
from ge_core.models.task import GateRung
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)


@dataclass(frozen=True, slots=True)
class _DraftGateContract:
    result_type: type[Any]
    enqueue: Any
    record: Any


def _draft_gate_contract() -> _DraftGateContract:
    """Resolve the wished-for API while keeping pre-implementation RED clean.

    Importing missing names at collection time is a setup error.  An explicit
    assertion is instead a behavioral RED that says exactly which runtime
    surface production still has to provide.
    """
    tables: ModuleType = importlib.import_module("ge_api.db.tables")
    gate: ModuleType = importlib.import_module("ge_api.services.gate")
    required = {
        "DraftRevisionGateResult": getattr(tables, "DraftRevisionGateResult", None),
        "enqueue_draft_gate_run_idempotent": getattr(
            gate, "enqueue_draft_gate_run_idempotent", None
        ),
        "record_gate_result": getattr(gate, "record_gate_result", None),
    }
    missing = [name for name, value in required.items() if value is None]
    assert not missing, "draft gate runtime is not implemented: " + ", ".join(missing)
    return _DraftGateContract(
        result_type=required["DraftRevisionGateResult"],
        enqueue=required["enqueue_draft_gate_run_idempotent"],
        record=required["record_gate_result"],
    )


class _FakeRunner:
    """Immediate rung-aware Harbor runner with stable replay payloads."""

    def __init__(self, digest: str) -> None:
        self.digest = digest
        self.submissions: list[JobSpec] = []
        self.rungs_run: list[str] = []
        self._rungs: dict[UUID, str] = {}
        self._results = {
            rung: job_result(
                [
                    rung_trial(
                        rung,
                        reward,
                        _lock_task_digest=digest,
                    )
                ]
            )
            for rung, reward in (("nop", 0.0), ("oracle", 1.0))
        }

    @staticmethod
    def _rung(config: dict[str, Any]) -> str:
        agents = config.get("agents") or []
        assert len(agents) == 1
        return str(agents[0]["name"])

    async def submit(self, spec: JobSpec) -> RunHandle:
        rung = self._rung(spec.harbor_job_config)
        self.submissions.append(spec)
        self.rungs_run.append(rung)
        self._rungs[spec.job_id] = rung
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref=f"draft-{rung}",
            output_dir=Path(f"/tmp/ge-draft-gate/{spec.job_id}"),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(update={"status": RunStatus.SUCCEEDED})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        return self._results[self._rungs[handle.job_id]]


class _NonClosingSession:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc) -> None:
        return None


def _service(session, runner, storage) -> JobService:
    from ge_core.adapters.factory import build_services

    services = replace(build_services(Settings()), storage=storage, runner=runner)

    class _Sessionmaker:
        def __call__(self):
            return _NonClosingSession(session)

    return JobService(
        _Sessionmaker(),
        services,
        WorkerSettings(
            lease_seconds=60,
            poll_interval_seconds=0.01,
            max_launches_per_tick=1,
            max_running_jobs=1,
        ),
    )


async def _enqueue(
    session,
    draft,
    *,
    bundle_root: Path,
    principal: Principal = OWNER,
):
    contract = _draft_gate_contract()
    service = _service(session, _FakeRunner(draft.harbor_digest), None)
    return await contract.enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=principal,
        meter=service._services.meter,
        bundle_root=bundle_root,
        submitted_by=principal.user_id,
        estimated_usd=0.25,
    )


async def _mark_static_checks_passing(session, draft) -> None:
    result_type = _draft_gate_contract().result_type
    result = await session.get(result_type, draft.current_revision_id)
    if result is None:
        result = result_type(
            revision_id=draft.current_revision_id,
            digest=draft.harbor_digest,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
        )
        session.add(result)
    else:
        result.canary_present = True
        result.schema_valid = True
        result.quality_check_passed = True
    await session.flush()


async def _drive_ladder(session, storage, draft, bundle_root: Path):
    runner = _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, storage)
    result = await _draft_gate_contract().enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        bundle_root=bundle_root,
        submitted_by=OWNER.user_id,
        estimated_usd=0.25,
    )
    for _ in range(4):
        await service.tick()
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    return runner, result.job


async def test_enqueue_pins_expected_revision_and_is_idempotent(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="pinned-enqueue",
    )

    first = await _enqueue(session, draft, bundle_root=tmp_path / "bundles")
    second = await _enqueue(session, draft, bundle_root=tmp_path / "bundles")

    assert first.created is True
    assert second.created is False
    assert second.job.job_id == first.job.job_id
    run = await session.get(ValidityGateRun, first.job.job_id)
    assert run is not None
    assert run.task_id is None
    assert run.draft_revision_id == draft.current_revision_id
    assert run.digest == draft.harbor_digest
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_enqueue_hides_foreign_draft_and_cannot_bill_its_owner(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="foreign-enqueue",
    )
    contract = _draft_gate_contract()
    service = _service(session, _FakeRunner(draft.harbor_digest), bundle_storage)

    with pytest.raises(AuthoringNotFound):
        await contract.enqueue(
            session,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
            principal=REVIEWER,
            meter=service._services.meter,
            bundle_root=tmp_path / "bundles",
            submitted_by=OWNER.user_id,
        )

    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.submitted_by == OWNER.user_id)
        )
        == 0
    )


async def test_enqueue_rejects_submitter_different_from_authorized_principal(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="runtime",
        name="mismatched-submitter",
    )
    contract = _draft_gate_contract()
    service = _service(session, _FakeRunner(draft.harbor_digest), bundle_storage)

    with pytest.raises(GateRunRefused, match="submitter"):
        await contract.enqueue(
            session,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
            principal=OWNER,
            meter=service._services.meter,
            bundle_root=tmp_path / "bundles",
            submitted_by=REVIEWER.user_id,
        )

    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.submitted_by == REVIEWER.user_id)
        )
        == 0
    )


async def test_stale_revision_cannot_be_enqueued_after_an_edit(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="stale-enqueue"
    )
    edited = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "instruction.md",
        "newer bytes\n",
        expected_revision=draft.current_revision_id,
    )

    with pytest.raises(AuthoringConflict) as caught:
        await _enqueue(session, draft, bundle_root=tmp_path / "bundles")

    assert caught.value.current_revision_id == edited.current_revision_id
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
        )
        == 0
    )


async def test_worker_materialises_the_pinned_old_manifest_after_a_later_edit(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="old-revision"
    )
    original = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "instruction.md"
    )
    queued = await _enqueue(session, draft, bundle_root=tmp_path / "bundles")
    edited = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "instruction.md",
        "this edit happened after enqueue\n",
        expected_revision=draft.current_revision_id,
    )
    assert edited.current_revision_id != draft.current_revision_id

    root = await prepare_gate_run(session, queued.job, storage=bundle_storage)

    assert (root / "instruction.md").read_text() == original.content
    assert harbor_content_digest(root) == draft.harbor_digest
    assert root.name == draft.manifest_digest.replace(":", "-")
    assert f'name = "{draft.org}/{draft.name}"' in (root / "task.toml").read_text()


async def test_worker_refuses_materialised_bytes_whose_digest_changed(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="corrupt-materialise"
    )
    queued = await _enqueue(session, draft, bundle_root=tmp_path / "bundles")

    class _CorruptingStorage:
        def __getattr__(self, name: str):
            return getattr(bundle_storage, name)

        async def materialise_dir(self, digest: str, target: Path) -> None:
            await bundle_storage.materialise_dir(digest, target)
            (target / "instruction.md").write_text("different bytes\n")

    with pytest.raises(GateRunRefused, match="digest"):
        await prepare_gate_run(session, queued.job, storage=_CorruptingStorage())


async def test_worker_refuses_a_manifest_whose_task_identity_disagrees_with_draft(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    source = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="source-identity"
    )
    draft_id, revision_id = uuid4(), uuid4()
    mismatched = TaskDraft(
        draft_id=draft_id,
        contributor_id=OWNER.user_id,
        org="runtime",
        name="database-identity",
        base_task_id=None,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        parent_revision_id=None,
        sequence=1,
        manifest_digest=source.manifest_digest,
        harbor_digest=source.harbor_digest,
        created_by=OWNER.user_id,
    )
    session.add_all([mismatched, revision])
    await session.flush()
    wished = replace(
        source,
        draft_id=draft_id,
        current_revision_id=revision_id,
        org="runtime",
        name="database-identity",
    )
    queued = await _enqueue(session, wished, bundle_root=tmp_path / "bundles")

    with pytest.raises(GateRunRefused, match="identity"):
        await prepare_gate_run(session, queued.job, storage=bundle_storage)


async def test_ladder_propagates_draft_subject_and_replay_does_not_duplicate_history(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="runtime", name="whole-ladder"
    )
    await _mark_static_checks_passing(session, draft)

    runner, _ = await _drive_ladder(
        session, bundle_storage, draft, tmp_path / "bundles"
    )

    assert runner.rungs_run == ["nop", "oracle"]
    runs = list(
        await session.scalars(
            sa.select(ValidityGateRun)
            .where(ValidityGateRun.draft_revision_id == draft.current_revision_id)
            .order_by(ValidityGateRun.rung)
        )
    )
    assert [run.rung for run in runs] == [GateRung.NOP, GateRung.ORACLE]
    assert all(run.task_id is None for run in runs)
    assert all(run.digest == draft.harbor_digest for run in runs)
    assert runs[1].predecessor_job_id == runs[0].job_id
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id.in_([run.job_id for run in runs]))
            .order_by(Trial.agent_name)
        )
    )
    assert [(trial.agent_name, trial.task_id) for trial in trials] == [
        ("nop", None),
        ("oracle", None),
    ]

    result_type = _draft_gate_contract().result_type
    projection = await session.get(result_type, draft.current_revision_id)
    assert projection is not None
    assert projection.digest == draft.harbor_digest
    assert projection.nop_reward == 0.0
    assert projection.oracle_reward == 1.0
    assert projection.passed is True
    history = await session.scalar(
        sa.select(GateHistory).where(
            GateHistory.draft_revision_id == draft.current_revision_id
        )
    )
    assert history is not None
    assert history.task_id is None
    assert history.digest == draft.harbor_digest
    before = (
        projection.nop_reward,
        projection.oracle_reward,
        projection.checked_at,
        projection.evidence_history_id,
    )

    await _draft_gate_contract().record(
        session,
        runs[1].job_id,
        run_status=RunStatus.SUCCEEDED,
        meter=_service(session, runner, bundle_storage)._services.meter,
    )

    await session.refresh(projection)
    assert (
        projection.nop_reward,
        projection.oracle_reward,
        projection.checked_at,
        projection.evidence_history_id,
    ) == before
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(GateHistory)
            .where(GateHistory.draft_revision_id == draft.current_revision_id)
        )
        == 1
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_draft_trials_do_not_auto_resolve_an_existing_task_by_same_digest(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            OWNER,
            write_bundle(tmp_path / "task", name="runtime/same-digest"),
            layered=True,
        )
    ).task
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    assert draft.harbor_digest == task.digest
    runner = _FakeRunner(draft.harbor_digest)
    service = _service(session, runner, bundle_storage)
    queued = await _draft_gate_contract().enqueue(
        session,
        draft.draft_id,
        expected_revision_id=draft.current_revision_id,
        principal=OWNER,
        meter=service._services.meter,
        bundle_root=tmp_path / "bundles",
        submitted_by=OWNER.user_id,
    )

    await service.tick()

    trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == queued.job.job_id)
    )
    assert trial is not None
    assert trial.task_digest == task.digest
    assert trial.task_id is None
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Task)
            .where(Task.org == task.org, Task.name == task.name)
        )
        == 1
    )


async def test_edit_enqueue_race_rejects_the_stale_revision(
    engine, bundle_storage, tmp_path: Path
) -> None:
    """An enqueue waiting on the draft lock must observe the winning edit."""
    contract = _draft_gate_contract()
    user_id = f"draft-gate-race-{uuid4()}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    draft_id: UUID | None = None
    old_revision_id: UUID | None = None
    enqueue_task: asyncio.Task[Any] | None = None
    try:
        async with factory() as setup:
            setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            await setup.flush()
            draft = await create_or_resume_new_draft(
                setup,
                bundle_storage,
                principal,
                org="race",
                name=uuid4().hex,
            )
            draft_id = draft.draft_id
            old_revision_id = draft.current_revision_id
            await setup.commit()

        async with factory() as editor, factory() as enqueuer, factory() as observer:
            await editor.execute(
                sa.select(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .with_for_update()
            )
            edited = await write_draft_file(
                editor,
                bundle_storage,
                principal,
                draft_id,
                "instruction.md",
                "the winning edit\n",
                expected_revision=old_revision_id,
            )
            pid = await enqueuer.scalar(sa.text("SELECT pg_backend_pid()"))
            meter = _service(
                enqueuer, _FakeRunner(edited.harbor_digest), bundle_storage
            )._services.meter
            enqueue_task = asyncio.create_task(
                contract.enqueue(
                    enqueuer,
                    draft_id,
                    expected_revision_id=old_revision_id,
                    principal=principal,
                    meter=meter,
                    bundle_root=tmp_path / "race-bundles",
                    submitted_by=user_id,
                )
            )
            wait_event = None
            for _ in range(100):
                wait_event = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ),
                    {"pid": pid},
                )
                if wait_event == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert wait_event == "Lock", "enqueue did not serialize on the draft row"

            await editor.commit()
            with pytest.raises(AuthoringConflict) as caught:
                await enqueue_task
            await enqueuer.rollback()
            assert caught.value.current_revision_id == edited.current_revision_id

        async with factory() as verify:
            assert (
                await verify.scalar(
                    sa.select(sa.func.count())
                    .select_from(JobSubmission)
                    .where(JobSubmission.submitted_by == user_id)
                )
                == 0
            )
    finally:
        if enqueue_task is not None and not enqueue_task.done():
            enqueue_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await enqueue_task
        if draft_id is not None:
            async with engine.begin() as cleanup:
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM job_submissions WHERE submitted_by = :user_id"
                    ),
                    {"user_id": user_id},
                )
                await cleanup.execute(
                    sa.text(
                        "ALTER TABLE task_drafts DROP CONSTRAINT "
                        "fk_task_drafts_current_revision_same_draft"
                    )
                )
                await cleanup.execute(
                    sa.text(
                        "ALTER TABLE draft_revisions DISABLE TRIGGER "
                        "trg_draft_revisions_append_only"
                    )
                )
                await cleanup.execute(
                    sa.text("DELETE FROM draft_revisions WHERE draft_id = :draft_id"),
                    {"draft_id": draft_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM task_drafts WHERE draft_id = :draft_id"),
                    {"draft_id": draft_id},
                )
                await cleanup.execute(
                    sa.text(
                        "ALTER TABLE draft_revisions ENABLE TRIGGER "
                        "trg_draft_revisions_append_only"
                    )
                )
                await cleanup.execute(
                    sa.text(
                        "ALTER TABLE task_drafts ADD CONSTRAINT "
                        "fk_task_drafts_current_revision_same_draft "
                        "FOREIGN KEY (draft_id, current_revision_id) "
                        "REFERENCES draft_revisions(draft_id, revision_id) "
                        "ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED"
                    )
                )
                await cleanup.execute(
                    sa.text("DELETE FROM users WHERE user_id = :user_id"),
                    {"user_id": user_id},
                )
