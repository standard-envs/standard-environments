"""Another judge's grading of a scored run: stored and shown, never counted, never
blocking, and never touching the run it grades (multi-judge plan, PR 1)."""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import _benchmark as _dataset_benchmark
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_attempt_outcome_ingest import _trial_result
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_custom_benchmark_rounds_api import _benchmark, _group, _trial
from test_jobs_api import (
    CONTRIBUTOR,
    _admit_on,
    _failed_grading_source,
    _openai_key,
    _RecordingGatewayRouteLifecycle,
    _with_meter,
)
from test_score_projection import _family, _outcome

import ge_api.services.additional_gradings as additional_gradings
from ge_api.db.tables import (
    ADDITIONAL_GRADING,
    REPLACE_GRADING,
    CompletedRound,
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobOutcome,
    JobSubmission,
    RunGroup,
    RunGroupAdditionalGradingRequest,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    Trial,
    TrialCriterionResult,
    TrialGrade,
    TrialMetricValue,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.services.additional_gradings import _group_trials, add_judge_to_run_group
from ge_api.services.bundles import ingest_bundle
from ge_api.services.jobs import (
    OTHERS_RUN_OWN_VERSION,
    OWNER_REGRADES_THE_RUN,
    shipped_output_digest,
)
from ge_api.services.results import ingest_trial_result
from ge_api.services.run_group_retries import (
    AttemptRetryPolicy,
    GradingRegrade,
    create_run_group_attempt_replacement,
)
from ge_api.services.score_projection import project_family
from ge_api.testing import HANG_GUARD_S, as_user, write_bundle
from ge_core.adapters.factory import build_services
from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY
from ge_core.config import Settings
from ge_core.models.credential import CredentialRole
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
#: Two models on one backend: two judges (the whole judge env is the judge).
JUDGE_A = {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.4"}
JUDGE_B = {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.4-mini"}
#: Someone who can see the owner's runs but did not launch them.
ADMIN = "dev-admin"


async def _grading(session, group, task, original, *, purpose, reward, at):
    """A finished grading of `original` with `purpose`, as `retry_grading_job` writes
    the job (`retry_of_trial_id`, `grading_purpose`) and ingest its new trial."""
    job, trial = await _trial(session, group, task, reward=reward, member=False)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(
            retry_of_trial_id=original.trial_id,
            source_agent_job_id=original.job_id,
            grading_purpose=purpose,
            submitted_at=at,
        )
    )
    await session.flush()
    return trial


@pytest.mark.parametrize(
    ("purpose", "original_counted"),
    [(REPLACE_GRADING, False), (ADDITIONAL_GRADING, True)],
)
async def test_an_additional_grading_never_takes_the_counted_grade(
    session, users, purpose, original_counted
):
    """A complete later regrade replaces the counted grade; another judge's complete
    grade is stored beside it and the run keeps its score and attempt count."""
    _benchmark_row, task, group = await _family(session)
    _job, original = await _trial(session, group, task, reward=0.3)
    await project_family(session, task.org, task.name)
    before = await _outcome(session, original)
    graded = await _grading(
        session,
        group,
        task,
        original,
        purpose=purpose,
        reward=0.9,
        at=datetime.now(UTC) + timedelta(hours=1),
    )

    await project_family(session, task.org, task.name)

    after = await _outcome(session, original)
    regrade = await _outcome(session, graded)
    assert after.eligible is original_counted
    assert after.authoritative is original_counted
    assert regrade.eligible is not original_counted
    assert regrade.root_trial_id == original.trial_id
    grades = {
        row.grade_trial_id: row.counted
        for row in await session.scalars(
            sa.select(TrialGrade).where(TrialGrade.run_trial_id == original.trial_id)
        )
    }
    assert grades == {
        original.trial_id: original_counted,
        graded.trial_id: not original_counted,
    }
    if purpose == ADDITIONAL_GRADING:
        assert after.attempt_count == before.attempt_count
        assert after.score_reward == 0.3


async def test_an_additional_grading_does_not_outrank_a_replacing_regrade(
    session, users
):
    """A newer complete additional grading leaves the replacing regrade counted."""
    _benchmark_row, task, group = await _family(session)
    _job, original = await _trial(session, group, task, reward=0.3)
    now = datetime.now(UTC)
    replace = await _grading(
        session, group, task, original, purpose=REPLACE_GRADING, reward=0.5, at=now
    )
    await _grading(
        session,
        group,
        task,
        original,
        purpose=ADDITIONAL_GRADING,
        reward=0.9,
        at=now + timedelta(minutes=5),
    )

    await project_family(session, task.org, task.name)

    counted = (
        await session.scalars(
            sa.select(TrialOutcome.trial_id).where(
                TrialOutcome.root_trial_id == original.trial_id,
                TrialOutcome.eligible,
            )
        )
    ).all()
    assert counted == [replace.trial_id]


# --- the API: one trial, several judges -------------------------------------


@pytest.fixture
async def task(session, users, bundle_storage, tmp_path):
    """An ingested task bundle, as `test_jobs_api`'s fixture of the same name."""
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


async def _scored_source(client, api_app, session, task, tmp_path, *, suffix: str):
    """A docker run whose launch judge (`codex`) scored it: `_failed_grading_source`
    with the verifier's reward recorded and no exception, as ingest leaves it."""
    source, trial, trial_dir = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix=suffix
    )
    source.env = [JobEnv(name="REWARDKIT_JUDGE", value="codex")]
    trial.exception_type = None
    trial.harbor_payload = {
        **trial.harbor_payload,
        "_ge_evidence_authority": "batch_attested",
    }
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=0.4,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()
    return source, trial, trial_dir


async def _add_judge(client, trial_id, judge, credential, **extra):
    """POST an additional grading of `trial_id` by `judge`."""
    return await client.post(
        f"/trials/{trial_id}/retry-grading",
        json={
            "env": judge,
            "judge_credential_id": credential,
            "purpose": "additional",
            **extra,
        },
        headers=as_user(OWNER),
    )


@pytest.mark.parametrize(
    ("error", "synthetic_zero"),
    [
        ("AgentTimeoutError", False),
        ("AgentSafetyRefusalError", False),
        ("AgentTimeoutError", True),
    ],
)
async def test_a_counted_agent_error_can_be_regraded_and_receive_another_judge(
    client, api_app, session, users, task, tmp_path, error, synthetic_zero
) -> None:
    """A counted agent error can be regraded and graded by another judge."""
    from ge_api.services.results import _TrialEvidence

    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix=f"counted-{error}"
    )
    result = _trial_result(
        trial.trial_id, usage=412, rewards={} if synthetic_zero else {"reward": 0.5}
    )
    if synthetic_zero:
        result["verifier"] = {"started_at": "2026-09-03T17:34:00Z"}
    result["trial_name"] = trial.trial_name
    result["task_name"] = task.name
    result["exception_info"] = {"exception_type": error, "exception_message": "stopped"}
    await ingest_trial_result(
        session,
        result,
        job_id=source.job_id,
        submitted_by=OWNER,
        _task_id_override=task.task_id,
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    await session.refresh(trial)
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    assert reward is not None and (reward.status, reward.value) == (
        "scored",
        0.0 if synthetic_zero else 0.5,
    )
    assert trial.exception_type is None
    assert "_ge_attempt_failure" not in trial.harbor_payload

    credential = await _openai_key(client, f"counted_{error.lower()}")
    additional = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    regrade = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"judge_credential_id": credential},
        headers=as_user(OWNER),
    )
    assert (additional.status_code, regrade.status_code) == (202, 202), (
        additional.text,
        regrade.text,
    )
    replacement = await _finish(session, task, regrade.json()["job_id"], reward=0.7)
    replacement_reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == replacement.trial_id)
    )
    assert replacement_reward is not None
    assert (replacement_reward.status, replacement_reward.value) == ("scored", 0.7)
    replacement_result = _trial_result(
        replacement.trial_id, usage=12, rewards={"reward": 0.7}
    )
    replacement_result["trial_name"] = replacement.trial_name
    replacement_result["task_name"] = task.name
    await ingest_trial_result(
        session,
        replacement_result,
        job_id=replacement.job_id,
        submitted_by=OWNER,
        _task_id_override=task.task_id,
        _evidence=_TrialEvidence(authority="batch_attested", agent_record=result),
    )
    replacement_reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == replacement.trial_id)
    )
    assert replacement_reward is not None
    assert (replacement_reward.status, replacement_reward.value) == ("scored", 0.7)


