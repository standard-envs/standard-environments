"""Human-review output remains visible without contributing quality scores."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_attempt_outcome_ingest import _trial_result
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _digest, _group, _trial

from ge_api.db.tables import JobOutcome, Task, Trial, TrialOutcome, TrialReward
from ge_api.services.bundles import BundleError, ingest_bundle, parse_bundle
from ge_api.services.gate import _read_rung
from ge_api.services.jobs import JobSubmissionRefused, submit_task_job, task_job_config
from ge_api.services.regrade import config_regrade_reasons
from ge_api.services.results import ingest_trial_result
from ge_api.services.runs import best_reward_summary, trial_reward_summaries
from ge_api.services.score_projection import project_family
from ge_api.services.trial_policy import complete_grade, counted_trial
from ge_api.services.trial_projection import attach_evaluation_modes, trial_read
from ge_api.testing import write_bundle
from ge_core.evaluation import EVALUATION_MODE_KEY, EvaluationMode
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CostMeter

HUMAN = EvaluationMode.HUMAN_PREFERENCE
PRINCIPAL = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)


async def _human_trial(session, *, integrity=1.0, reward=None):
    """A result shaped like immutable task ingestion and a platform launch write it."""
    benchmark, _ = await _benchmark(session, 0)
    task = Task(
        org=OWNER,
        name=f"writing-{uuid4().hex[:8]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Writing candidate",
        evaluation_mode=HUMAN,
    )
    session.add(task)
    await session.flush()
    group = await _group(session, benchmark, [task])
    job, trial = await _trial(
        session, group, task, reward=reward, cost=0.25, tokens=(100, 20, 50)
    )
    job.harbor_job_config = {EVALUATION_MODE_KEY: HUMAN.value}
    trial.harbor_payload = {**trial.harbor_payload, EVALUATION_MODE_KEY: HUMAN.value}
    session.add_all(
        [
            TrialReward(
                trial_id=trial.trial_id,
                dimension="output_integrity",
                value=integrity,
                status="scored",
            ),
            TrialReward(
                trial_id=trial.trial_id,
                dimension="continue",
                value=0.0,
                status="scored",
            ),
            TrialReward(
                trial_id=trial.trial_id,
                dimension="round-1/output_integrity",
                value=1.0,
                status="scored",
            ),
        ]
    )
    await session.flush()
    return task, job, trial


async def test_ingestion_and_launch_freeze_supported_mode(
    session, users, bundle_storage, tmp_path
):
    """The task index and launch retain the immutable bundle mode."""
    root = write_bundle(tmp_path / "task", name=f"{OWNER}/writing")
    with (root / "task.toml").open("a") as stream:
        stream.write('\n[metadata.ge]\nevaluation_mode = "human_preference"\n')
    assert parse_bundle(root).evaluation_mode == HUMAN
    result = await ingest_bundle(session, bundle_storage, PRINCIPAL, root)
    assert result.task.evaluation_mode == HUMAN
    assert task_job_config(result.task, agents=["nop"])[EVALUATION_MODE_KEY] == HUMAN


def test_unsupported_mode_is_rejected_at_ingestion(tmp_path):
    """A misspelled mode cannot silently become a scored task."""
    root = write_bundle(tmp_path / "task")
    with (root / "task.toml").open("a") as stream:
        stream.write('\n[metadata.ge]\nevaluation_mode = "human_preferences"\n')
    with pytest.raises(BundleError, match="evaluation_mode"):
        parse_bundle(root)


@pytest.mark.parametrize("integrity", [0.0, 1.0])
async def test_server_gate_uses_exact_root_integrity(session, users, integrity):
    """Server gate extraction selects root integrity despite step/control scores."""
    _, _, trial = await _human_trial(session, integrity=integrity)
    result = await _read_rung(session, trial)
    assert result.reward == integrity
    assert result.exceptions == 0


async def test_integrity_is_never_quality_or_leaderboard_evidence(session, users):
    """Accidental primary rewards cannot make human output quality-scored."""
    task, job, trial = await _human_trial(session, reward=1.0)
    assert await session.scalar(
        sa.select(complete_grade()).where(type(trial).trial_id == trial.trial_id)
    )
    assert not await session.scalar(
        sa.select(counted_trial()).where(type(trial).trial_id == trial.trial_id)
    )
    assert await trial_reward_summaries(session, [trial.trial_id]) == {}
    summary = best_reward_summary()
    assert (
        await session.scalar(
            sa.select(summary.c.best_reward).where(summary.c.job_id == job.job_id)
        )
        is None
    )
    await project_family(session, task.org, task.name)
    outcome = await session.get(TrialOutcome, trial.trial_id)
    assert not outcome.eligible
    assert outcome.outcome_class == "unscored"
    assert outcome.score_reward is None and outcome.display_reward is None
    assert outcome.solved is None
    assert outcome.cost_usd == 0.25
    stored_job = await session.get(JobOutcome, (job.job_id, task.org, task.name))
    assert not stored_job.eligible and stored_job.best_display_reward is None
    assert stored_job.solved is None
    read = trial_read(trial, PRINCIPAL)
    await attach_evaluation_modes(session, [read])
    assert read.evaluation_mode == HUMAN and read.review_status == "ready"
    assert read.reward is None and read.solved is None and read.n_input_tokens == 100


async def test_failed_integrity_and_verifier_errors_remain_visible(session, users):
    """Technical failure and verifier exception never acquire ready status."""
    _, _, trial = await _human_trial(session, integrity=0.0)
    read = trial_read(trial, PRINCIPAL)
    await attach_evaluation_modes(session, [read])
    assert read.review_status == "invalid"
    trial.exception_type = "RuntimeError"
    await session.flush()
    read = trial_read(trial, PRINCIPAL)
    await attach_evaluation_modes(session, [read])
    assert read.review_status == "failed"


def test_single_step_human_task_requires_verification_during_execution():
    """A separate verifier still runs in the agent phase for this evaluation mode."""
    config = {
        "metadata": {"ge": {"evaluation_mode": HUMAN}},
        "verifier": {"environment_mode": "separate"},
    }
    assert config_regrade_reasons(config) == [
        "human_preference requires verification in the agent phase"
    ]


async def test_human_launch_refuses_verification_disabled_phase(session):
    """Submit refuses a disabled verifier before credentials or spend."""
    task = Task(evaluation_mode=HUMAN)
    meter = AsyncMock(spec=CostMeter)
    with pytest.raises(JobSubmissionRefused, match="verification in the agent phase"):
        await submit_task_job(
            session,
            task,
            meter=meter,
            model_catalogs=[],
            agents=["nop"],
            environment="gcpbatch",
        )


@pytest.mark.parametrize(
    "mode,forged", [("human_preference", "scored"), ("scored", "human_preference")]
)
async def test_ingestion_overwrites_untrusted_mode_marker(session, users, mode, forged):
    """Ingestion overrides a forged result mode using the immutable task."""
    task = Task(
        org=OWNER,
        name=f"stamp-{uuid4().hex[:8]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        contributor_id=OWNER,
        title="Mode stamp",
        evaluation_mode=mode,
    )
    session.add(task)
    await session.flush()
    trial_id = uuid4()
    payload = _trial_result(trial_id, usage=10, rewards={"output_integrity": 1.0})
    payload["_lock_task_digest"] = task.digest
    payload[EVALUATION_MODE_KEY] = forged
    await ingest_trial_result(session, payload, submitted_by=OWNER)
    trial = await session.get(Trial, trial_id)
    assert trial.task_id == task.task_id
    assert trial.harbor_payload.get(EVALUATION_MODE_KEY, "scored") == mode


async def test_human_timeout_never_synthesizes_primary_quality_reward(session, users):
    """Human timeouts cannot become synthetic primary quality zeros."""
    task = Task(
        org=OWNER,
        name=f"timeout-{uuid4().hex[:8]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        contributor_id=OWNER,
        title="Timed out candidate",
        evaluation_mode=HUMAN,
    )
    session.add(task)
    await session.flush()
    trial_id = uuid4()
    payload = _trial_result(trial_id, usage=10, rewards={})
    payload["_lock_task_digest"] = task.digest
    payload["exception_info"] = {"exception_type": "AgentTimeoutError"}
    await ingest_trial_result(session, payload, submitted_by=OWNER)
    trial = await session.get(Trial, trial_id)
    assert trial.exception_type == "AgentTimeoutError"
    assert not await session.scalar(
        sa.select(TrialReward.trial_id).where(
            TrialReward.trial_id == trial_id, TrialReward.dimension == "reward"
        )
    )


async def test_terminal_human_output_is_visible_without_quality_eligibility(
    session, users
):
    """Task history retains a failed technical candidate and its exact status."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_api.services.runs import RunRowSeed, _review_statuses
    from ge_api.services.trial_policy import completed_output_run
    from ge_core.ports.runner import RunStatus

    task, job, trial = await _human_trial(session, integrity=0.0)
    stats = await session.get(Job, job.job_id)
    seed = RunRowSeed(
        job=job,
        task=task,
        stats=stats,
        dataset=None,
        best_reward=None,
        can_retry_agent=False,
    )
    assert await _review_statuses(session, [seed], [trial.trial_id]) == {
        job.job_id: "invalid"
    }
    job.status = RunStatus.FAILED
    await session.flush()
    assert await session.scalar(
        sa.select(completed_output_run()).where(JobSubmission.job_id == job.job_id)
    )
    assert await _review_statuses(session, [seed], [trial.trial_id]) == {
        job.job_id: "failed"
    }


