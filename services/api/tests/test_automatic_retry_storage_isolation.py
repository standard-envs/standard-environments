"""Automatic retry decisions when one retained Batch source is unavailable."""

from __future__ import annotations

import json
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import test_run_groups_api_retry as retry_tests
from google.api_core.exceptions import ServiceUnavailable
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunnerHandle,
    Task,
)
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase

RETRIES_LOGGER = "ge_api.services.run_group_retries"


def _deferral_logs(caplog, job_id: UUID) -> list[str]:
    """The cause each deferral log line names for *job_id*."""
    lines = (record.getMessage() for record in caplog.records)
    return [
        line.rsplit("cause=", 1)[1]
        for line in lines
        if "automatic retry deferred" in line and str(job_id) in line
    ]


# Review finding shown invalid: this builder returns a handle and can stamp
# an agent failure. The regrade fixture inserts the runner row and fails the
# source itself, so one shared helper would be a mode flag neither caller uses.
async def _retained_batch_phase(
    source, task, storage, root: Path, *, agent_failed: bool = False
) -> tuple[str, UUID]:
    """Store a single agent-only Batch phase as the production runner ships it."""
    # Review finding shown invalid: this module uses the path once, the literal was
    # already duplicated on main, and 64 API test files build parents[3] inline too,
    # so a shared constant would be a single-use abstraction.
    recovery = (
        Path(__file__).resolve().parents[3]
        / "services/worker/tests/data/harbor_criterion_judged_v1/recovery"
    )
    phase = root / str(source.job_id) / "phase"
    job_dir = phase / "jobs" / str(source.job_id)
    shutil.copytree(recovery, job_dir)
    trial_dir = next(path.parent for path in job_dir.glob("*/result.json"))
    result_path = trial_dir / "result.json"
    result = json.loads(result_path.read_text())
    trial_id = uuid4()
    result["id"] = str(trial_id)
    result["config"]["job_id"] = str(source.job_id)
    result["config"]["verifier"]["disable"] = True
    result["verifier_result"] = result["verifier"] = None
    if agent_failed:
        result["exception_info"] = {"exception_type": "AgentAuthenticationError"}
    result_path.write_text(json.dumps(result))
    shutil.rmtree(trial_dir / "verifier")
    job_result_path = job_dir / "result.json"
    job_result = json.loads(job_result_path.read_text())
    job_result["id"] = str(source.job_id)
    for evaluation in job_result["stats"]["evals"].values():
        evaluation["metrics"] = []
        evaluation["reward_stats"] = {}
    job_result_path.write_text(json.dumps(job_result))
    trial_lock_path = trial_dir / "lock.json"
    trial_lock = json.loads(trial_lock_path.read_text())
    trial_lock["task"]["digest"] = task.digest
    trial_lock["verifier"]["disable"] = True
    trial_lock_path.write_text(json.dumps(trial_lock))
    config_path = trial_dir / "config.json"
    config = json.loads(config_path.read_text())
    config["job_id"] = str(source.job_id)
    config["verifier"] = {"disable": True}
    config_path.write_text(json.dumps(config))
    job_lock_path = job_dir / "lock.json"
    job_lock = json.loads(job_lock_path.read_text())
    for locked_trial in job_lock["trials"]:
        locked_trial["task"]["digest"] = task.digest
        locked_trial["verifier"]["disable"] = True
    job_lock_path.write_text(json.dumps(job_lock))
    state = phase / "evidence" / (".harbor-state-" + "a" * 32)
    state.mkdir(parents=True)
    (state / "hmac.key").write_bytes(b"k")
    # Review finding shown invalid: this matches the retained Batch phase the
    # regrade fixture stores, including an empty child-exit file. The production
    # writer needs a runtime record this tree does not carry, and this test
    # does not read the exit proof.
    (state / "child-exit.json").write_text("{}")
    digest = (await storage.put_dir_layered(phase)).digest
    source.environment = "gcpbatch"
    source.failure_stage = "grader"
    source.failure_reason = "capacity_unavailable"
    source.failure_retryable = True
    source.retained_output_ref = f"cas:{digest}:{source.job_id}"
    handle = GcpBatchHandle(
        job_id=source.job_id,
        project="p",
        region="r",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(
            state="SUCCEEDED", harbor_status="succeeded", output_digest=digest
        ),
        grader=PhaseRecord(state="FAILED"),
    )
    return handle.model_dump_json(), trial_id


