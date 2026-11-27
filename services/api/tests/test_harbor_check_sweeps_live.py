"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import sqlalchemy as sa
from harbor_check_sweep_test_support import (
    _attach_members,
    _custom_benchmark,
    _patch_lane,
    _return_async,
)
from run_groups_api_support import _benchmark, _digest
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    CustomBenchmark,
    HarborCheckSweep,
    JobSubmission,
    Task,
    User,
)
from ge_api.services.harbor_check_sweeps import (
    SweepSource,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def test_sweep_live_subject_follows_benchmark_read_access(
    client, session, users, api_app, monkeypatch
) -> None:
    """Sweeps notify `harbor_sweep:{source_id}` gated by benchmark read access."""
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.live_changes import readable_subjects

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _ = await _benchmark(session, count=1)
    bm_id, _ = await _custom_benchmark(session, users["admin"], "live-priv", count=1)

    triggers = set(
        await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = "
                "CAST('harbor_check_sweeps' AS regclass) "
                "AND tgname LIKE 'live_change_%'"
            )
        )
    )
    assert triggers == {"live_change_write", "live_change_update"}

    ds_subject = f"harbor_sweep:{dataset_id}"
    bm_subject = f"harbor_sweep:{bm_id}"
    for who, expected in (
        (users["admin"], {ds_subject, bm_subject}),
        (users["contributor"], {ds_subject}),
    ):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        assert (
            await readable_subjects(session, viewer, [ds_subject, bm_subject])
            == expected
        )


async def test_sweep_live_notify_emits_channel_and_source_payload_on_commit(
    api_app, isolated_engine, monkeypatch
) -> None:
    """Inserting and cancelling a sweep commits `harbor_sweep:<source_id>` on LISTEN."""
    import asyncpg
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.services.harbor_check_sweeps import (
        cancel_harbor_check_sweep,
        start_harbor_check_sweep,
    )
    from ge_api.services.live_changes import LIVE_CHANNEL
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        lambda selection, **_k: _return_async(
            (selection.provider, {"project_id": "p", "region": "r"})
        ),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"live-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Live"))
        await seed.flush()
        await _claude(seed, owner)
        task = Task(
            task_id=uuid4(),
            org="live-org",
            name=f"live-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"live-{uuid4()}"),
            archive_digest=_digest(f"live-b-{uuid4()}"),
            contributor_id=owner,
            title="Live notify task",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Live Listen BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, bm])
        await _attach_members(seed, bm.benchmark_id, [task])
        await seed.flush()
        bm_id = bm.benchmark_id

    raw_url = isolated_engine.url.render_as_string(hide_password=False).replace(
        "+asyncpg", ""
    )
    conn = await asyncpg.connect(raw_url)
    notices: list[tuple[str, str]] = []
    ready = asyncio.Event()

    def on_notice(_conn, _pid, channel, payload) -> None:
        """Capture every pg_notify payload emitted on ge_live_changes."""
        notices.append((channel, payload))
        if payload == f"harbor_sweep:{bm_id}":
            ready.set()

    await conn.add_listener(LIVE_CHANNEL, on_notice)
    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    try:
        async with factory() as start_session:
            sweep = await start_harbor_check_sweep(
                start_session,
                api_app.state.services,
                principal,
                source=SweepSource("custom", bm_id),
                tasks=[task],
                estimated_usd=0.10,
            )
            await start_session.commit()
        await asyncio.wait_for(ready.wait(), timeout=5.0)
        assert (LIVE_CHANNEL, f"harbor_sweep:{bm_id}") in notices

        ready.clear()
        notices.clear()
        async with factory() as cancel_session:
            loaded = await cancel_session.get(HarborCheckSweep, sweep.sweep_id)
            assert loaded is not None
            await cancel_harbor_check_sweep(cancel_session, principal, loaded)
            await cancel_session.commit()
        await asyncio.wait_for(ready.wait(), timeout=5.0)
        assert (LIVE_CHANNEL, f"harbor_sweep:{bm_id}") in notices
    finally:
        await conn.remove_listener(LIVE_CHANNEL, on_notice)
        await conn.close()