async def test_two_judges_grade_one_trial_at_once_and_a_repeat_grades_again(
    client, api_app, session, users, task, tmp_path
):
    """Each judge queues its own grading while the other is active; asking again for
    a judge queues another grading (principal, 2026-10-23: the same judge may rerun)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="two-judges"
    )
    credential = await _openai_key(client, "two_judges")

    first = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    second = await _add_judge(client, trial.trial_id, JUDGE_B, credential)
    repeat = await _add_judge(client, trial.trial_id, JUDGE_A, credential)

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert repeat.status_code == 202, repeat.text
    assert first.json()["grading_purpose"] == "additional"
    assert first.json()["job_id"] != second.json()["job_id"]
    assert repeat.json()["job_id"] not in {
        first.json()["job_id"],
        second.json()["job_id"],
    }
    jobs = (
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.retry_of_trial_id == trial.trial_id
            )
        )
    ).all()
    assert {job.grading_purpose for job in jobs} == {ADDITIONAL_GRADING}
    assert len(jobs) == 3


async def _admin_key(client) -> str:
    """An OpenAI API key saved by `ADMIN`, as `_openai_key` saves the owner's."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "admin_judge",
            "secret": "sk-proj-" + "K3vN8wQ" * 7,
        },
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text
    return str(created.json()["credential_id"])


async def test_someone_who_sees_a_run_adds_a_judge_to_it_without_owning_it(
    client, api_app, session, users, task, tmp_path
):
    """A user who can read the owner's run adds a judge to it (principal, 2026-10-23:
    anyone); the grading is theirs, and the run's owner sees it beside the original."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="not-owner"
    )

    added = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": JUDGE_A,
            "judge_credential_id": await _admin_key(client),
            "purpose": "additional",
        },
        headers=as_user(ADMIN),
    )

    assert added.status_code == 202, added.text
    assert added.json()["grading_purpose"] == "additional"
    job = await session.get(JobSubmission, UUID(added.json()["job_id"]))
    assert job is not None
    assert job.submitted_by == ADMIN
    assert job.retry_of_trial_id == trial.trial_id
    await _finish(session, task, added.json()["job_id"], reward=0.7)
    owners_view = await client.get(
        f"/trials/{trial.trial_id}/gradings", headers=as_user(OWNER)
    )
    assert owners_view.status_code == 200, owners_view.text
    assert [(row["purpose"], row["reward"]) for row in owners_view.json()] == [
        ("original", 0.4),
        ("additional", 0.7),
    ]


async def test_a_judge_someone_added_never_lets_them_replace_the_owners_grade(
    client, api_app, session, users, task, tmp_path
):
    """The grading an admin added is their trial, but a replace regrade of it would
    replace the owner's counted grade: refused, and no replace job is queued."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="no-escalate"
    )
    credential = await _admin_key(client)
    added = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": JUDGE_A,
            "judge_credential_id": credential,
            "purpose": "additional",
        },
        headers=as_user(ADMIN),
    )
    assert added.status_code == 202, added.text
    theirs = await _finish(session, task, added.json()["job_id"], reward=0.7)

    replace = await client.post(
        f"/trials/{theirs.trial_id}/retry-grading",
        json={"judge_credential_id": credential},
        headers=as_user(ADMIN),
    )

    assert replace.status_code in (404, 409), replace.text
    replacing = await session.scalars(
        sa.select(JobSubmission).where(
            JobSubmission.retry_of_trial_id == trial.trial_id,
            JobSubmission.grading_purpose == REPLACE_GRADING,
        )
    )
    assert replacing.all() == []


async def test_an_added_grade_cannot_name_a_version_it_may_only_view(
    client, api_app, session, users, task, bundle_storage, tmp_path
):
    """A View grant reads a version but cannot run it, so naming one is refused like any
    run, and that author's verifier never gets the caller's key."""
    from ge_api.db.tables import CustomBenchmark
    from ge_api.db.tables.custom_benchmarks import (
        CustomBenchmarkShare,
        CustomBenchmarkTask,
    )
    from ge_core.models.task import TaskVisibility

    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="view-only"
    )
    bundle = write_bundle(tmp_path / "viewed-bundle")
    instruction = bundle / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nVersion two.\n")
    viewed = (await ingest_bundle(session, bundle_storage, CONTRIBUTOR, bundle)).task
    viewed.contributor_id = ADMIN
    viewed.visibility = TaskVisibility.PRIVATE
    benchmark = CustomBenchmark(
        owner_id=ADMIN,
        name="Shared successor",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    session.add_all(
        [
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=viewed.task_id,
                task_digest=viewed.digest,
            ),
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=OWNER,
                granted_by=ADMIN,
                can_edit=False,
            ),
        ]
    )
    await session.flush()

    response = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": JUDGE_A,
            "purpose": "additional",
            "task_id": str(viewed.task_id),
        },
        headers=as_user(OWNER),
    )

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == f"no task {viewed.task_id}"