async def _current_jobs(session) -> dict[UUID, UUID]:
    """Each group's current job as the scheduler left it; one slot per group here."""
    rows = await session.execute(
        sa.select(
            RunGroupAttemptSlot.group_id, RunGroupAttemptCurrentExecution.job_id
        ).join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
    )
    return dict(rows.tuples().all())


async def _one_slot_sources(api_app, factory, monkeypatch, names: list[str]):
    """Failed retry sources in one-slot groups, as a split Batch phase requires."""
    make_request = retry_tests._request_with_retry

    def one_attempt(*args, **kwargs):
        """Create one-slot groups."""
        request = make_request(*args, **kwargs)
        request["run"]["n_attempts"] = 1
        return request

    monkeypatch.setattr(retry_tests, "_request_with_retry", one_attempt)
    return await retry_tests._failed_retry_sources(api_app, factory, names)


@pytest.mark.parametrize("unavailable_first", [True, False])
@pytest.mark.parametrize("healthy_is_batch", [False, True], ids=["mixed", "batch"])
async def test_unavailable_batch_source_does_not_roll_back_healthy_retry(
    api_app,
    isolated_engine,
    bundle_storage,
    tmp_path,
    monkeypatch,
    caplog,
    unavailable_first,
    healthy_is_batch,
) -> None:
    """A healthy decision commits while the unavailable source waits for recovery."""
    from ge_api.services import regrade

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    pairs = await _one_slot_sources(
        api_app, factory, monkeypatch, ["unavailable", "healthy"]
    )
    (_, unavailable_id), (_, healthy_id) = pairs
    now = datetime.now(UTC)
    async with factory.begin() as seed:
        unavailable = await seed.get(JobSubmission, unavailable_id)
        healthy = await seed.get(JobSubmission, healthy_id)
        assert unavailable is not None and healthy is not None
        task = await seed.get(Task, unavailable.task_id)
        assert task is not None
        handle, trial_id = await _retained_batch_phase(
            unavailable, task, bundle_storage, tmp_path
        )
        seed.add(
            RunnerHandle(job_id=unavailable_id, provider="gcpbatch", handle=handle)
        )
        if healthy_is_batch:
            handle, _ = await _retained_batch_phase(
                healthy, task, bundle_storage, tmp_path
            )
            seed.add(
                RunnerHandle(job_id=healthy_id, provider="gcpbatch", handle=handle)
            )
        unavailable.finished_at = now - timedelta(seconds=2 if unavailable_first else 1)
        healthy.finished_at = now - timedelta(seconds=1 if unavailable_first else 2)

    original_load = regrade.load_phase_tree
    unavailable_store = True

    async def load_with_outage(job_id, *args, **kwargs):
        """Fail only this source's storage read until the provider recovers."""
        if job_id == unavailable_id and unavailable_store:
            raise ServiceUnavailable("temporary source-store outage")
        return await original_load(job_id, *args, **kwargs)

    monkeypatch.setattr(regrade, "load_phase_tree", load_with_outage)
    monkeypatch.setattr(
        type(bundle_storage),
        "is_transient",
        lambda _self, exc: isinstance(exc, ServiceUnavailable),
    )
    # The worker's session: the prefetch closes it before a tree read, then it commits.
    with caplog.at_level(logging.WARNING, logger=RETRIES_LOGGER):
        async with factory() as retry:
            first = await schedule_automatic_run_group_retries(
                retry, now=now, limit=10, storage=bundle_storage
            )
            await retry.commit()
    assert first.sources == (healthy_id,)
    assert first.deferred == (unavailable_id,)
    assert _deferral_logs(caplog, unavailable_id) == ["ServiceUnavailable"]
    # A deferred source stays due but is not held, so the drain backs off first.
    assert first.held == ()

    async with factory() as check:
        current = await _current_jobs(check)
        assert current[pairs[0][0]] == unavailable_id
        assert current[pairs[1][0]] != healthy_id
        failed = await check.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == unavailable_id
            )
        )
        assert failed is not None and failed.automatic_retry_decision is None
        healthy_replacement = current[pairs[1][0]]

    unavailable_store = False
    async with factory() as retry:
        second = await schedule_automatic_run_group_retries(
            retry,
            now=now,
            limit=10,
            storage=bundle_storage,
        )
        await retry.commit()
    assert second.sources == (unavailable_id,)
    async with factory() as check:
        current = await _current_jobs(check)
        assert current[pairs[0][0]] != unavailable_id
        assert current[pairs[1][0]] == healthy_replacement
        replacement = await check.get(JobSubmission, current[pairs[0][0]])
        assert replacement is not None
        assert replacement.source_agent_provenance == {
            "outcome": "succeeded",
            "trial_id": str(trial_id),
        }