async def test_mixed_benchmark_preserves_scored_quality_denominator(session, users):
    """Human inventory neither contributes a quality score nor blocks scored rounds."""
    from ge_api.services.custom_benchmark_run_scores import custom_benchmark_rounds
    from ge_api.services.evaluation_policy import quality_members

    task, _, _ = await _human_trial(session)
    benchmark, scored = await _benchmark(session, 1)
    group = await _group(session, benchmark, [scored[0], task])
    await _trial(session, group, scored[0], reward=0.5)
    await project_family(session, scored[0].org, scored[0].name)
    page = await custom_benchmark_rounds(
        session, benchmark, PRINCIPAL, limit=10, offset=0
    )
    assert len(page.rows) == 1
    assert page.rows[0].complete and page.rows[0].task_count == 1
    assert page.rows[0].score == 0.5
    assert await quality_members(
        session,
        {str(task.task_id): task.digest, str(scored[0].task_id): scored[0].digest},
    ) == {
        str(scored[0].task_id): scored[0].digest,
    }


async def test_quality_members_preserves_uuid_keys_and_family_values(session, users):
    """Filter human tasks without changing UUID keys or their selected families."""
    from ge_api.services.evaluation_policy import quality_members

    human, _, _ = await _human_trial(session)
    _, scored = await _benchmark(session, 1)
    members = {
        human.task_id: (human.org, human.name),
        scored[0].task_id: (scored[0].org, scored[0].name),
    }

    assert await quality_members(session, members) == {
        scored[0].task_id: (scored[0].org, scored[0].name),
    }