async def test_someone_elses_run_is_graded_on_its_own_task_version_and_lane(
    client, api_app, session, users, task, bundle_storage, tmp_path
):
    """A judge added to another user's run grades that run's own task version, so its
    owner can read the grading: naming another task version is refused."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="own-version"
    )
    # Another version of the same task: one changed instruction line, a new digest.
    bundle = write_bundle(tmp_path / "other-bundle")
    instruction = bundle / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nVersion two.\n")
    other = await ingest_bundle(session, bundle_storage, CONTRIBUTOR, bundle)

    key = await _admin_key(client)
    named = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": JUDGE_A,
            "judge_credential_id": key,
            "purpose": "additional",
            "task_id": str(other.task.task_id),
        },
        headers=as_user(ADMIN),
    )

    assert other.task.task_id != trial.task_id
    assert named.status_code == 409, named.text
    assert named.json()["detail"] == OTHERS_RUN_OWN_VERSION

    # Only a counted regrade moves to the latest: an added grade stays on its version.
    added = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": JUDGE_A,
            "judge_credential_id": key,
            "purpose": "additional",
        },
        headers=as_user(ADMIN),
    )

    assert added.status_code == 202, added.text
    job = await session.get(JobSubmission, added.json()["job_id"])
    assert job is not None and job.task_id == trial.task_id


async def test_a_reader_never_borrows_or_sees_the_owners_judge_credential(
    client, api_app, session, users, task, tmp_path
):
    """Adding a judge without naming a credential never falls back to the owner's, and
    no refusal text carries a credential id (review finding, CWE-639)."""
    source, _, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="no-borrow"
    )
    # The launch bound the owner's judge credential, as a credentialed judge's run does.
    owners = UUID(await _openai_key(client, "no_borrow"))
    session.add(
        JobCredential(
            job_id=source.job_id, role=CredentialRole.JUDGE, credential_id=owners
        )
    )
    await session.flush()
    group_id = await _group_of(session, task, [source])

    pressed = await client.post(
        f"/run-groups/{group_id}/additional-gradings",
        json={"idempotency_key": "no-borrow", "env": JUDGE_A},
        headers=as_user(ADMIN),
    )

    assert pressed.status_code == 202, pressed.text
    body = pressed.json()
    assert body["queued_count"] == 0
    reasons = " ".join(body["refused_reasons"])
    assert re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", reasons) is None, reasons
    assert "needs a judge credential" in reasons


async def _admin_adds(client, trial_id, env, credential):
    """POST another judge of `trial_id` as the admin, who does not own the run."""
    return await client.post(
        f"/trials/{trial_id}/retry-grading",
        json={
            "env": env,
            "judge_credential_id": credential,
            "purpose": "additional",
        },
        headers=as_user(ADMIN),
    )


async def test_a_press_holds_its_slots_current_until_it_commits(isolated_engine):
    """A retry that would replace a slot waits for a press reading it, so the press
    never queues a grading of an output that stopped being current (Codex, PR 1171)."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, (task, *_) = await _benchmark(seed, 1)
        scratch = await _group(seed, benchmark, [task])
        job, trial = await _trial(seed, scratch, task, reward=0.5, member=False)
        group_id = await _group_of(seed, task, [job])
        await seed.commit()

    async with factory() as pressing, factory() as retrying:
        ids = [t.trial_id for t in await _group_trials(pressing, group_id)]
        await retrying.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await retrying.execute(
                sa.select(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.job_id == job.job_id)
                .with_for_update()
            )
        await retrying.rollback()
        await pressing.rollback()

    assert ids == [trial.trial_id]


async def _seed_failed_slot_group(factory):
    """Commit one owner, one failed retryable slot, and its group for lock tests."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, (task, *_) = await _benchmark(seed, 1)
        scratch = await _group(seed, benchmark, [task])
        job, _ = await _trial(
            seed, scratch, task, reward=None, failed=True, member=False
        )
        job.terminal_status = RunStatus.FAILED
        job.failure_stage = "agent"
        job.failure_reason = "runner_transport"
        job.failure_retryable = True
        job.harbor_job_config = {"agents": [{"name": "nop"}]}
        group_id = await _group_of(seed, task, [job])
        group = await seed.get(RunGroup, group_id)
        assert group is not None
        group.retry_max_retries = 1
        group.retry_spend_ceiling_usd = Decimal("1.00")
        slot = await seed.scalar(
            sa.select(RunGroupAttemptSlot).where(
                RunGroupAttemptSlot.group_id == group_id
            )
        )
        assert slot is not None
        slot_id = slot.slot_id
        await seed.commit()
    return group_id, slot_id, job.job_id


def _test_regrade(tmp_path) -> GradingRegrade:
    """Real meter and local storage regrade dependencies for service-level tests."""
    services = build_services(Settings(data_dir=tmp_path / "data"))
    return GradingRegrade(
        meter=services.meter,
        storage=services.storage,
        estimated_tokens_per_trial=1000,
        blended_usd_per_million_tokens=5.0,
        may_spend_owner_keys=True,
        lane_refusal=lambda _lane: None,
    )


@pytest.mark.parametrize("press_first", [True, False])
async def test_a_press_and_slot_replacement_lock_group_first_without_deadlock(
    isolated_engine, tmp_path, monkeypatch, press_first
):
    """Add a judge locks the group FOR KEY SHARE before its slots, so crossing a
    group-first locker completes on both sides without a 40P01 deadlock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    group_id, slot_id, source_job_id = await _seed_failed_slot_group(factory)
    regrade = _test_regrade(tmp_path)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)

    async def run_press(session, key: str):
        """Run add_judge_to_run_group and commit the session."""
        result = await add_judge_to_run_group(
            session,
            group_id,
            principal,
            idempotency_key=key,
            env=JUDGE_A,
            judge_credential_id=None,
            dry_run=False,
            regrade=regrade,
        )
        await session.commit()
        return result

    async def run_replace(session, key: str):
        """Run create_run_group_attempt_replacement and commit the session."""
        result = await create_run_group_attempt_replacement(
            session,
            slot_id,
            principal,
            idempotency_key=key,
            policy=AttemptRetryPolicy(1, Decimal("1.00")),
            now=datetime.now(UTC),
        )
        await session.commit()
        return result

    pressing_task: asyncio.Task[Any] | None = None
    retrying_task: asyncio.Task[Any] | None = None
    async with factory() as pressing, factory() as retrying, factory() as observer:
        try:
            if press_first:
                press_locked_slots = asyncio.Event()
                allow_press_insert = asyncio.Event()
                real_group_trials = additional_gradings._group_trials

                async def pause_after_slots(session, target_group_id):
                    """Hold the press open right after slot locks."""
                    trials = await real_group_trials(session, target_group_id)
                    press_locked_slots.set()
                    await asyncio.wait_for(allow_press_insert.wait(), timeout=5)
                    return trials

                monkeypatch.setattr(
                    additional_gradings, "_group_trials", pause_after_slots
                )
                pressing_task = asyncio.create_task(run_press(pressing, "press-first"))
                await asyncio.wait_for(press_locked_slots.wait(), timeout=5)
                retry_pid = await retrying.scalar(sa.text("SELECT pg_backend_pid()"))
                retrying_task = asyncio.create_task(
                    run_replace(retrying, "retry-second")
                )
                # Review (Devin, #2312) invalid: Postgres emits no lock-wait event,
                # so _wait_locked's bounded 2s pg_stat_activity read is test-only
                # sequencing (Code rule 11), not runtime polling banned by rule 10.
                await _wait_locked(observer, retry_pid, retrying_task)
                allow_press_insert.set()
                press_result = await asyncio.wait_for(pressing_task, timeout=5)
                retry_result = await asyncio.wait_for(retrying_task, timeout=5)
            else:
                retry_result = await create_run_group_attempt_replacement(
                    retrying,
                    slot_id,
                    principal,
                    idempotency_key="retry-first",
                    policy=AttemptRetryPolicy(1, Decimal("1.00")),
                    now=datetime.now(UTC),
                )
                press_pid = await pressing.scalar(sa.text("SELECT pg_backend_pid()"))
                pressing_task = asyncio.create_task(run_press(pressing, "press-second"))
                # Same bounded 2s test-only lock sequencing (Code rule 11).
                await _wait_locked(observer, press_pid, pressing_task)
                await retrying.commit()
                press_result = await asyncio.wait_for(
                    pressing_task, timeout=HANG_GUARD_S
                )
        finally:
            for pending in (pressing_task, retrying_task):
                if pending is not None and not pending.done():
                    pending.cancel()
                    with suppress(asyncio.CancelledError):
                        await pending
            await retrying.rollback()
            await pressing.rollback()

    assert press_result.skipped_count == (1 if press_first else 0)
    assert retry_result.execution.predecessor_job_id == source_job_id


