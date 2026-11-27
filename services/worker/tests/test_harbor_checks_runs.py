"""Harbor checks, run by the worker: one gate job runs nop and oracle, its tail writes
`harbor-checks.json`, and the recorder keeps the card and seals one-job evidence."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result, rung_trial
from test_draft_gate_runs import _submit_claim_and_approve
from test_gate_runs import CONTRIBUTOR, _NonClosingSession

from ge_api.db.tables import (
    DraftRevisionGateResult,
    GateHistory,
    GateHistoryRung,
    HarborCheckRun,
    JobSubmission,
    UserCredential,
    UserPluginPick,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.authoring import (
    create_or_resume_draft,
    create_or_resume_new_draft,
    seed_draft_gate_projection,
    write_draft_file,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.gate import (
    GATE_KIND,
    _GateSubject,
    enqueue_gate_run_idempotent,
    record_gate_result,
)
from ge_api.services.gate_read import read_task_validity_gate
from ge_api.services.harbor_checks import (
    HarborChecksRefused,
    enqueue_harbor_checks,
    harbor_checks_card,
    locked_draft_subject,
    own_checker_pick,
)
from ge_api.services.jobs import request_job_cancellation
from ge_api.services.submission_eligibility import resolve_frozen_gate_evidence
from ge_api.testing import write_bundle
from ge_core.harbor_checks import CHECKS_CONFIG_KEY, REPORT_FILE
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import GateOutcome, GateRung, TaskVisibility
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_core.ports.secrets import SecretNotFound
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import drive


def _report(*, check: str = "pass", findings: int = 0) -> dict[str, Any]:
    """A tail report shaped as `ge_core.harbor_checks.run_tail` writes it."""
    criterion = {"outcome": check, "explanation": "read the task files"}
    analyzed = {"outcome": "pass", "explanation": "no shortcut taken"}
    return {
        "version": 1,
        "agent": "claude-code",
        "model": "claude-sonnet-4-6",
        "steps": {
            "analyze": {
                "status": "ran",
                "results": [
                    {
                        "trial_name": name,
                        "summary": "did what was asked",
                        "checks": {"reward_hacking": analyzed},
                        "cost_usd": 0.01,
                        "error": None,
                    }
                    for name in ("gate-probe__nop", "gate-probe__oracle")
                ],
            },
            "check": {
                "status": "ran",
                "checks": {"verifiable": criterion},
                "cost_usd": 0.1,
                "result_error": None,
            },
            "lint": {
                "status": "ran",
                "findings": [
                    {"rule": "root-agent", "path": "task.toml", "message": "m"}
                ]
                * findings,
            },
        },
    }


class ChecksRunner:
    """One job, both agents; the tail's report lands in the job's output dir."""

    def __init__(
        self,
        root: Path,
        digest: str,
        *,
        nop: float | None = 0.0,
        oracle: float | None = 1.0,
        report: dict[str, Any] | None = None,
    ) -> None:
        """Score nop and oracle as given and write *report* where the tail would."""
        self._root = root
        self._digest = digest
        self._nop = nop
        self._oracle = oracle
        self.report = report if report is not None else _report()
        self.status_value = RunStatus.SUCCEEDED
        self.submissions: list[JobSpec] = []

    async def submit(self, spec: JobSpec) -> RunHandle:
        """Record the spec and write the report into the run's output folder."""
        self.submissions.append(spec)
        output_dir = self._root / str(spec.job_id)
        output_dir.mkdir(parents=True)
        if self.report:
            (output_dir / REPORT_FILE).write_text(json.dumps(self.report))
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref="4242",
            output_dir=output_dir,
            started_at=datetime.now(UTC),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        """Report the configured run status."""
        return handle.model_copy(update={"status": self.status_value})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        """Report the run cancelled."""
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Return nop and oracle trials at the configured rewards."""
        return job_result(
            [
                rung_trial("nop", self._nop, _lock_task_digest=self._digest),
                rung_trial("oracle", self._oracle, _lock_task_digest=self._digest),
            ]
        )


#: A Claude subscription token's shape, behind every `test:checks-` reference.
CHECKS_SECRET = "sk-ant-oat01-" + "A9x_Kd3" * 8


class _Secrets:
    """Material for the test credential; anything else is missing."""

    async def get(self, ref: str) -> str:
        """Resolve the checker credential's reference; any other ref is missing."""
        if ref.startswith("test:checks-"):
            return CHECKS_SECRET
        raise SecretNotFound(ref)