async def test_automatic_retry_refuses_a_verified_failed_batch_agent(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The automatic scheduler never replaces a proven failed source agent."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    ((_, source_id),) = await _one_slot_sources(
        api_app, factory, monkeypatch, ["failed-source"]
    )
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        task = await seed.get(Task, source.task_id)
        assert task is not None
        handle, _ = await _retained_batch_phase(
            source, task, bundle_storage, tmp_path, agent_failed=True
        )
        seed.add(RunnerHandle(job_id=source_id, provider="gcpbatch", handle=handle))

    async with factory() as retry:
        result = await schedule_automatic_run_group_retries(
            retry, now=datetime.now(UTC), limit=10, storage=bundle_storage
        )
        await retry.commit()
    assert (result.evaluated, result.created, result.refused) == (1, 0, 1)
    async with factory() as check:
        execution = await check.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == source_id
            )
        )
        assert execution is not None
        assert execution.automatic_retry_decision == "replacement_refused"
        assert "source agent failed" in execution.automatic_retry_error


async def _source_that_moves_once(
    api_app, factory, bundle_storage, tmp_path, monkeypatch, name: str
):
    """A retained Batch source whose stored ref moves once during its tree read; returns
    its group, job, trial and a callable that restores the ref."""
    from ge_api.services import regrade

    ((group_id, source_id),) = await _one_slot_sources(
        api_app, factory, monkeypatch, [name]
    )
    async with factory.begin() as seed:
        source = await seed.get(JobSubmission, source_id)
        assert source is not None
        task = await seed.get(Task, source.task_id)
        assert task is not None
        handle, trial_id = await _retained_batch_phase(
            source, task, bundle_storage, tmp_path
        )
        seed.add(RunnerHandle(job_id=source_id, provider="gcpbatch", handle=handle))
        stored_ref = source.retained_output_ref

    async def store_ref(ref: str | None) -> None:
        """Write the source's stored output ref, as a concurrent writer could."""
        async with factory.begin() as writer:
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == source_id)
                .values(retained_output_ref=ref)
            )

    original_load = regrade.load_phase_tree
    moved = False

    async def load_then_move(job_id, *args, **kwargs):
        """Read the tree, then move the source's stored ref once."""
        nonlocal moved
        tree = await original_load(job_id, *args, **kwargs)
        if not moved:
            moved = True
            await store_ref(f"{stored_ref}-moved")
        return tree

    monkeypatch.setattr(regrade, "load_phase_tree", load_then_move)
    return group_id, source_id, trial_id, lambda: store_ref(stored_ref)