async def test_trials_list_serializes_human_review_status_and_suppresses_quality(
    client, session, users
):
    """The list response preserves review readiness and hides human quality scores."""
    from ge_api.testing import as_user

    task, _, trial = await _human_trial(session, reward=1.0)

    response = await client.get(
        f"/trials?task_id={task.task_id}", headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    [row] = response.json()["items"]
    assert row["trial_id"] == str(trial.trial_id)
    assert row["evaluation_mode"] == "human_preference"
    assert row["review_status"] == "ready"
    assert row["reward"] is None
    assert row["reward_dimension"] is None
    assert row["solved"] is None


async def test_standalone_draft_launch_rejects_malformed_mode(
    client, session, users, bundle_storage
):
    """Malformed mode in retained draft bytes produces a 422 before any paid launch."""
    from test_run_groups_drafts import FILES, _draft
    from test_run_groups_drafts import _benchmark as draft_benchmark

    from ge_api.db.tables import JobSubmission
    from ge_api.testing import as_user

    _, tasks = await draft_benchmark(session, bundle_storage, 1)
    revision = await _draft(
        session,
        bundle_storage,
        tasks[0],
        {
            "task.toml": FILES["task.toml"]
            + b'\n[metadata.ge]\nevaluation_mode = "typo"\n',
        },
    )
    response = await client.post(
        "/jobs",
        headers=as_user(OWNER),
        json={
            "draft_id": str(revision.draft_id),
            "expected_revision_id": str(revision.revision_id),
            "agents": ["nop"],
            "sandbox": {"provider": "docker"},
        },
    )
    assert response.status_code == 422, response.text
    assert "evaluation_mode" in response.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_group_draft_cannot_change_immutable_task_mode(
    client, session, users, bundle_storage
):
    """A human draft must become its own task version before replacing a scored slot."""
    from test_run_groups_drafts import FILES, _draft, _pick, _request
    from test_run_groups_drafts import _benchmark as draft_benchmark

    from ge_api.db.tables import JobSubmission
    from ge_api.testing import as_user

    benchmark_id, tasks = await draft_benchmark(session, bundle_storage, 1)
    revision = await _draft(
        session,
        bundle_storage,
        tasks[0],
        {
            "task.toml": FILES["task.toml"]
            + b'\n[metadata.ge]\nevaluation_mode = "human_preference"\n',
        },
    )
    response = await client.post(
        "/run-groups",
        headers=as_user(OWNER),
        json=_request(
            benchmark_id,
            uuid4().hex,
            {str(tasks[0].task_id): _pick(revision)},
        ),
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"draft of task {tasks[0].task_id} changes task.toml, which "
        "decide the images it runs, so the task's admission does not cover "
        "it; run it as its own task"
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


def test_run_group_aggregates_never_present_integrity_as_quality():
    """Raw Harbor integrity aggregates and pass@k stay out of quality projections."""
    from dataclasses import replace

    from ge_api.services.run_groups import RetainedJobProjection, _harbor_aggregates

    human = RetainedJobProjection(
        group_id=uuid4(),
        task_id=uuid4(),
        job_id=uuid4(),
        cost_usd=0.25,
        started_at=None,
        finished_at=None,
        evaluation_mode=HUMAN,
        harbor_evals={"writing": {"metrics": [{"mean": 1.0}], "pass_at_k": {"1": 1.0}}},
    )
    scored = replace(human, evaluation_mode=EvaluationMode.SCORED, job_id=uuid4())
    aggregates = _harbor_aggregates([human, scored])
    assert len(aggregates) == 1 and aggregates[0].job_id == scored.job_id
    assert aggregates[0].metrics == [{"mean": 1.0}]
    assert aggregates[0].pass_at_k == {"1": 1.0}
    assert human.cost_usd == 0.25


async def test_remote_gate_preserves_human_verification(
    session, users, bundle_storage, tmp_path
):
    """Gate preparation preserves verification before building the remote spec."""
    from ge_api.db.tables import JobSubmission, ValidityGateRun
    from ge_api.services.gate import GATE_KIND, gate_job_config, prepare_gate_run
    from ge_core.bundle import task_reference
    from ge_core.models.task import GateRung
    from ge_core.ports.runner import RunStatus

    root = write_bundle(tmp_path / "task", name=f"{OWNER}/remote-gate")
    with (root / "task.toml").open("a") as stream:
        stream.write('\n[metadata.ge]\nevaluation_mode = "human_preference"\n')
    result = await ingest_bundle(session, bundle_storage, PRINCIPAL, root)
    task = result.task
    assert task.archive_digest is not None
    job = JobSubmission(
        job_id=uuid4(),
        kind=GATE_KIND,
        submitted_by=OWNER,
        environment="gcpbatch",
        sandbox_images=[],
        sandbox_gpus=[],
        status=RunStatus.PENDING,
        harbor_job_config=gate_job_config(
            task_reference(task.archive_digest), GateRung.NOP
        ),
    )
    session.add(job)
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=job.job_id,
            task_id=task.task_id,
            digest=task.digest,
            rung=GateRung.NOP,
        )
    )
    await session.flush()
    await prepare_gate_run(
        session, job, storage=bundle_storage, bundle_root=tmp_path / "bundles"
    )
    assert job.harbor_job_config[EVALUATION_MODE_KEY] == HUMAN
    assert job.sandbox_graded_in_place
    assert job.environment_kwargs["graded_in_place"]