async def test_concurrent_presses_on_one_group_share_without_waiting(
    isolated_engine, tmp_path, monkeypatch
):
    """Two Add a judge presses on the same group share FOR KEY SHARE and complete
    while the first still holds its transaction open."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    group_id, _, _ = await _seed_failed_slot_group(factory)
    regrade = _test_regrade(tmp_path)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    first_paused = asyncio.Event()
    allow_first = asyncio.Event()
    real_group_trials = additional_gradings._group_trials
    calls = 0

    async def pause_first_only(session, target_group_id):
        """Pause only the first concurrent press right after slot locks."""
        nonlocal calls
        calls += 1
        trials = await real_group_trials(session, target_group_id)
        if calls == 1:
            first_paused.set()
            await asyncio.wait_for(allow_first.wait(), timeout=5)
        return trials

    monkeypatch.setattr(additional_gradings, "_group_trials", pause_first_only)

    first_task: asyncio.Task[Any] | None = None
    async with factory() as first, factory() as second:
        try:

            async def run_first():
                """Execute and commit the first concurrent press."""
                result = await add_judge_to_run_group(
                    first,
                    group_id,
                    principal,
                    idempotency_key="share-1",
                    env=JUDGE_A,
                    judge_credential_id=None,
                    dry_run=False,
                    regrade=regrade,
                )
                await first.commit()
                return result

            first_task = asyncio.create_task(run_first())
            await asyncio.wait_for(first_paused.wait(), timeout=5)
            second_result = await asyncio.wait_for(
                add_judge_to_run_group(
                    second,
                    group_id,
                    principal,
                    idempotency_key="share-2",
                    env=JUDGE_A,
                    judge_credential_id=None,
                    dry_run=False,
                    regrade=regrade,
                ),
                timeout=5,
            )
            await second.commit()
            allow_first.set()
            first_result = await asyncio.wait_for(first_task, timeout=5)
        finally:
            if first_task is not None and not first_task.done():
                first_task.cancel()
                with suppress(asyncio.CancelledError):
                    await first_task
            await second.rollback()
            await first.rollback()

    assert first_result.skipped_count == 1
    assert second_result.skipped_count == 1


async def test_an_adders_own_grading_offers_no_regrade_of_the_owners_run(
    client, api_app, session, users, task, tmp_path
):
    """The trial page offers Retry grading only where the API would take it: a replace
    is the run owner's, so a judge's own added grading is not retryable for them."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="adder-retry"
    )
    added = await _admin_adds(client, trial.trial_id, JUDGE_A, await _admin_key(client))
    assert added.status_code == 202, added.text
    graded = await _finish(session, task, added.json()["job_id"], reward=0.6)

    detail = await client.get(f"/trials/{graded.trial_id}", headers=as_user(ADMIN))
    retried = await client.post(
        f"/trials/{graded.trial_id}/retry-grading", headers=as_user(ADMIN)
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retryable"] is False
    assert detail.json()["grading_retry_reason"] == OWNER_REGRADES_THE_RUN
    assert retried.status_code == 404, retried.text


async def test_a_judge_is_added_only_to_a_trial_the_caller_may_read(
    client, api_app, session, users, task, tmp_path
):
    """A private trial on a public task: its job reads as public, but the trial does
    not, so no one else adds a judge to it (security review, PR 1171)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="private-trial"
    )
    trial.owner_only = True
    await session.flush()

    added = await _admin_adds(client, trial.trial_id, JUDGE_A, await _admin_key(client))

    assert added.status_code == 404, added.text


async def test_another_users_judge_never_inherits_the_owners_settings(
    client, api_app, session, users, task, tmp_path
):
    """The owner's judge rows and skill overlay record are owner-only reads, so a judge
    someone else adds must name its judge and copies neither (security review)."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="no-inherit"
    )
    source.harbor_job_config = {
        **source.harbor_job_config,
        SKILL_OVERLAY_CONFIG_KEY: {"overlay_id": str(uuid4()), "owner_only": False},
    }
    await session.flush()

    credential = await _admin_key(client)
    unnamed = await _admin_adds(
        client, trial.trial_id, {"REWARDKIT_MODEL": "gpt-5.4"}, credential
    )
    named = await _admin_adds(client, trial.trial_id, JUDGE_A, credential)

    assert unnamed.status_code == 409, unnamed.text
    assert named.status_code == 202, named.text
    job = await session.get(JobSubmission, UUID(named.json()["job_id"]))
    assert job is not None
    assert SKILL_OVERLAY_CONFIG_KEY not in job.harbor_job_config


async def test_another_users_same_judge_gets_its_own_route(
    client, api_app, session, users, task, tmp_path
):
    """Naming the owner's gateway judge still builds the adder's own judge route; the
    owner's frozen route facts are judge settings too (Gitar, PR 1171)."""
    judge = "openai/cheaperinference/glm-5.3-flash"
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="own-route"
    )
    source.env = [JobEnv(name="REWARDKIT_JUDGE", value=judge)]
    source.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.example",
        key_alias=f"ge-job-{source.job_id}",
        model="cheaperinference/glm-5.3-flash",
        judge_model="cheaperinference/glm-5.3-flash",
        judge_model_quantization="q8_0",
        secret_ref=f"secret://gateway/{source.job_id}",
        funding_route="platform",
    )
    await session.flush()
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )

    added = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"env": {"REWARDKIT_JUDGE": judge}, "purpose": "additional"},
        headers=as_user(ADMIN),
    )

    assert added.status_code == 202, added.text
    route = await session.get(JobGatewayRoute, UUID(added.json()["job_id"]))
    assert route is not None
    assert route.judge_model == "cheaperinference/glm-5.3-flash"
    assert route.judge_model_quantization is None


def test_another_users_same_billed_judge_is_budgeted_as_a_fresh_judge_trial():
    """The adder's route is built fresh, so the owner's job estimate does not cover
    it even when the judge selector matches (Gitar, PR 1171)."""
    from types import SimpleNamespace

    from ge_api.services.jobs import grading_estimate_usd

    judge = "openai/cheaperinference/glm-5.3-flash"
    rows = [JobEnv(name="REWARDKIT_JUDGE", value=judge)]
    grading = SimpleNamespace(estimated_usd=0.0, env=rows)
    budget = {"estimated_tokens_per_trial": 1000, "blended_usd_per_million_tokens": 5.0}

    owner = grading_estimate_usd(grading, rows, inherits=True, **budget)  # type: ignore[arg-type]
    adder = grading_estimate_usd(grading, rows, inherits=False, **budget)  # type: ignore[arg-type]

    assert owner == 0.0
    assert adder > 0.0


async def test_a_press_checks_its_summed_estimate_against_the_ceiling(
    client, api_app, session, users, task, tmp_path
):
    """Each grading fits the ceiling but together they do not: the press is refused
    before any is queued, as a group submit or retry is (CodeRabbit, PR 1171)."""
    sources = [
        await _scored_source(
            client, api_app, session, task, tmp_path, suffix=f"ceiling-{index}"
        )
        for index in range(2)
    ]
    for source, _, _ in sources:
        source.estimated_usd = 0.6
    group_id = await _group_of(session, task, [source for source, _, _ in sources])
    credential = await _openai_key(client, "ceiling")
    _with_meter(api_app, tmp_path, max_job_usd=1.0)
    await session.flush()

    response = await _press(client, group_id, credential, key="over")

    assert response.status_code == 402, response.text
    assert await _additional_jobs(session, [t for _, t, _ in sources]) == []