async def test_external_check_notifies_both_active_sweeps_carrying_its_task(
    isolated_engine, api_app, monkeypatch
) -> None:
    """An external Harbor check notifies every running sweep containing that task."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"multi-notify-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Multi"))
        await seed.flush()
        await _claude(seed, owner)
        shared = Task(
            task_id=uuid4(),
            org="multi-org",
            name=f"shared-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"shared-{uuid4()}"),
            archive_digest=_digest(f"shared-b-{uuid4()}"),
            contributor_id=owner,
            title="Shared task",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        lead_one = Task(
            task_id=uuid4(),
            org="multi-org",
            name=f"lead1-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"lead1-{uuid4()}"),
            archive_digest=_digest(f"lead1-b-{uuid4()}"),
            contributor_id=owner,
            title="Lead 1",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        lead_two = Task(
            task_id=uuid4(),
            org="multi-org",
            name=f"lead2-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"lead2-{uuid4()}"),
            archive_digest=_digest(f"lead2-b-{uuid4()}"),
            contributor_id=owner,
            title="Lead 2",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        ext_bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="External BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        bm_one = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Active One",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        bm_two = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Active Two",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([shared, lead_one, lead_two, ext_bm, bm_one, bm_two])
        await _attach_members(seed, ext_bm.benchmark_id, [shared])
        await _attach_members(seed, bm_one.benchmark_id, [lead_one, shared])
        await _attach_members(seed, bm_two.benchmark_id, [lead_two, shared])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as s:
        s1 = await start_harbor_check_sweep(
            s,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm_one.benchmark_id),
            tasks=[lead_one, shared],
            estimated_usd=0.10,
        )
        s2 = await start_harbor_check_sweep(
            s,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm_two.benchmark_id),
            tasks=[lead_two, shared],
            estimated_usd=0.10,
        )
        ext = await start_harbor_check_sweep(
            s,
            api_app.state.services,
            principal,
            source=SweepSource("custom", ext_bm.benchmark_id),
            tasks=[shared],
            estimated_usd=0.10,
        )
        await s.commit()
        assert ext.current_job_id is not None
        ext_job_id = ext.current_job_id

    heard: list[str] = []
    async with isolated_engine.connect() as listener_conn:
        raw = (await listener_conn.get_raw_connection()).driver_connection
        await raw.add_listener(
            "ge_live_changes", lambda _c, _p, _ch, payload: heard.append(payload)
        )
        async with factory() as rec:
            await record_harbor_checks(
                rec, ext_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
            )
            await rec.commit()
        await listener_conn.execute(sa.text("SELECT 1"))

    assert f"harbor_sweep:{s1.source_id}" in heard
    assert f"harbor_sweep:{s2.source_id}" in heard


async def test_external_check_does_not_notify_finished_sweeps(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Finished sweeps receive no harbor_sweep notifications from later task checks."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"fin-notify-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Finished"))
        await seed.flush()
        await _claude(seed, owner)
        shared = Task(
            task_id=uuid4(),
            org="fin-org",
            name=f"fin-shared-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"fin-shared-{uuid4()}"),
            archive_digest=_digest(f"fin-shared-b-{uuid4()}"),
            contributor_id=owner,
            title="Finished shared",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        done_bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Done BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        ext_bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="External BM 2",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([shared, done_bm, ext_bm])
        await _attach_members(seed, done_bm.benchmark_id, [shared])
        await _attach_members(seed, ext_bm.benchmark_id, [shared])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as s:
        finished = await start_harbor_check_sweep(
            s,
            api_app.state.services,
            principal,
            source=SweepSource("custom", done_bm.benchmark_id),
            tasks=[shared],
            estimated_usd=0.10,
        )
        assert finished.current_job_id is not None
        finished_job = await s.get(JobSubmission, finished.current_job_id)
        assert finished_job is not None
        finished_job.status = RunStatus.FAILED
        await record_harbor_checks(
            s, finished.current_job_id, run_status=RunStatus.FAILED, output_dir=None
        )
        finished.status = "done"
        finished.current_job_id = None
        await s.commit()

    heard: list[str] = []
    async with isolated_engine.connect() as listener_conn:
        raw = (await listener_conn.get_raw_connection()).driver_connection
        await raw.add_listener(
            "ge_live_changes", lambda _c, _p, _ch, payload: heard.append(payload)
        )
        async with factory() as rec:
            ext = await start_harbor_check_sweep(
                rec,
                api_app.state.services,
                principal,
                source=SweepSource("custom", ext_bm.benchmark_id),
                tasks=[shared],
                estimated_usd=0.10,
            )
            await rec.commit()
            assert ext.current_job_id is not None
        await listener_conn.execute(sa.text("SELECT 1"))

    assert f"harbor_sweep:{finished.source_id}" not in heard
    assert f"harbor_sweep:{ext.source_id}" in heard


async def test_cancelled_sweep_notifies_when_its_inflight_check_finishes(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Cancelling a sweep still wakes when its in-flight Harbor check finishes."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.harbor_check_sweeps import (
        cancel_harbor_check_sweep,
        start_harbor_check_sweep,
    )
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"cancel-live-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="CancelLive"))
        await seed.flush()
        await _claude(seed, owner)
        task = Task(
            task_id=uuid4(),
            org="clive-org",
            name=f"clive-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"clive-{uuid4()}"),
            archive_digest=_digest(f"clive-b-{uuid4()}"),
            contributor_id=owner,
            title="Cancel live",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Cancel Live BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, bm])
        await _attach_members(seed, bm.benchmark_id, [task])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as s:
        sweep = await start_harbor_check_sweep(
            s,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm.benchmark_id),
            tasks=[task],
            estimated_usd=0.10,
        )
        await s.commit()
        assert sweep.current_job_id is not None
        inflight_job_id = sweep.current_job_id
        await cancel_harbor_check_sweep(s, principal, sweep)

    heard: list[str] = []
    async with isolated_engine.connect() as listener_conn:
        raw = (await listener_conn.get_raw_connection()).driver_connection
        await raw.add_listener(
            "ge_live_changes", lambda _c, _p, _ch, payload: heard.append(payload)
        )
        async with factory() as rec:
            await record_harbor_checks(
                rec, inflight_job_id, run_status=RunStatus.CANCELLED, output_dir=None
            )
            await rec.commit()
        await listener_conn.execute(sa.text("SELECT 1"))

    assert f"harbor_sweep:{sweep.source_id}" in heard


async def test_inactive_harbor_check_never_overwrites_subject_gate_projection(
    session, users
) -> None:
    """An inactive Harbor check finishing later must not clobber gate state."""
    from datetime import UTC, datetime

    from ge_api.db.tables import (
        GateHistory,
        HarborCheckRun,
        ValidityGateResult,
        ValidityGateRun,
    )
    from ge_api.services.gate import GATE_KIND, record_gate_result
    from ge_core.models.task import GateOutcome

    digest = _digest(f"superseded-{uuid4()}")
    task = Task(
        task_id=uuid4(),
        org="superseded-org",
        name=f"superseded-{uuid4().hex[:6]}",
        version=1,
        digest=digest,
        archive_digest=_digest(f"superseded-b-{uuid4()}"),
        contributor_id=users["contributor"],
        title="Superseded gate projection",
        domain="testing",
        provenance=TaskProvenance.CONTRIBUTED,
        difficulty="medium",
        category="coding",
    )
    session.add(task)
    await session.flush()

    history = GateHistory(
        history_id=uuid4(),
        task_id=task.task_id,
        digest=digest,
        checked_at=datetime.now(UTC),
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        quality_check_notes="Harbor check: pass",
        n_rungs=2,
    )
    session.add(history)
    await session.flush()

    gate = ValidityGateResult(
        task_id=task.task_id,
        digest=digest,
        schema_valid=True,
        canary_present=True,
        nop_reward=0.0,
        oracle_reward=1.0,
        quality_check_passed=True,
        quality_check_notes="Harbor check: pass",
        checked_at=datetime.now(UTC),
        evidence_history_id=history.history_id,
    )
    session.add(gate)

    stale_job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=stale_job_id,
            kind=GATE_KIND,
            submitted_by=users["contributor"],
            status=RunStatus.RUNNING,
            environment="gcpbatch",
            harbor_job_config={},
        )
    )
    await session.flush()
    stale_gate_run = ValidityGateRun(
        job_id=stale_job_id,
        task_id=task.task_id,
        digest=digest,
        rung=None,
        oracle_authorized=True,
    )
    session.add(stale_gate_run)
    await session.flush()
    stale_run = HarborCheckRun(
        job_id=stale_job_id,
        task_id=task.task_id,
        active=False,
        agent="claude-code",
        model="claude-sonnet-5-5",
        harbor_version="0.25.0",
    )
    session.add(stale_run)
    await session.commit()

    await record_gate_result(
        session, stale_job_id, run_status=RunStatus.SUCCEEDED, run_error=None
    )
    await record_harbor_checks(
        session, stale_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    await session.commit()

    await session.refresh(gate)
    await session.refresh(stale_run)
    await session.refresh(stale_gate_run)
    assert stale_run.recorded_at is not None
    assert stale_run.active is False
    assert stale_gate_run.result_recorded_at is not None
    assert gate.quality_check_passed is True
    assert gate.quality_check_notes == "Harbor check: pass"
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward == 1.0
    assert gate.evidence_history_id == history.history_id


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


async def test_record_harbor_checks_without_report_stores_sql_null(
    isolated_engine,
) -> None:
    """Missing reports store SQL NULL (matching report IS NULL), not JSON 'null'."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import HarborCheckRun, ValidityGateResult, ValidityGateRun
    from ge_api.services.gate import GATE_KIND

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    digest = _digest(f"sql-null-{uuid4()}")
    task_id = uuid4()
    active_job_id = uuid4()
    cancelled_job_id = uuid4()
    user_id = f"sqlnull-{uuid4().hex[:8]}"

    async with factory() as seed:
        seed.add(User(user_id=user_id, role=Role.CONTRIBUTOR, display_name="NullCheck"))
        await seed.flush()
        seed.add(
            Task(
                task_id=task_id,
                org="sql-null-org",
                name=f"sqlnull-{uuid4().hex[:6]}",
                version=1,
                digest=digest,
                archive_digest=_digest(f"sql-null-b-{uuid4()}"),
                contributor_id=user_id,
                title="SQL null report",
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
                quality_check_passed=False,
                quality_check_notes="pending",
                checked_at=datetime.now(UTC),
            )
        )
        for job_id in (active_job_id, cancelled_job_id):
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
        for job_id in (active_job_id, cancelled_job_id):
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
                job_id=active_job_id,
                task_id=task_id,
                active=True,
                agent="claude-code",
                model="claude-sonnet-5-5",
                harbor_version="0.25.0",
            )
        )
        seed.add(
            HarborCheckRun(
                job_id=cancelled_job_id,
                task_id=task_id,
                active=False,
                agent="claude-code",
                model="claude-sonnet-5-5",
                harbor_version="0.25.0",
            )
        )
        await seed.commit()

    async with factory() as work:
        await record_harbor_checks(
            work, active_job_id, run_status=RunStatus.FAILED, output_dir=None
        )
        await record_harbor_checks(
            work, cancelled_job_id, run_status=RunStatus.CANCELLED, output_dir=None
        )
        await work.commit()

    async with factory() as verify:
        matched = set(
            await verify.scalars(
                sa.select(HarborCheckRun.job_id).where(
                    HarborCheckRun.job_id.in_((active_job_id, cancelled_job_id)),
                    HarborCheckRun.report.is_(None),
                )
            )
        )
        assert matched == {active_job_id, cancelled_job_id}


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