async def test_cancelled_run_retains_finished_human_output_without_quality(
    session, users
):
    """Cancellation retains human artifacts and cost without quality evidence."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services.trial_policy import completed_output_run
    from ge_core.ports.runner import RunStatus

    _, job, trial = await _human_trial(session)
    job.status = RunStatus.CANCELLED
    trial.artifacts_digest = _digest("retained-cancelled-human-output")
    trial.harbor_payload = {
        **trial.harbor_payload,
        "_ge_evidence_authority": "absent",
        "agent_result": {"n_input_tokens": 100, "n_output_tokens": 50},
    }
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    await session.flush()
    assert await session.scalar(
        sa.select(completed_output_run()).where(JobSubmission.job_id == job.job_id)
    )
    assert not await session.scalar(
        sa.select(counted_trial()).where(Trial.trial_id == trial.trial_id)
    )
    assert await trial_reward_summaries(session, [trial.trial_id]) == {}
    assert trial.artifacts_digest == _digest("retained-cancelled-human-output")
    assert trial.cost_usd == 0.25


async def test_cancelled_scored_run_remains_outside_completed_output_history(
    session, users
):
    """Ordinary cancelled scored runs stay outside completed output history."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services.trial_policy import completed_output_run
    from ge_core.ports.runner import RunStatus

    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=1.0)
    job.status = RunStatus.CANCELLED
    trial.artifacts_digest = _digest("retained-cancelled-scored-output")
    trial.harbor_payload = {**trial.harbor_payload, "_ge_evidence_authority": "absent"}
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    await session.flush()
    assert not await session.scalar(
        sa.select(completed_output_run()).where(JobSubmission.job_id == job.job_id)
    )