async def test_a_queued_judge_is_listed_before_its_grade_arrives(
    client, api_app, session, users, task, tmp_path
):
    """The Gradings list shows a grading from the moment it is queued, with its status
    and no trial yet, to its owner and to whoever added it (PR 1171 review)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="queued-listed"
    )
    added = await _admin_adds(client, trial.trial_id, JUDGE_A, await _admin_key(client))
    assert added.status_code == 202, added.text

    for user in (OWNER, ADMIN):
        listed = await client.get(
            f"/trials/{trial.trial_id}/gradings", headers=as_user(user)
        )
        assert listed.status_code == 200, listed.text
        pending = [g for g in listed.json() if g["job_id"] == added.json()["job_id"]]
        assert [(g["trial_id"], g["job_status"], g["purpose"]) for g in pending] == [
            (None, "pending", "additional")
        ]


async def test_deleting_a_run_takes_every_judge_added_to_it(
    client, api_app, session, users, task, tmp_path
):
    """A judge someone else added never holds the owner's run back: deleting the run
    takes its additional gradings too (principal: delete the parent, children go)."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="parent-delete"
    )
    added = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={
            "env": JUDGE_A,
            "judge_credential_id": await _admin_key(client),
            "purpose": "additional",
        },
        headers=as_user(ADMIN),
    )
    assert added.status_code == 202, added.text
    await _finish(session, task, added.json()["job_id"], reward=0.7)

    preview = await client.post(
        "/runs/delete/preview",
        json={"job_ids": [str(source.job_id)]},
        headers=as_user(OWNER),
    )

    assert preview.status_code == 200, preview.text
    assert set(preview.json()["job_ids"]) == {
        str(source.job_id),
        added.json()["job_id"],
    }


async def test_deleting_a_task_takes_judges_others_added_to_its_groups(
    client, api_app, session, users, task, tmp_path
):
    """Another user's Add a judge on the owner's group neither blocks the task delete
    nor survives it: its gradings and request go with the version."""
    source, _, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="task-delete"
    )
    group_id = await _group_of(session, task, [source])
    pressed = await _press(
        client, group_id, await _admin_key(client), key="td", user=ADMIN
    )
    assert pressed.status_code == 202, pressed.text
    [added] = pressed.json()["job_ids"]
    await _finish(session, task, added, reward=0.7)
    # Only a private version is deleted; the admin still sees it.
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    preview = await client.post(
        f"/tasks/{task.task_id}/delete/preview", headers=as_user(OWNER)
    )
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        f"/tasks/{task.task_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )

    assert deleted.status_code == 200, deleted.text
    assert set(deleted.json()["deleted_job_ids"]) == {str(source.job_id), added}
    session.expire_all()
    left = await session.scalar(
        sa.select(sa.func.count()).select_from(RunGroupAdditionalGradingRequest)
    )
    assert left == 0


async def test_an_added_judge_is_not_a_row_of_the_runs_list(
    client, api_app, session, users, task, tmp_path
):
    """Another judge's grading shows in Analyze, the trial page and the export only:
    the runs list keeps the run and never lists the grading as a run of its own."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="not-a-row"
    )
    added = await _add_judge(
        client, trial.trial_id, JUDGE_A, await _openai_key(client, "not_a_row")
    )
    assert added.status_code == 202, added.text

    listed = await client.get("/runs", headers=as_user(OWNER))

    assert listed.status_code == 200, listed.text
    job_ids = {row["job_id"] for row in listed.json()["items"]}
    assert str(source.job_id) in job_ids
    assert added.json()["job_id"] not in job_ids


async def test_an_additional_grading_blocks_no_regrade_and_shows_as_no_replacement(
    client, api_app, session, users, task, tmp_path
):
    """While another judge grades the run, the trial page still offers a regrade and
    a replacing regrade is queued as before (it is not handed the additional one)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="no-block"
    )
    credential = await _openai_key(client, "no_block")
    additional = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    assert additional.status_code == 202, additional.text

    detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
    regrade = await client.post(
        f"/trials/{trial.trial_id}/retry-grading",
        json={"judge_credential_id": credential},
        headers=as_user(OWNER),
    )

    assert detail.status_code == 200, detail.text
    assert detail.json()["grading_retry_job_id"] is None
    assert detail.json()["grading_retry_reason"] is None
    assert regrade.status_code == 202, regrade.text
    assert regrade.json()["job_id"] != additional.json()["job_id"]
    assert regrade.json()["grading_purpose"] == "replace"