def make_service(session, runner, settings, *, storage=None) -> JobService:
    """A `JobService` on the test session whose secrets resolve the credential."""
    from dataclasses import replace

    from ge_core.adapters.factory import build_services
    from ge_core.config import Settings

    real = build_services(Settings())
    services = replace(
        real, storage=storage or real.storage, runner=runner, secrets=_Secrets()
    )

    class _Sessionmaker:
        """Hands the worker the test's own session."""

        def __call__(self):
            """Wrap the test session so the worker's close leaves it open."""
            return _NonClosingSession(session)

    return JobService(_Sessionmaker(), services, settings)


@pytest.fixture
def worker_settings() -> WorkerSettings:
    """Worker settings for these tests."""
    return WorkerSettings(poll_interval_seconds=0.01)


async def _claude_credential(session) -> None:
    """A verified Claude subscription credential for the contributor, saved as their
    checker pick as Settings' picker writes it."""
    credential = UserCredential(
        user_id=CONTRIBUTOR.user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="checks",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    session.add(
        UserPluginPick(
            user_id=CONTRIBUTOR.user_id,
            plugin="harbor-checks",
            role="checker",
            agent="claude-code",
            model="anthropic/claude-sonnet-5-5",
            picked_model="claude-sonnet-5-5",
            credential_id=credential.credential_id,
            agent_options={},
        )
    )
    await session.flush()


@pytest.fixture
async def checked_task(session, users, bundle_storage, tmp_path):
    """An ingested task whose author holds a verified Claude credential."""
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    await _claude_credential(session)
    return result.task


def _subject(task) -> _GateSubject:
    """The gate subject for *task*'s current version."""
    return _GateSubject(
        task_id=task.task_id,
        draft_revision_id=None,
        digest=task.digest,
        archive_digest=task.archive_digest,
        org=task.org,
        name=task.name,
    )


async def _docker_lane(gateway: str | None) -> tuple[dict, dict]:
    """The docker lane's admission of a task with no local images, as `resolve_sandbox`
    returns it (`_docker_frozen_images`): no kwargs and no hold."""
    return {}, {}


async def _press(session, task, service) -> JobSubmission:
    """Press Harbor checks on *task* as the contributor, on the docker lane."""
    queued = await enqueue_harbor_checks(
        session,
        _subject(task),
        submitted_by=CONTRIBUTOR.user_id,
        pressed_by=CONTRIBUTOR.user_id,
        meter=service._services.meter,
        environment="docker",
        admit=_docker_lane,
        pick=await own_checker_pick(session, CONTRIBUTOR.user_id),
        estimated_usd=0.75,
    )
    return queued.job


async def _run(session, task, runner, worker_settings, bundle_storage) -> JobSubmission:
    """Press once, then drive the worker until no gate job is pending."""
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    job = await _press(session, task, service)
    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    return job


async def test_one_press_queues_one_job_with_both_agents_and_the_tail(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """One press queues one job with both agents and the tail."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)

    job = await _press(session, checked_task, service)

    config = job.harbor_job_config
    assert [agent["name"] for agent in config["agents"]] == ["nop", "oracle"]
    assert config["n_concurrent_trials"] == 1
    assert config[CHECKS_CONFIG_KEY] == {
        "agent": "claude-code",
        "model": "claude-sonnet-5-5",
        "kwargs": {},
        "judge_needed": False,
        "pressed_by": CONTRIBUTOR.user_id,
    }
    assert job.kind == GATE_KIND and job.sandbox_graded_in_place
    assert job.credential_for(CredentialRole.AGENT) is not None
    gate_run = await session.get(ValidityGateRun, job.job_id)
    assert gate_run.rung is None and gate_run.task_id == checked_task.task_id
    assert (await session.get(HarborCheckRun, job.job_id)).passed is None


async def test_a_clean_run_passes_every_line_and_seals_one_job_evidence(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A clean run passes every line and seals one job evidence."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest)

    job = await _run(session, checked_task, runner, worker_settings, bundle_storage)

    run = await session.get(HarborCheckRun, job.job_id)
    await session.refresh(run)
    assert run.passed is True and run.report == runner.report
    gate = await session.get(ValidityGateResult, checked_task.task_id)
    await session.refresh(gate)
    assert gate.quality_check_passed is True
    assert gate.outcome is GateOutcome.PASSING
    history = await session.get(GateHistory, gate.evidence_history_id)
    rungs = list(
        await session.scalars(
            sa.select(GateHistoryRung).where(
                GateHistoryRung.history_id == history.history_id
            )
        )
    )
    assert {(r.rung, r.job_id) for r in rungs} == {
        (GateRung.NOP, job.job_id),
        (GateRung.ORACLE, job.job_id),
    }
    evidence = await resolve_frozen_gate_evidence(
        session, checked_task, gate.evidence_history_id
    )
    assert evidence.history_id == history.history_id
    assert {rung.rung for rung in evidence.rungs} == {GateRung.NOP, GateRung.ORACLE}

    card = await harbor_checks_card(session, task_id=checked_task.task_id)
    assert card.state == "passed"
    assert [(line.number, line.passed) for line in card.lines] == [
        (1, True),
        (2, True),
        (3, True),
        (4, True),
        (5, True),
    ]


async def test_the_task_reads_gate_rungs_name_the_run_while_queued_and_once_recorded(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The footer strip reads `rungs`: a Harbor checks run is one job for all three."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    job_id = (await _press(session, checked_task, service)).job_id
    task_id = checked_task.task_id

    queued = await read_task_validity_gate(session, task_id)
    assert [(r.rung, r.status, r.job_id) for r in queued.rungs] == [
        ("nop", "pending", job_id),
        ("oracle", "pending", job_id),
        ("check", "pending", job_id),
    ]

    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    session.expire_all()
    recorded = await read_task_validity_gate(session, task_id)
    assert [(r.rung, r.status, r.job_id) for r in recorded.rungs] == [
        ("nop", "pass", job_id),
        ("oracle", "pass", job_id),
        ("check", "pass", job_id),
    ]
    assert {r.environment for r in recorded.rungs} == {"docker"}


async def test_a_lint_finding_keeps_the_button_live_without_blocking_submission(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A lint finding keeps the button live without blocking submission."""
    runner = ChecksRunner(
        tmp_path / "out", checked_task.digest, report=_report(findings=2)
    )

    job = await _run(session, checked_task, runner, worker_settings, bundle_storage)

    card = await harbor_checks_card(session, task_id=checked_task.task_id)
    assert card.state == "failed_lines"
    assert card.lines[4].passed is False and card.lines[4].result == "2 findings"
    gate = await session.get(ValidityGateResult, checked_task.task_id)
    await session.refresh(gate)
    assert gate.outcome is GateOutcome.PASSING
    assert (await session.get(HarborCheckRun, job.job_id)).passed is False


async def test_a_failed_check_line_fails_the_gate_check(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A failed check line fails the gate check."""
    runner = ChecksRunner(
        tmp_path / "out", checked_task.digest, report=_report(check="fail")
    )

    await _run(session, checked_task, runner, worker_settings, bundle_storage)

    gate = await session.get(ValidityGateResult, checked_task.task_id)
    await session.refresh(gate)
    assert gate.quality_check_passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    assert gate.evidence_history_id is None


async def test_a_cancelled_rerun_leaves_the_last_check_verdict_standing(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A rerun re-judges the check only when it answers; a cancel must not erase
    the verdict the last run recorded for these same bytes."""
    runner = ChecksRunner(
        tmp_path / "out", checked_task.digest, report=_report(findings=2)
    )
    await _run(session, checked_task, runner, worker_settings, bundle_storage)
    runner.status_value = RunStatus.CANCELLED

    second = await _run(session, checked_task, runner, worker_settings, bundle_storage)

    gate = await session.get(ValidityGateResult, checked_task.task_id)
    await session.refresh(gate)
    assert (await session.get(JobSubmission, second.job_id)).status is (
        RunStatus.CANCELLED
    )
    assert gate.quality_check_passed is True
    assert gate.outcome is GateOutcome.PASSING


async def test_a_run_cancelled_before_launch_writes_its_card_row(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Open pages follow `harbor_check_runs`, so a cancel before launch must write the
    row too; before, it acked the job and left the card's row running."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    job = await _press(session, checked_task, service)
    await request_job_cancellation(session, job)
    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break

    run = await session.get(HarborCheckRun, job.job_id)
    await session.refresh(run)
    assert (await session.get(JobSubmission, job.job_id)).status is RunStatus.CANCELLED
    assert run.recorded_at is not None and run.passed is False


async def test_a_cancelled_reruns_check_rung_reads_void_not_the_last_verdict(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A cancelled run answered no check, as its nop and oracle read void; before, its
    check rung showed the earlier run's pass under the cancelled job's id."""
    runner = ChecksRunner(
        tmp_path / "out", checked_task.digest, report=_report(findings=2)
    )
    first = await _run(session, checked_task, runner, worker_settings, bundle_storage)
    # Presses commit apart in production; one test transaction gives both one `now()`.
    for table in (ValidityGateRun, HarborCheckRun):
        stamp = table.requested_at if table is ValidityGateRun else table.created_at
        await session.execute(
            sa.update(table)
            .where(table.job_id == first.job_id)
            .values({stamp: stamp - sa.text("interval '1 minute'")})
        )
    runner.status_value = RunStatus.CANCELLED
    second = await _run(session, checked_task, runner, worker_settings, bundle_storage)
    job_id, task_id = second.job_id, checked_task.task_id
    session.expire_all()

    read = await read_task_validity_gate(session, task_id)

    assert read is not None and read.rungs is not None
    assert {(r.rung, r.status, r.job_id) for r in read.rungs} == {
        (rung, "void", job_id) for rung in ("nop", "oracle", "check")
    }


async def test_a_press_while_a_ladder_run_is_going_is_refused(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Both runs write one gate projection, so the ladder's own one-run rule holds
    both ways; before, the press queued beside the live nop rung."""
    service = make_service(
        session,
        ChecksRunner(tmp_path / "out", checked_task.digest),
        worker_settings,
        storage=bundle_storage,
    )
    await enqueue_gate_run_idempotent(
        session,
        checked_task,
        meter=service._services.meter,
        submitted_by=CONTRIBUTOR.user_id,
    )

    with pytest.raises(HarborChecksRefused, match="nop"):
        await _press(session, checked_task, service)


async def test_the_report_is_scrubbed_of_the_jobs_own_opaque_credential(
    session, checked_task, bundle_storage, worker_settings, tmp_path, monkeypatch
) -> None:
    """A checked task can make the checker echo the presser's credential, and its author
    reads the card; before, only shape scrubbing ran, so an opaque value was kept."""
    opaque = "q7Rv2LmX9pTz4WcN8bKd3HsY6fJa1GeU"
    monkeypatch.setattr(sys.modules[__name__], "CHECKS_SECRET", opaque)
    report = _report()
    report["steps"]["check"]["checks"]["verifiable"]["explanation"] = f"saw {opaque}"
    runner = ChecksRunner(tmp_path / "out", checked_task.digest, report=report)

    job = await _run(session, checked_task, runner, worker_settings, bundle_storage)

    run = await session.get(HarborCheckRun, job.job_id)
    await session.refresh(run)
    assert run.recorded_at is not None
    assert opaque not in json.dumps(run.report)


async def test_a_rerun_whose_check_fails_seals_nothing_on_the_last_runs_pass(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The last run's check pass must not seal the next run's nop and oracle."""
    runner = ChecksRunner(
        tmp_path / "out", checked_task.digest, report=_report(findings=2)
    )
    await _run(session, checked_task, runner, worker_settings, bundle_storage)
    runner.report = _report(check="fail")

    second = await _run(session, checked_task, runner, worker_settings, bundle_storage)

    gate = await session.get(ValidityGateResult, checked_task.task_id)
    await session.refresh(gate)
    assert gate.quality_check_passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED
    sealed = await session.scalar(
        sa.select(GateHistoryRung.job_id).where(GateHistoryRung.job_id == second.job_id)
    )
    assert sealed is None


async def test_a_drafts_run_records_its_check_line_and_seals_the_revision(
    session, users, bundle_storage, worker_settings, tmp_path
) -> None:
    """The draft path in the route's order; its check pass must name this job, as the
    revision's constraint requires, and its passing gate seals the evidence."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, CONTRIBUTOR, org="runtime", name="checks-draft"
    )
    await _claude_credential(session)
    revision_id = draft.current_revision_id
    await seed_draft_gate_projection(
        session, bundle_storage, CONTRIBUTOR, draft.draft_id, revision_id
    )
    subject = await locked_draft_subject(
        session, CONTRIBUTOR, draft.draft_id, revision_id
    )
    runner = ChecksRunner(tmp_path / "out", subject.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    queued = await enqueue_harbor_checks(
        session,
        subject,
        submitted_by=CONTRIBUTOR.user_id,
        pressed_by=CONTRIBUTOR.user_id,
        meter=service._services.meter,
        environment="docker",
        admit=_docker_lane,
        pick=await own_checker_pick(session, CONTRIBUTOR.user_id),
        estimated_usd=0.75,
    )
    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break

    gate = await session.get(DraftRevisionGateResult, revision_id)
    await session.refresh(gate)
    assert gate.quality_check_passed is True
    assert gate.harbor_checks_job_id == queued.job.job_id
    assert gate.passed and gate.evidence_history_id is not None
    card = await harbor_checks_card(session, draft_revision_id=revision_id)
    assert card.state == "passed"


async def test_a_drafts_new_ladder_drops_the_harbor_runs_check_job(
    session, users, bundle_storage, worker_settings, tmp_path
) -> None:
    """A ladder started after a Harbor pass re-judges the check, so the projection stops
    naming the Harbor run; before, its id stayed beside the cleared verdict."""
    draft = await create_or_resume_new_draft(
        session, bundle_storage, CONTRIBUTOR, org="runtime", name="ladder-after-checks"
    )
    await _claude_credential(session)
    revision_id = draft.current_revision_id
    await seed_draft_gate_projection(
        session, bundle_storage, CONTRIBUTOR, draft.draft_id, revision_id
    )
    subject = await locked_draft_subject(
        session, CONTRIBUTOR, draft.draft_id, revision_id
    )
    runner = ChecksRunner(tmp_path / "out", subject.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_harbor_checks(
        session,
        subject,
        submitted_by=CONTRIBUTOR.user_id,
        pressed_by=CONTRIBUTOR.user_id,
        meter=service._services.meter,
        environment="docker",
        admit=_docker_lane,
        pick=await own_checker_pick(session, CONTRIBUTOR.user_id),
        estimated_usd=0.75,
    )
    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    gate = await session.get(DraftRevisionGateResult, revision_id)
    await session.refresh(gate)
    assert gate.harbor_checks_job_id is not None
    # A ladder's nop rung on the same revision, as a Run gate press records it.
    nop = JobSubmission(
        kind=GATE_KIND, harbor_job_config={}, status=RunStatus.FAILED, env=[]
    )
    session.add(nop)
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=nop.job_id,
            draft_revision_id=revision_id,
            digest=subject.digest,
            rung=GateRung.NOP,
        )
    )
    await session.flush()

    await record_gate_result(session, nop.job_id, run_status=RunStatus.FAILED)

    await session.refresh(gate)
    assert gate.quality_check_passed is False
    assert gate.quality_check_job_id is None
    assert gate.harbor_checks_job_id is None


async def test_a_drafts_harbor_pass_drops_the_ladders_earlier_check_job(
    session, users, bundle_storage, worker_settings, tmp_path
) -> None:
    """A Harbor checks pass is the revision's check verdict; before, the projection kept
    naming the ladder's earlier check job, so the draft read paired it with that job."""
    from ge_api.db.tables import DraftQualityCheckRun
    from ge_api.services.authoring import _quality_state

    draft = await create_or_resume_new_draft(
        session, bundle_storage, CONTRIBUTOR, org="runtime", name="checks-after-ladder"
    )
    await _claude_credential(session)
    revision_id = draft.current_revision_id
    await seed_draft_gate_projection(
        session, bundle_storage, CONTRIBUTOR, draft.draft_id, revision_id
    )
    subject = await locked_draft_subject(
        session, CONTRIBUTOR, draft.draft_id, revision_id
    )
    # As a ladder leaves it: a recorded oracle rung and the check job it chained.
    oracle = JobSubmission(
        kind=GATE_KIND, harbor_job_config={}, status=RunStatus.SUCCEEDED, env=[]
    )
    quality = JobSubmission(
        kind=GATE_KIND, harbor_job_config={}, status=RunStatus.SUCCEEDED, env=[]
    )
    session.add_all([oracle, quality])
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=oracle.job_id,
            draft_revision_id=revision_id,
            digest=subject.digest,
            rung=GateRung.ORACLE,
        )
    )
    await session.flush()
    session.add(
        DraftQualityCheckRun(
            job_id=quality.job_id,
            revision_id=revision_id,
            digest=subject.digest,
            predecessor_oracle_job_id=oracle.job_id,
            harbor_version="0.25.0",
            agent="claude-code",
            model="claude-sonnet-4-6",
            rubric_digest=subject.digest,
            prompt_digest=subject.digest,
            output_digest=subject.digest,
        )
    )
    await session.flush()
    gate = await session.get(DraftRevisionGateResult, revision_id)
    gate.quality_check_job_id = quality.job_id
    await session.flush()
    runner = ChecksRunner(tmp_path / "out", subject.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    queued = await enqueue_harbor_checks(
        session,
        subject,
        submitted_by=CONTRIBUTOR.user_id,
        pressed_by=CONTRIBUTOR.user_id,
        meter=service._services.meter,
        environment="docker",
        admit=_docker_lane,
        pick=await own_checker_pick(session, CONTRIBUTOR.user_id),
        estimated_usd=0.75,
    )
    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break

    await session.refresh(gate)
    assert gate.quality_check_passed is True
    assert gate.harbor_checks_job_id == queued.job.job_id
    assert gate.quality_check_job_id is None
    assert await _quality_state(session, gate) == (None, ())


async def test_a_listed_tasks_draft_passed_by_harbor_checks_is_submitted_and_approved(
    client, session, users, bundle_storage, worker_settings, tmp_path
) -> None:
    """Review takes the Harbor-checks job as the revision's check evidence, as
    eligibility does; before, submitting the passed revision was refused with 409."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent", name="runtime/checks-listed"),
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await session.flush()
    draft = await create_or_resume_draft(
        session, bundle_storage, CONTRIBUTOR, parent.task_id
    )
    draft = await write_draft_file(
        session,
        bundle_storage,
        CONTRIBUTOR,
        draft.draft_id,
        "instruction.md",
        (tmp_path / "parent" / "instruction.md").read_text() + "One more step.\n",
        expected_revision=draft.current_revision_id,
    )
    await _claude_credential(session)
    await seed_draft_gate_projection(
        session, bundle_storage, CONTRIBUTOR, draft.draft_id, draft.current_revision_id
    )
    subject = await locked_draft_subject(
        session, CONTRIBUTOR, draft.draft_id, draft.current_revision_id
    )
    service = make_service(
        session,
        ChecksRunner(tmp_path / "out", subject.digest),
        worker_settings,
        storage=bundle_storage,
    )
    await enqueue_harbor_checks(
        session,
        subject,
        submitted_by=CONTRIBUTOR.user_id,
        pressed_by=CONTRIBUTOR.user_id,
        meter=service._services.meter,
        environment="docker",
        admit=_docker_lane,
        pick=await own_checker_pick(session, CONTRIBUTOR.user_id),
        estimated_usd=0.75,
    )
    for _ in range(3):
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    gate = await session.get(DraftRevisionGateResult, draft.current_revision_id)
    await session.refresh(gate)
    assert gate.passed and gate.quality_check_job_id is None

    _, approved = await _submit_claim_and_approve(client, session, users, draft)

    assert approved.status_code == 201, approved.text


async def test_a_run_whose_tail_wrote_nothing_reads_its_steps_as_not_run(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A run whose tail wrote nothing reads its steps as not run."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest, report={})

    await _run(session, checked_task, runner, worker_settings, bundle_storage)

    card = await harbor_checks_card(session, task_id=checked_task.task_id)
    assert card.state == "failed_lines"
    assert [(line.step, line.passed, line.result) for line in card.lines[2:]] == [
        ("analyze", False, "not run"),
        ("check", False, "not run"),
        ("lint", False, "not run"),
    ]


async def test_pressing_while_a_run_is_going_returns_that_run(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Pressing while a run is going returns that run."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)

    first = await _press(session, checked_task, service)
    second = await _press(session, checked_task, service)

    assert second.job_id == first.job_id
    card = await harbor_checks_card(session, task_id=checked_task.task_id)
    assert card.state == "running"
    assert {line.passed for line in card.lines} == {None}


async def test_a_version_whose_every_line_passed_refuses_another_run(
    session, checked_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A version whose every line passed refuses another run."""
    runner = ChecksRunner(tmp_path / "out", checked_task.digest)
    await _run(session, checked_task, runner, worker_settings, bundle_storage)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)

    with pytest.raises(HarborChecksRefused, match="every line already passed"):
        await _press(session, checked_task, service)


async def test_a_presser_without_a_saved_pick_is_refused(
    session, users, bundle_storage, worker_settings, tmp_path
) -> None:
    """A presser with no saved checker pick is refused: nothing runs on a default."""
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    runner = ChecksRunner(tmp_path / "out", result.task.digest)
    service = make_service(session, runner, worker_settings, storage=bundle_storage)

    with pytest.raises(HarborChecksRefused, match="in Settings, Plugins"):
        await _press(session, result.task, service)


async def test_worker_continuations_pass_image_liveness(monkeypatch) -> None:
    """A task the worker queues later gets the same liveness probe as the press."""
    from contextlib import asynccontextmanager

    from ge_worker.service import JobService

    probe = object()
    seen: list[object] = []

    async def advance(*_args, **kwargs):
        """Capture the liveness the job-ended path forwards."""
        seen.append(kwargs["runtime"].image_liveness)
        return 0

    async def reconcile(*_args, **kwargs):
        """Capture the liveness the reconcile path forwards."""
        factory = kwargs.get("runtime_factory")
        runtime = await factory() if factory is not None else kwargs["runtime"]
        seen.append(runtime.image_liveness)
        return 0

    @asynccontextmanager
    async def open_session():
        """Yield a session whose commit the continuation calls."""

        class _Rows:
            """The stand-in session."""

            async def commit(self) -> None:
                """The continuation commits after it moves the sweep."""
                return None

        yield _Rows()

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.advance_harbor_check_sweep", advance
    )
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.reconcile_harbor_check_sweeps",
        reconcile,
    )
    monkeypatch.setattr(
        "ge_worker.service.image_liveness_from_settings", lambda *_a, **_k: probe
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: object())
    worker = object.__new__(JobService)
    worker._services = type("Settings", (), {"settings": object()})()
    worker._model_catalogs = object()
    worker._sessionmaker = open_session

    async def fake_registry():
        """Skip DB snapshot lookups inside the liveness-forwarding unit test."""
        return None

    monkeypatch.setattr(worker, "_harness_registry", fake_registry)

    await worker._advance_harbor_check_sweep(None, uuid4())
    await worker.continue_harbor_check_sweeps()

    assert seen == [probe, probe]


async def test_idle_continue_harbor_check_sweeps_does_not_read_registry(
    monkeypatch,
) -> None:
    """Idle sweep reconciliation passes do not read or rebuild the harness registry."""
    from contextlib import asynccontextmanager

    from ge_worker.service import JobService

    registry_calls = 0

    class _EmptyResult:
        """Minimal empty SQLAlchemy execute() result for idle reconcile."""

        def all(self) -> list[object]:
            """Return zero ready sweep rows."""
            return []

    class _IdleSession:
        """Session returning zero ready sweeps on reconcile query."""

        async def execute(self, *_args, **_kwargs) -> _EmptyResult:
            """Return empty ready-sweep rows."""
            return _EmptyResult()

        async def scalars(self, *_args, **_kwargs) -> list[object]:
            """Return empty stranded cancelled-job ids."""
            return []

        async def commit(self) -> None:
            """Commit the idle read."""
            return None

    @asynccontextmanager
    async def open_session():
        """Yield an idle session."""
        yield _IdleSession()

    async def fail_registry():
        """Record any unwanted registry read on an idle pass."""
        nonlocal registry_calls
        registry_calls += 1
        return None

    worker = object.__new__(JobService)
    worker._services = type("Services", (), {"settings": object()})()
    worker._model_catalogs = object()
    worker._sessionmaker = open_session
    monkeypatch.setattr(worker, "_harness_registry", fail_registry)

    assert await worker.continue_harbor_check_sweeps() == 0
    assert registry_calls == 0