@pytest.mark.parametrize("mode", [HUMAN, EvaluationMode.SCORED])
async def test_mapped_mean_and_solved_apply_only_to_scored_tasks(session, users, mode):
    """Mapped means and pass verdicts stay scored-only when the raw rewards match."""
    from test_reward_map_projection import _dimensions, _enroll

    if mode == HUMAN:
        task, job, trial = await _human_trial(session, reward=1.0)
    else:
        benchmark, tasks = await _benchmark(session, 1)
        task = tasks[0]
        group = await _group(session, benchmark, tasks)
        job, trial = await _trial(session, group, task, reward=1.0)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    await _dimensions(session, trial, {"f2p": 0.75, "mean_score": 0.75})
    await project_family(session, task.org, task.name)
    outcome = await session.get(TrialOutcome, trial.trial_id)
    stored_job = await session.get(JobOutcome, (job.job_id, task.org, task.name))
    summaries = await trial_reward_summaries(session, [trial.trial_id])
    expected_score, expected_solved = (None, None) if mode == HUMAN else (0.75, True)
    assert (outcome.score_reward, outcome.display_reward, outcome.solved) == (
        expected_score,
        expected_score,
        expected_solved,
    )
    assert (stored_job.best_display_reward, stored_job.solved) == (
        expected_score,
        expected_solved,
    )
    assert summaries == ({} if mode == HUMAN else {trial.trial_id: ("f2p", 0.75)})
    summary = best_reward_summary()
    assert (
        await session.execute(
            sa.select(summary.c.best_reward, summary.c.solved).where(
                summary.c.job_id == job.job_id
            )
        )
    ).one() == (expected_score, expected_solved)


@pytest.mark.parametrize("batched", [False, True])
async def test_human_output_history_retains_candidates_and_excludes_retried_jobs(
    session, users, batched
):
    """Both history readers retain terminal output while excluding retry ancestors."""
    from ge_api.services.runs import list_graded_runs_by_tasks, list_runs
    from ge_core.ports.runner import RunStatus

    task, source, _ = await _human_trial(session)
    benchmark, _ = await _benchmark(session, 0)
    group = await _group(session, benchmark, [task])
    replacement, replacement_trial = await _trial(
        session, group, task, reward=None, retry_of=source
    )
    retained, retained_trial = await _trial(session, group, task, reward=None)
    for job, trial in [(replacement, replacement_trial), (retained, retained_trial)]:
        job.harbor_job_config = {EVALUATION_MODE_KEY: HUMAN.value}
        trial.harbor_payload = {
            **trial.harbor_payload,
            EVALUATION_MODE_KEY: HUMAN.value,
        }
    retained.status = RunStatus.CANCELLED
    retained_trial.artifacts_digest = _digest("retained-human-history")
    await session.flush()
    if batched:
        pages = await list_graded_runs_by_tasks(
            session, PRINCIPAL, task_ids=[task.task_id], limit=10
        )
        rows, has_more = pages[task.task_id]
        assert not has_more
    else:
        rows, total = await list_runs(
            session,
            PRINCIPAL,
            task_id=task.task_id,
            graded_only=True,
            limit=10,
            offset=0,
        )
        assert total == 2
    assert {row.job.job_id for row in rows} == {replacement.job_id, retained.job_id}
    assert all(row.best_reward is None and row.solved is None for row in rows)