async def test_a_source_that_changes_during_its_read_is_decided_on_the_next_pass(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch, caplog
) -> None:
    """A source whose stored ref moves during its evidence read waits, not refused."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    group_id, source_id, trial_id, restore_ref = await _source_that_moves_once(
        api_app, factory, bundle_storage, tmp_path, monkeypatch, "moving-source"
    )
    now = datetime.now(UTC)
    with caplog.at_level(logging.WARNING, logger=RETRIES_LOGGER):
        async with factory() as retry:
            first = await schedule_automatic_run_group_retries(
                retry, now=now, limit=10, storage=bundle_storage
            )
            await retry.commit()
    assert first.deferred == (source_id,)
    assert (first.created, first.refused) == (0, 0)
    assert _deferral_logs(caplog, source_id) == ["SourceChangedDuringRead"]
    async with factory() as check:
        execution = await check.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == source_id
            )
        )
        assert execution is not None and execution.automatic_retry_decision is None

    await restore_ref()
    async with factory() as retry:
        second = await schedule_automatic_run_group_retries(
            retry, now=now, limit=10, storage=bundle_storage
        )
        await retry.commit()
    assert second.sources == (source_id,)
    async with factory() as check:
        current = await _current_jobs(check)
        replacement = await check.get(JobSubmission, current[group_id])
        assert replacement is not None and current[group_id] != source_id
        assert replacement.source_agent_provenance == {
            "outcome": "succeeded",
            "trial_id": str(trial_id),
        }


async def test_an_operator_regrade_skips_a_source_that_changes_during_its_read(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The press reports the skip and stores no decision, so the next press recovers."""
    from run_groups_api_support import USER

    from ge_api.services.run_group_retries import (
        GradingRegrade,
        retry_run_group_failures,
    )
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    group_id, source_id, trial_id, restore_ref = await _source_that_moves_once(
        api_app, factory, bundle_storage, tmp_path, monkeypatch, "moving-operator"
    )
    async with factory.begin() as seed:
        await seed.execute(
            sa.update(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.job_id == source_id)
            .values(
                automatic_retry_decision="replacement_refused",
                automatic_retry_error="capacity unavailable",
                automatic_retry_evaluated_at=datetime.now(UTC),
            )
        )
    regrade = GradingRegrade(
        meter=api_app.state.services.meter,
        storage=bundle_storage,
        estimated_tokens_per_trial=1000,
        blended_usd_per_million_tokens=1.0,
        may_spend_owner_keys=True,
        lane_refusal=lambda _: None,
    )

    async def press(key: str):
        """One operator Regrade request under *key*."""
        async with factory() as retry:
            result = await retry_run_group_failures(
                retry,
                group_id,
                Principal(user_id=USER, role=Role.CONTRIBUTOR),
                meter=api_app.state.services.meter,
                idempotency_key=key,
                reason_codes=None,
                max_replacements=1,
                now=datetime.now(UTC),
                may_spend_owner_keys=True,
                regrade=regrade,
            )
            await retry.commit()
        return result

    result = await press("moving-operator")
    assert (result.created_count, result.skipped_count) == (0, 1)
    assert set(result.skipped_details) == {
        "retained source agent outcome is unavailable"
    }
    async with factory() as check:
        assert (await _current_jobs(check))[group_id] == source_id
        execution = await check.scalar(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == source_id
            )
        )
        assert execution is not None
        assert execution.automatic_retry_error == "capacity unavailable"

    await restore_ref()
    second = await press("moving-operator-again")
    assert (second.created_count, second.skipped_count) == (1, 0)
    async with factory() as check:
        replacement = await check.get(
            JobSubmission, (await _current_jobs(check))[group_id]
        )
        assert replacement is not None and replacement.job_id != source_id
        assert replacement.source_agent_provenance == {
            "outcome": "succeeded",
            "trial_id": str(trial_id),
        }