async def test_another_judge_grades_only_a_scored_run_and_the_launch_judge_may_too(
    client, api_app, session, users, task, tmp_path
):
    """A failed-verifier run is not scored; the launch judge may grade a scored run
    again beside its counted grade."""
    _, unscored, _ = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="unscored"
    )
    _, scored, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="same-judge"
    )
    credential = await _openai_key(client, "same_judge")

    refused = await _add_judge(client, unscored.trial_id, JUDGE_A, credential)
    same = await _add_judge(
        client, scored.trial_id, {"REWARDKIT_JUDGE": "codex"}, credential
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "another judge grades only a run that scored"
    assert same.status_code == 202, same.text
    assert same.json()["grading_purpose"] == "additional"


# --- never delete or replace anything (principal, 2026-10-23) ---------------


async def _slot(session, task, job) -> UUID:
    """A run group whose one slot ran `job`, as the launch writes it; returns its id."""
    benchmark, _ = await _benchmark(session, 1)
    group = await _group(session, benchmark, [task])
    session.add(
        RunGroupTarget(
            group_id=group.group_id, ordinal=0, harness="nop", model_name="m"
        )
    )
    session.add(
        RunGroupSampleOrdinal(group_id=group.group_id, sample_ordinal=0, n_attempts=1)
    )
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = {"slot_id": slot.slot_id, "group_id": group.group_id, "task_id": task.task_id}
    session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.flush()
    return group.group_id


#: Derived rows the projector rebuilds for a whole lineage on every change (delete
#: then insert, `project_family`); their values are compared, not the rebuild time.
_REBUILT = {"projected_at"}


async def _rows(session, table, condition) -> list[dict[str, Any]]:
    """Every column of `table`'s rows matching `condition`, in a stable order."""
    columns = [c for c in table.__table__.columns if c.name not in _REBUILT]
    result = await session.execute(
        sa.select(*columns).where(condition).order_by(*columns[:2])
    )
    return [dict(row._mapping) for row in result]


async def _snapshot(session, original: Trial, group_id: UUID) -> dict[str, Any]:
    """Every stored row of the original run, its job and its run group's slots."""
    await session.flush()
    trial_id, job_id = original.trial_id, original.job_id
    return {
        "trial": await _rows(session, Trial, Trial.trial_id == trial_id),
        "job": await _rows(session, JobSubmission, JobSubmission.job_id == job_id),
        "job_result": await _rows(session, Job, Job.job_id == job_id),
        "job_env": await _rows(session, JobEnv, JobEnv.job_id == job_id),
        "rewards": await _rows(session, TrialReward, TrialReward.trial_id == trial_id),
        "criteria": await _rows(
            session,
            TrialCriterionResult,
            TrialCriterionResult.trial_id == trial_id,
        ),
        "outcome": await _rows(
            session, TrialOutcome, TrialOutcome.trial_id == trial_id
        ),
        "grade": await _rows(
            session, TrialGrade, TrialGrade.grade_trial_id == trial_id
        ),
        "metrics": await _rows(
            session, TrialMetricValue, TrialMetricValue.trial_id == trial_id
        ),
        "job_outcome": await _rows(session, JobOutcome, JobOutcome.job_id == job_id),
        "executions": await _rows(
            session,
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.group_id == group_id,
        ),
        "current": await _rows(
            session,
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id.in_(
                sa.select(RunGroupAttemptSlot.slot_id).where(
                    RunGroupAttemptSlot.group_id == group_id
                )
            ),
        ),
        "group_jobs": await _rows(
            session, RunGroupJob, RunGroupJob.group_id == group_id
        ),
    }


async def _finish(session, task, job_id: str, reward: float) -> Trial:
    """The worker's end of a grading job: Harbor's result (a fresh trial id, as
    every Harbor trial gets) ingested by `ingest_trial_result`, then the job done."""
    job = await session.get(JobSubmission, UUID(job_id))
    assert job is not None
    trial_id = uuid4()
    result = _trial_result(trial_id, usage=12, rewards={"reward": reward})
    result["task_name"] = task.name
    session.add(Job(job_id=job.job_id, n_total_trials=1, n_completed_trials=1))
    await session.flush()
    await ingest_trial_result(
        session,
        result,
        job_id=job.job_id,
        # The worker ingests under the grading job's submitter (ge_worker/service.py).
        submitted_by=job.submitted_by,
        credential_source=CredentialSource.BYO_API_KEY,
        _task_id_override=task.task_id,
    )
    job.status = RunStatus.SUCCEEDED
    job.finished_at = datetime.now(UTC)
    await session.flush()
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    return trial


async def _lane_source(client, api_app, session, task, tmp_path, lane, monkeypatch):
    """A scored run on `lane`: the docker shape, or the gcpbatch one whose output is
    the retained CAS tree (`test_a_remote_trial_regrades_on_docker...`)."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix=f"keep-{lane}"
    )
    if lane == "gcpbatch":
        shipped = shipped_output_digest(source)
        assert shipped is not None
        source.environment = "gcpbatch"
        source.output_dir = None
        source.retained_output_ref = f"cas:{shipped}:{source.job_id}"
        source.provider_phases = []
        source.harbor_job_config = {
            **source.harbor_job_config,
            "agents": [{"name": "nop"}],
            "n_attempts": 1,
        }
        await session.flush()
        _admit_on(monkeypatch, [], {"project_id": "p", "region": "r"})
    return source, trial


@pytest.mark.parametrize("lane", ["docker", "gcpbatch"])
async def test_an_additional_grading_changes_no_row_of_the_run_it_grades(
    client, api_app, session, users, task, tmp_path, monkeypatch, lane
):
    """Principal, 2026-10-23: queueing and finishing another judge's grading leaves
    the original trial, its job, rewards, criteria, stored outcome and grade, and the
    group's slot executions exactly as they were, on every regrade lane."""
    source, trial = await _lane_source(
        client, api_app, session, task, tmp_path, lane, monkeypatch
    )
    group_id = await _slot(session, task, source)
    credential = await _openai_key(client, f"keep_{lane}")
    await project_family(session, task.org, task.name)
    before = await _snapshot(session, trial, group_id)

    response = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    assert response.status_code == 202, response.text
    await _finish(session, task, response.json()["job_id"], reward=0.95)
    await project_family(session, task.org, task.name)

    assert await _snapshot(session, trial, group_id) == before


async def test_a_second_judge_leaves_the_first_judges_grading_as_it_was(
    client, api_app, session, users, task, tmp_path
):
    """Principal, 2026-10-23: judge B's grading of the run leaves judge A's grading
    job, trial, rewards and stored grade untouched."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="second-judge"
    )
    credential = await _openai_key(client, "second_judge")
    first = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    assert first.status_code == 202, first.text
    graded_a = await _finish(session, task, first.json()["job_id"], reward=0.7)
    await project_family(session, task.org, task.name)
    group_id = uuid4()  # this run has no group; the slot rows are simply empty
    before = await _snapshot(session, graded_a, group_id)

    second = await _add_judge(client, trial.trial_id, JUDGE_B, credential)
    assert second.status_code == 202, second.text
    await _finish(session, task, second.json()["job_id"], reward=0.2)
    await project_family(session, task.org, task.name)

    assert await _snapshot(session, graded_a, group_id) == before


@pytest.mark.parametrize("lane", ["docker", "gcpbatch"])
async def test_an_additional_grading_grades_the_retained_output_and_runs_no_agent(
    client, api_app, session, users, task, tmp_path, monkeypatch, lane
):
    """Principal, 2026-10-23: the queued job is a Harbor regrade of the retained output,
    the CAS tree with no agent on a remote lane, the linked local run on docker."""
    source, trial = await _lane_source(
        client, api_app, session, task, tmp_path, lane, monkeypatch
    )
    credential = await _openai_key(client, f"no_agent_{lane}")

    response = await _add_judge(client, trial.trial_id, JUDGE_A, credential)

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert job is not None
    config = job.harbor_job_config
    assert job.retry_of_trial_id == trial.trial_id
    assert job.source_agent_job_id == source.job_id
    if lane == "gcpbatch":
        assert "agents" not in config
        assert config["source_jobs"] == [
            {
                "action": "regrade",
                "type": "cas",
                "path": source.retained_output_ref,
                "trial": trial.trial_name,
            }
        ]
    else:
        # Docker keeps the roster, which Harbor ignores for a regrade: its trials come
        # from the linked run (`_build_regrade_trial_configs`, nop agent at runtime).
        assert config["source_jobs"] == [
            {"action": "regrade", "type": "local", "path": None}
        ]
        assert config["n_attempts"] == 1


# --- Add a judge to a run group ----------------------------------------------


async def _group_of(session, task, sources) -> UUID:
    """One run group whose slots ran `sources`, one sample each, as the launch writes
    them (`_slot` for one); returns its id."""
    benchmark, _ = await _benchmark(session, 1)
    group = await _group(session, benchmark, [task], attempts=len(sources))
    session.add(
        RunGroupTarget(
            group_id=group.group_id, ordinal=0, harness="nop", model_name="m"
        )
    )
    for ordinal, job in enumerate(sources):
        session.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id,
                sample_ordinal=ordinal,
                n_attempts=len(sources),
            )
        )
        session.add(
            RunGroupJob(
                group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
            )
        )
        await session.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=ordinal,
        )
        session.add(slot)
        await session.flush()
        ids = {
            "slot_id": slot.slot_id,
            "group_id": group.group_id,
            "task_id": task.task_id,
        }
        session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
        session.add(
            RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id)
        )
        await session.flush()
        session.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
            )
        )
        await session.flush()
    return group.group_id


async def _press(client, group_id, credential, *, key, dry_run=False, user=OWNER):
    """POST "Add a judge" (judge A) on `group_id`."""
    return await client.post(
        f"/run-groups/{group_id}/additional-gradings",
        json={
            "idempotency_key": key,
            "env": JUDGE_A,
            "judge_credential_id": credential,
            "dry_run": dry_run,
        },
        headers=as_user(user),
    )


async def _additional_jobs(session, trials) -> list[JobSubmission]:
    """Every additional grading of the listed trials."""
    return list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.retry_of_trial_id.in_([t.trial_id for t in trials]),
                JobSubmission.grading_purpose == ADDITIONAL_GRADING,
            )
        )
    )


async def test_add_a_judge_grades_each_scored_trial_once_and_skips_the_rest(
    client, api_app, session, users, task, tmp_path
):
    """Every scored run queues, one this judge already graded included; a failed one
    is skipped, the same key replays, and a new key grades every scored run again."""
    scored = [
        await _scored_source(
            client, api_app, session, task, tmp_path, suffix=f"bulk-{index}"
        )
        for index in range(3)
    ]
    failed = await _failed_grading_source(
        client, api_app, session, task, tmp_path, suffix="bulk-failed"
    )
    credential = await _openai_key(client, "bulk")
    done = await _add_judge(client, scored[2][1].trial_id, JUDGE_A, credential)
    assert done.status_code == 202, done.text
    runs = [*scored, failed]
    group_id = await _group_of(session, task, [source for source, _, _ in runs])
    trials = [trial for _, trial, _ in runs]

    preview = await _press(client, group_id, credential, key="k1", dry_run=True)
    assert preview.status_code == 202, preview.text
    assert len(await _additional_jobs(session, trials)) == 1
    first = await _press(client, group_id, credential, key="k1")
    replay = await _press(client, group_id, credential, key="k1")
    again = await _press(client, group_id, credential, key="k2")

    assert preview.json()["to_grade_count"] == 3
    assert preview.json()["queued_count"] == 0
    assert preview.json()["skipped_reasons"] == {"not scored": 1}
    assert first.status_code == 202, first.text
    body = first.json()
    assert body["queued_count"] == 3
    assert body["refused_reasons"] == {}
    assert body["skipped_reasons"] == preview.json()["skipped_reasons"]
    assert replay.json()["replayed"] is True
    assert replay.json()["job_ids"] == body["job_ids"]
    assert replay.json()["skipped_count"] == 1
    assert again.json()["queued_count"] == 3
    assert again.json()["skipped_reasons"] == {"not scored": 1}
    jobs = await _additional_jobs(session, trials)
    assert len(jobs) == 7
    assert {job.retry_of_trial_id for job in jobs} == {
        trial.trial_id for _, trial, _ in scored
    }


async def test_anyone_who_sees_a_group_adds_a_judge_and_a_key_names_one_request(
    client, api_app, session, users, task, tmp_path
):
    """An admin who can see the group adds a judge (principal, 2026-10-23: anyone);
    one who cannot see it gets 404, and reusing a key for another judge is refused."""
    source, _, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="bulk-owner"
    )
    group_id = await _group_of(session, task, [source])
    credential = await _openai_key(client, "bulk_owner")

    stranger = await _press(client, group_id, credential, key="s", user="dev-reviewer")
    admin = await _press(
        client, group_id, await _admin_key(client), key="a", user=ADMIN
    )
    first = await _press(client, group_id, credential, key="same")
    other = await client.post(
        f"/run-groups/{group_id}/additional-gradings",
        json={"idempotency_key": "same", "env": JUDGE_B},
        headers=as_user(OWNER),
    )

    assert stranger.status_code == 404, stranger.text
    assert admin.status_code == 202, admin.text
    assert admin.json()["queued_count"] == 1
    assert first.status_code == 202, first.text
    assert other.status_code == 409, other.text
    assert other.json()["detail"] == "idempotency key belongs to another request"


async def test_add_a_judge_checks_the_level_it_will_run_at(
    client, api_app, session, users, task, tmp_path
):
    """The press checks its judge with the default level filled, as the grading runs,
    so an agy slug naming no level previews instead of being refused."""
    source, _, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="bulk-agy"
    )
    group_id = await _group_of(session, task, [source])

    preview = await client.post(
        f"/run-groups/{group_id}/additional-gradings",
        json={
            "idempotency_key": "agy",
            "env": {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": "gemini-3.8-flash"},
            "dry_run": True,
        },
        headers=as_user(OWNER),
    )

    assert preview.status_code == 202, preview.text
    assert preview.json()["to_grade_count"] == 1
    assert preview.json()["refused_reasons"] == {}


async def test_a_run_groups_analysis_reads_its_additional_gradings(
    client, api_app, session, users, task, tmp_path
):
    """Analyze's snapshot holds another judge's grading of a group run, marked as a
    grading of that run, beside the slot's own trial; the slot rows are unchanged."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="analysis"
    )
    group_id = await _group_of(session, task, [source])
    credential = await _openai_key(client, "analysis")
    response = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    graded = await _finish(session, task, response.json()["job_id"], reward=0.6)

    snapshot = await client.get(
        f"/observability/run_group/{group_id}", headers=as_user(OWNER)
    )

    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert set(body["trials"]) == {str(trial.trial_id), str(graded.trial_id)}
    job = body["jobs"][response.json()["job_id"]]
    assert job["graded_trial_of"] == str(trial.trial_id)
    assert job["grading_purpose"] == "additional"
    assert body["jobs"][str(source.job_id)]["grading_purpose"] == "replace"
    assert [row["job_id"] for row in body["lineage"]] == [str(source.job_id)]
    # The By judge table names a grading's judge from its own trial's job.
    assert body["trials"][str(graded.trial_id)]["judge"]["model"] == "gpt-5.4"


