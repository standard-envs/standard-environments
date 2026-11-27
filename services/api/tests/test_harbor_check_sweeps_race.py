"""Concurrent supersede and active-claim race tests for Harbor checks."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import sqlalchemy as sa
from run_groups_api_support import _digest

from ge_api.db.tables import JobSubmission, Task, User
from ge_api.services.harbor_checks import record_harbor_checks
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def test_superseded_committed_harbor_check_leaves_gate_projection_unchanged(
    isolated_engine, monkeypatch
) -> None:
    """Superseding between read and guarded write in either recorder preserves gate."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    import ge_api.services.gate as gate_svc
    import ge_api.services.harbor_checks as hc_svc
    from ge_api.db.tables import (
        HarborCheckRun,
        ValidityGateResult,
        ValidityGateRun,
    )
    from ge_api.services.gate import GATE_KIND, record_gate_result

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    digest = _digest(f"superseded-race-{uuid4()}")
    task_id = uuid4()
    stale_job_id = uuid4()
    stale_job_id_2 = uuid4()
    user_id = f"superseded-{uuid4().hex[:8]}"

    async with factory() as seed_session:
        seed_session.add(
            User(
                user_id=user_id,
                role=Role.CONTRIBUTOR,
                display_name="Contributor",
            )
        )
        await seed_session.flush()
        seed_session.add(
            Task(
                task_id=task_id,
                org="superseded-race-org",
                name=f"superseded-{uuid4().hex[:6]}",
                version=1,
                digest=digest,
                archive_digest=_digest(f"superseded-race-b-{uuid4()}"),
                contributor_id=user_id,
                title="Superseded race projection",
                domain="testing",
                provenance=TaskProvenance.CONTRIBUTED,
                difficulty="medium",
                category="coding",
            )
        )
        await seed_session.flush()
        seed_session.add(
            ValidityGateResult(
                task_id=task_id,
                digest=digest,
                schema_valid=True,
                canary_present=True,
                nop_reward=0.0,
                oracle_reward=1.0,
                quality_check_passed=True,
                quality_check_notes="Harbor check: pass",
                checked_at=datetime.now(UTC),
            )
        )
        for job_id in (stale_job_id, stale_job_id_2):
            seed_session.add(
                JobSubmission(
                    job_id=job_id,
                    kind=GATE_KIND,
                    submitted_by=user_id,
                    status=RunStatus.RUNNING,
                    environment="gcpbatch",
                    harbor_job_config={},
                )
            )
        await seed_session.flush()
        for job_id in (stale_job_id, stale_job_id_2):
            seed_session.add(
                ValidityGateRun(
                    job_id=job_id,
                    task_id=task_id,
                    digest=digest,
                    rung=None,
                    oracle_authorized=True,
                )
            )
        await seed_session.flush()
        seed_session.add(
            HarborCheckRun(
                job_id=stale_job_id,
                task_id=task_id,
                active=True,
                agent="claude-code",
                model="claude-sonnet-5-5",
                harbor_version="0.25.0",
            )
        )
        await seed_session.commit()

    async def _supersede_committed(target_job_id) -> None:
        """Commit active=False on target_job_id in an independent session."""
        async with factory() as superseder_session:
            await superseder_session.execute(
                sa.update(HarborCheckRun)
                .where(HarborCheckRun.job_id == target_job_id)
                .values(active=False)
            )
            await superseder_session.commit()

    orig_read_rungs = gate_svc._read_rungs
    gate_seam_calls = 0

    async def _supersede_before_gate_write(session, job_id):
        """Supersede the run after record_gate_result reads it and before write."""
        nonlocal gate_seam_calls
        if job_id == stale_job_id:
            gate_seam_calls += 1
            await _supersede_committed(stale_job_id)
        return await orig_read_rungs(session, job_id)

    monkeypatch.setattr(gate_svc, "_read_rungs", _supersede_before_gate_write)
    async with factory() as gate_session:
        await record_gate_result(
            gate_session,
            stale_job_id,
            run_status=RunStatus.SUCCEEDED,
            run_error=None,
        )
        await gate_session.commit()
    assert gate_seam_calls == 1

    async with factory() as seed_second:
        seed_second.add(
            HarborCheckRun(
                job_id=stale_job_id_2,
                task_id=task_id,
                active=True,
                agent="claude-code",
                model="claude-sonnet-5-5",
                harbor_version="0.25.0",
            )
        )
        await seed_second.commit()

    orig_lock_subject = hc_svc._locked_run_subject
    checks_seam_calls = 0

    async def _supersede_before_checks_write(session, gate_run):
        """Supersede the run after record_harbor_checks reads it and before claim."""
        nonlocal checks_seam_calls
        if gate_run.job_id == stale_job_id_2:
            checks_seam_calls += 1
            await _supersede_committed(stale_job_id_2)
        return await orig_lock_subject(session, gate_run)

    monkeypatch.setattr(hc_svc, "_locked_run_subject", _supersede_before_checks_write)
    async with factory() as checks_session:
        await record_harbor_checks(
            checks_session,
            stale_job_id_2,
            run_status=RunStatus.SUCCEEDED,
            output_dir=None,
        )
        await checks_session.commit()
    assert checks_seam_calls == 1

    async with factory() as check_session:
        gate = await check_session.get(ValidityGateResult, task_id)
        stale_gate_run = await check_session.get(ValidityGateRun, stale_job_id)
        stale_run_2 = await check_session.get(HarborCheckRun, stale_job_id_2)
        assert gate is not None
        assert stale_gate_run is not None
        assert stale_run_2 is not None
        assert stale_gate_run.result_recorded_at is not None
        assert stale_run_2.recorded_at is not None
        assert stale_run_2.active is False
        assert gate.quality_check_passed is True
        assert gate.quality_check_notes == "Harbor check: pass"
        assert gate.nop_reward == 0.0
        assert gate.oracle_reward == 1.0