@pytest.mark.parametrize(
    ("status", "replacement_counted"),
    [
        (RunStatus.RUNNING, False),
        (RunStatus.FAILED, False),
        (RunStatus.SUCCEEDED, True),
    ],
)
async def test_a_regrade_is_counted_only_once_its_job_succeeds(
    client, api_app, session, users, task, tmp_path, status, replacement_counted
):
    """A replacing regrade whose trial arrived but whose job has not succeeded leaves
    the original counted, as the score does (`authoritative_trial`; Codex, PR 1171)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix=f"counted-{status.value}"
    )
    # The route only replaces a failed grade; the row is the one it writes otherwise.
    queued = await _add_judge(
        client, trial.trial_id, JUDGE_A, await _openai_key(client, f"c_{status.value}")
    )
    assert queued.status_code == 202, queued.text
    replacement = await _finish(session, task, queued.json()["job_id"], reward=0.9)
    job = await session.get(JobSubmission, replacement.job_id)
    assert job is not None
    job.grading_purpose = REPLACE_GRADING
    job.status = status
    # The run's own job carries the default purpose too; its status never gates it.
    original_job = await session.get(JobSubmission, trial.job_id)
    assert original_job is not None and original_job.replaces_grade
    original_job.status = RunStatus.FAILED
    await session.flush()

    rows = (
        await client.get(f"/trials/{trial.trial_id}/gradings", headers=as_user(OWNER))
    ).json()

    counted = {r["trial_id"]: r["counted"] for r in rows}
    assert counted == {
        str(trial.trial_id): not replacement_counted,
        str(replacement.trial_id): replacement_counted,
    }


@pytest.mark.parametrize("status", [RunStatus.PENDING, RunStatus.FAILED])
async def test_a_run_groups_analysis_holds_a_queued_grading_before_its_trial(
    client, api_app, session, users, task, tmp_path, status
):
    """A grading with no trial (queued, or failed before Harbor wrote one) is still in
    the snapshot by status, so Analyze polls or shows the failure (PR 1171)."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix=f"queued-{status.value}"
    )
    group_id = await _group_of(session, task, [source])
    queued = await _add_judge(
        client, trial.trial_id, JUDGE_A, await _openai_key(client, f"q_{status.value}")
    )
    assert queued.status_code == 202, queued.text
    job_row = await session.get(JobSubmission, UUID(queued.json()["job_id"]))
    assert job_row is not None
    job_row.status = status
    await session.flush()

    snapshot = await client.get(
        f"/observability/run_group/{group_id}", headers=as_user(OWNER)
    )

    assert snapshot.status_code == 200, snapshot.text
    job = snapshot.json()["jobs"].get(queued.json()["job_id"])
    assert job is not None
    assert (job["status"], job["trial_ids"], job["grading_purpose"]) == (
        status.value,
        [],
        "additional",
    )