async def test_uncommitted_supersede_blocks_gate_projection_until_commit(
    isolated_engine,
) -> None:
    """An uncommitted active=False blocks record_gate_result's claim until commit."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import HarborCheckRun, ValidityGateResult, ValidityGateRun
    from ge_api.services.gate import GATE_KIND, record_gate_result

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    digest = _digest(f"uncommitted-superseded-{uuid4()}")
    task_id = uuid4()
    job_id = uuid4()
    user_id = f"uncommitted-{uuid4().hex[:8]}"

    async with factory() as seed:
        seed.add(
            User(user_id=user_id, role=Role.CONTRIBUTOR, display_name="Uncommitted")
        )
        await seed.flush()
        seed.add(
            Task(
                task_id=task_id,
                org="uncommitted-org",
                name=f"uncommitted-{uuid4().hex[:6]}",
                version=1,
                digest=digest,
                archive_digest=_digest(f"uncommitted-b-{uuid4()}"),
                contributor_id=user_id,
                title="Uncommitted supersede task",
                domain="testing",
                provenance=TaskProvenance.CONTRIBUTED,
                difficulty="medium",
                category="coding",
            )
        )
        await seed.flush()
        seed.add(
            ValidityGateResult(
                task_id=task_id,
                digest=digest,
                schema_valid=True,
                canary_present=True,
                nop_reward=0.0,
                oracle_reward=1.0,
                quality_check_passed=True,
                quality_check_notes="Harbor check: pass",
                checked_at=datetime.now(UTC),
            )
        )
        seed.add(
            JobSubmission(
                job_id=job_id,
                kind=GATE_KIND,
                submitted_by=user_id,
                status=RunStatus.RUNNING,
                environment="gcpbatch",
                harbor_job_config={},
            )
        )
        await seed.flush()
        seed.add(
            ValidityGateRun(
                job_id=job_id,
                task_id=task_id,
                digest=digest,
                rung=None,
                oracle_authorized=True,
            )
        )
        await seed.flush()
        seed.add(
            HarborCheckRun(
                job_id=job_id,
                task_id=task_id,
                active=True,
                agent="claude-code",
                model="claude-sonnet-5-5",
                harbor_version="0.25.0",
            )
        )
        await seed.commit()

    recorder_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def _run_recorder() -> None:
        """Run record_gate_result and commit in an independent session."""
        async with factory() as recorder_session:
            pid = await recorder_session.scalar(sa.select(sa.func.pg_backend_pid()))
            assert pid is not None
            recorder_pid.set_result(int(pid))
            await record_gate_result(
                recorder_session,
                job_id,
                run_status=RunStatus.SUCCEEDED,
                run_error=None,
            )
            await recorder_session.commit()

    async with factory() as superseder_session:
        await superseder_session.execute(
            sa.update(HarborCheckRun)
            .where(HarborCheckRun.job_id == job_id)
            .values(active=False)
        )
        recorder_task = asyncio.create_task(_run_recorder())
        for _ in range(200):
            if recorder_task.done():
                break
            if recorder_pid.done():
                async with factory() as probe:
                    waiting = await probe.scalar(
                        sa.text(
                            "SELECT wait_event_type = 'Lock' FROM pg_stat_activity"
                            " WHERE pid = :pid"
                        ),
                        {"pid": recorder_pid.result()},
                    )
                if waiting:
                    break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("recorder neither completed nor waited on row lock")
        assert not recorder_task.done()
        await superseder_session.commit()
    await asyncio.wait_for(recorder_task, timeout=10.0)

    async with factory() as verify:
        gate = await verify.get(ValidityGateResult, task_id)
        gate_run = await verify.get(ValidityGateRun, job_id)
        assert gate is not None
        assert gate_run is not None
        assert gate_run.result_recorded_at is not None
        assert gate.quality_check_passed is True
        assert gate.quality_check_notes == "Harbor check: pass"
        assert gate.nop_reward == 0.0
        assert gate.oracle_reward == 1.0