async def test_a_rounds_analysis_reads_its_additional_gradings(
    client, api_app, session, users, task, tmp_path
):
    """A completed round's snapshot holds another judge's grading of a member run, as a
    run group's does, and still holds every member (Codex, PR 1171)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="round-analysis"
    )
    credential = await _openai_key(client, "round_analysis")
    response = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    graded = await _finish(session, task, response.json()["job_id"], reward=0.6)
    dataset, _ = await _dataset_benchmark(session, count=1)
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="test-config",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()

    snapshot = await client.get(
        f"/observability/round/{round_id}", headers=as_user(OWNER)
    )

    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert set(body["trials"]) == {str(trial.trial_id), str(graded.trial_id)}
    job = body["jobs"][response.json()["job_id"]]
    assert (job["graded_trial_of"], job["grading_purpose"]) == (
        str(trial.trial_id),
        "additional",
    )


async def test_a_trial_sets_analysis_reads_its_members_added_gradings(
    client, api_app, session, users, task, tmp_path
):
    """A leaderboard row's trial set carries another judge's grading of a member, with
    its trial, as a round does."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="trial-set-analysis"
    )
    credential = await _openai_key(client, "trial_set_analysis")
    response = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    graded = await _finish(session, task, response.json()["job_id"], reward=0.6)

    snapshot = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(trial.trial_id)]},
        headers=as_user(OWNER),
    )

    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert set(body["trials"]) == {str(trial.trial_id), str(graded.trial_id)}
    job = body["jobs"][response.json()["job_id"]]
    assert (job["trial_ids"], job["grading_purpose"]) == (
        [str(graded.trial_id)],
        "additional",
    )


async def test_a_trial_set_never_takes_its_members_sibling_trials(
    client, session, users
):
    """One trial of a two-trial job is the set: its sibling, and a judge added to the
    sibling, stay out (Codex and CodeRabbit, PR 1177)."""
    benchmark, (task, *_) = await _benchmark(session, 1)
    group = await _group(session, benchmark, [task])
    job, member = await _trial(session, group, task, member=False)
    _, sibling = await _trial(session, group, task, member=False)
    sibling.job_id = job.job_id
    await session.flush()
    await _grading(
        session,
        group,
        task,
        sibling,
        purpose=ADDITIONAL_GRADING,
        reward=0.5,
        at=datetime.now(UTC),
    )

    snapshot = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(member.trial_id)]},
        headers=as_user(OWNER),
    )

    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert set(body["trials"]) == {str(member.trial_id)}
    assert {j["grading_purpose"] for j in body["jobs"].values()} == {"replace"}


async def test_a_rounds_regraded_member_reads_judges_added_to_its_root(
    client, api_app, session, users, task, tmp_path
):
    """A round member that is a replacing regrade stands for its root, where every
    added judge's grading points (`retry_grading_job`; Codex, PR 1171)."""
    _, root, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="round-regraded"
    )
    credential = await _openai_key(client, "round_regraded")
    regrade = await _add_judge(client, root.trial_id, JUDGE_A, credential)
    replacement = await _finish(session, task, regrade.json()["job_id"], reward=0.9)
    added = await _add_judge(client, root.trial_id, JUDGE_B, credential)
    assert added.status_code == 202, added.text
    replacing = await session.get(JobSubmission, replacement.job_id)
    assert replacing is not None
    replacing.grading_purpose = REPLACE_GRADING
    dataset, _ = await _dataset_benchmark(session, count=1)
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="test-config",
            round_pool="community",
            round_number=1,
            member_trial_ids=[replacement.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()

    snapshot = await client.get(
        f"/observability/round/{round_id}", headers=as_user(OWNER)
    )

    assert snapshot.status_code == 200, snapshot.text
    assert added.json()["job_id"] in snapshot.json()["jobs"]


async def test_a_press_preview_counts_only_trials_the_caller_may_grade(
    client, api_app, session, users, task, tmp_path
):
    """A trial the caller cannot read is refused in the preview as the queue refuses
    it, so its score and cost never show (Codex, PR 1171)."""
    source, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="preview-private"
    )
    group_id = await _group_of(session, task, [source])
    trial.owner_only = True
    await session.flush()

    preview = await _press(
        client, group_id, await _admin_key(client), key="p", dry_run=True, user=ADMIN
    )

    assert preview.status_code == 202, preview.text
    body = preview.json()
    assert (body["to_grade_count"], body["refused_count"]) == (0, 1)
    assert float(body["estimated_usd"]) == 0


async def test_a_press_preview_refuses_a_run_whose_outputs_cannot_be_regraded(
    client, api_app, session, users, task, tmp_path
):
    """The preview runs the press's evidence check, so a run whose retained outputs
    are gone is refused there too and the count never promises it."""
    source, _, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="preview-gone"
    )
    source.environment = "gcpbatch"
    source.output_dir = None
    source.retained_output_ref = None
    await session.flush()
    group_id = await _group_of(session, task, [source])

    preview = await _press(
        client,
        group_id,
        await _openai_key(client, "preview_gone"),
        key="p",
        dry_run=True,
    )

    assert preview.status_code == 202, preview.text
    body = preview.json()
    assert (body["to_grade_count"], body["refused_count"]) == (0, 1)
    assert body["refused_reasons"] == {"retained agent outputs are unavailable": 1}


async def test_the_adders_own_active_run_on_the_task_blocks_no_judge(
    client, api_app, session, users, task, tmp_path
):
    """Another judge's grading is outside the one-active-run rule, so an unrelated run
    of the adder on that task does not refuse it (Codex, PR 1171)."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="active-elsewhere"
    )
    session.add(
        JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            submitted_by=OWNER,
            task_id=task.task_id,
            status=RunStatus.RUNNING,
            harbor_job_config={},
            estimated_usd=None,
        )
    )
    await session.flush()

    added = await _add_judge(
        client, trial.trial_id, JUDGE_A, await _openai_key(client, "active_elsewhere")
    )

    assert added.status_code == 202, added.text


async def test_the_grades_panel_lists_every_grading_with_the_counted_one_first(
    client, api_app, session, users, task, tmp_path
):
    """From the original or any grading's trial, the list is the same: the counted
    launch grade first and marked, then each judge's grading with its reward."""
    _, trial, _ = await _scored_source(
        client, api_app, session, task, tmp_path, suffix="panel"
    )
    credential = await _openai_key(client, "panel")
    first = await _add_judge(client, trial.trial_id, JUDGE_A, credential)
    graded_a = await _finish(session, task, first.json()["job_id"], reward=0.9)
    second = await _add_judge(client, trial.trial_id, JUDGE_B, credential)
    await _finish(session, task, second.json()["job_id"], reward=0.1)

    from_original = await client.get(
        f"/trials/{trial.trial_id}/gradings", headers=as_user(OWNER)
    )
    from_grading = await client.get(
        f"/trials/{graded_a.trial_id}/gradings", headers=as_user(OWNER)
    )

    assert from_original.status_code == 200, from_original.text
    rows = from_original.json()
    assert from_grading.json() == rows
    assert (rows[0]["purpose"], rows[0]["counted"], rows[0]["reward"]) == (
        "original",
        True,
        0.4,
    )
    assert rows[0]["judge"] == {"backend": "codex", "model": None, "effort": None}
    # One test transaction stamps both jobs with the same `submitted_at`, so the two
    # later rows are compared without their order.
    assert sorted(
        (r["purpose"], r["counted"], r["judge"]["model"], r["reward"]) for r in rows[1:]
    ) == [
        ("additional", False, "gpt-5.4", 0.9),
        ("additional", False, "gpt-5.4-mini", 0.1),
    ]
