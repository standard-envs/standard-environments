"""Zero's read grants equal `/sync/authorize`'s answer for every account after every
committed write, and every table a read rule reads queues the grants it decides."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import visitors
from test_analyze_board_public import _dataset, _round
from test_analyze_board_public import _group as _pool_group
from test_campaign_tables import _campaign
from test_custom_benchmark_rounds_api import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _slot_revision,
    _trial,
)
from test_improvement_issues import _analysis, _issue
from test_stored_leaderboard_page import _saved

from ge_api.db import session as db_session
from ge_api.db.tables import (
    Analysis,
    AnalysisSource,
    AnalyzeGroupStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevisionRun,
    JobSubmission,
    RunGroup,
    RunGroupTaskRevision,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    Task,
    TaskRunReturn,
    User,
    UserCapability,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.jobs import ADDITIONAL_GRADING
from ge_api.db.tables.zero_grants import ZeroGrantee, ZeroReadGrant
from ge_api.db.zero_grant_inputs import GRANT_INPUTS, MARK_PART
from ge_api.services import analyze_parts, analyze_stats, zero_grants
from ge_api.services.zero_grants import (
    EVERYONE,
    GRANT_KINDS,
    PAGE_TABLES,
    PROBES,
    AccountCheck,
    account_drift,
    active_principals,
    expected_grants,
    granted_to,
    projection_drift,
    reconcile,
)
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.plugins.skill2env.contracts import (
    GenerationInput,
    GenerationOptions,
    SkillSource,
)
from ge_core.ports.identity import Capability, Role
from ge_core.ports.runner import RunStatus

pytestmark = pytest.mark.usefixtures("users")

LAB = "dev-lab"
NOW = datetime(2026, 11, 15, tzinfo=UTC)


async def _comparison(session, source: Analysis) -> Analysis:  # noqa: ANN001
    """A comparison its launcher filed over *source*, as a synthesis stores it."""
    comparison = Analysis(
        target_kind="comparison",
        submitted_by=OWNER,
        public_inputs=False,
        producer="run-analysis@0.4.0",
        status="ready",
        baseline_analysis_id=source.analysis_id,
        manifest_digest=source.manifest_digest,
        file_count=source.file_count,
        unpacked_bytes=source.unpacked_bytes,
    )
    session.add(comparison)
    await session.flush()
    session.add(
        AnalysisSource(
            analysis_id=comparison.analysis_id, source_analysis_id=source.analysis_id
        )
    )
    await session.flush()
    return comparison


async def _world(client, session) -> SimpleNamespace:  # noqa: ANN001
    """One of every served kind, shaped as production writes it: an owner's custom
    benchmark with runs, an analysis, its comparison and issue, a saved benchmark
    group with its stored board, judge pairing and page, and a public pool's board."""
    saved, _saved_group, saved_runs = await _saved(client, session)
    bench, tasks = await _benchmark(session, 2)
    group = await _group(session, bench, tasks)
    job, trial = await _trial(session, group, tasks[0])
    stranger_group = await _group(session, bench, tasks, submitted_by=STRANGER)
    analysis = await _analysis(session, group)
    await _comparison(session, analysis)
    issue = await _issue(session, analysis, group)
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    await _pool_group(session, dataset, members)
    session.add(_campaign(dataset))
    await session.commit()
    await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    await reconcile(worker_sessions(session))
    return SimpleNamespace(
        saved=saved,
        saved_runs=saved_runs,
        bench=bench,
        tasks=tasks,
        group=group,
        job=job,
        trial=trial,
        stranger_group=stranger_group,
        analysis=analysis,
        issue=issue,
        dataset=dataset,
    )


async def _gaps(session) -> list[str]:  # noqa: ANN001
    """Where the grants and the old per-request rule disagree, per kind and account:
    `+` a grant the rule refuses, `-` an id the rule allows with no grant, and rows on
    ids that no longer exist."""
    gaps = []
    for kind in GRANT_KINDS:
        ids = set(await session.scalars(kind.every))
        stored = {
            UUID(str(r))
            for r in await session.scalars(
                sa.select(ZeroReadGrant.resource_id).where(
                    ZeroReadGrant.kind == kind.kind
                )
            )
        }
        if stray := stored - ids:
            gaps.append(f"{kind.kind} on gone ids: {sorted(map(str, stray))}")
        for principal in await active_principals(session):
            allowed = await kind.rule(session, principal, ids) if ids else set()
            granted = {
                UUID(str(r))
                for r in await session.scalars(granted_to(principal.user_id, kind.kind))
            }
            if granted != allowed:
                gaps.append(
                    f"{kind.kind} {principal.user_id}: "
                    f"+{sorted(map(str, granted - allowed))} "
                    f"-{sorted(map(str, allowed - granted))}"
                )
    return gaps


Step = Callable[[object, SimpleNamespace], Awaitable[None]]


async def _share(session, w) -> None:  # noqa: ANN001
    """The owner shares the benchmark with a stranger."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=w.bench.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )


async def _unshare(session, w) -> None:  # noqa: ANN001
    """The owner takes the share back."""
    await session.execute(
        sa.delete(CustomBenchmarkShare).where(
            CustomBenchmarkShare.benchmark_id == w.bench.benchmark_id
        )
    )


async def _unshare_with_a_run(session, w) -> None:  # noqa: ANN001
    """A new run lands in the same commit that takes the share back."""
    await _trial(session, w.group, w.tasks[1])
    await _unshare(session, w)


async def _task_public(session, w) -> None:  # noqa: ANN001
    """A task joins the curated benchmark catalogue."""
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == w.tasks[0].task_id)
        .where(Task.visibility != TaskVisibility.BENCHMARK)
        .values(visibility=TaskVisibility.BENCHMARK)
    )


async def _bench_public(session, w) -> None:  # noqa: ANN001
    """The custom benchmark is published, a change every one of its groups reads."""
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == w.bench.benchmark_id)
        .values(visibility="public", published_at=NOW)
    )


async def _owner_moves(session, w) -> None:  # noqa: ANN001
    """The benchmark passes to another account."""
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == w.bench.benchmark_id)
        .values(owner_id=STRANGER)
    )


async def _promote(session, w) -> None:  # noqa: ANN001
    """A member becomes an admin."""
    await session.execute(
        sa.update(User).where(User.user_id == LAB).values(role=Role.ADMIN)
    )


async def _capability(session, w) -> None:  # noqa: ANN001
    """A member gains the review capability."""
    session.add(UserCapability(user_id=LAB, capability=Capability.CAN_REVIEW))


async def _deactivate(session, w) -> None:  # noqa: ANN001
    """The owner's account is switched off."""
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )


async def _reactivate(session, w) -> None:  # noqa: ANN001
    """The owner's account comes back."""
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=True)
    )


async def _revision(session, w) -> None:  # noqa: ANN001
    """The group runs a draft revision in a slot, which makes it private."""
    await _slot_revision(session, w.group, w.tasks[0])


async def _owner_only(session, w) -> None:  # noqa: ANN001
    """The owner hides a group from admins."""
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == w.group.group_id)
        .values(owner_only=True)
    )


async def _submitter_moves(session, w) -> None:  # noqa: ANN001
    """A group is handed to another account."""
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == w.stranger_group.group_id)
        .values(submitted_by=LAB)
    )


async def _new_run(session, w) -> None:  # noqa: ANN001
    """A trial lands, the write a run storm repeats."""
    await _trial(session, w.stranger_group, w.tasks[1], submitted_by=STRANGER)


async def _run_deleted(session, w) -> None:  # noqa: ANN001
    """The stranger's runs on a task are deleted, as a purge removes a submission."""
    await session.execute(
        sa.delete(JobSubmission).where(
            JobSubmission.task_id == w.tasks[1].task_id,
            JobSubmission.submitted_by == STRANGER,
        )
    )


async def _generated(session, w) -> None:  # noqa: ANN001
    """A catalogue task turns out to be generated, its security review not passed."""
    source_model = SkillSource(
        source_kind="upload",
        skill_path="demo",
        name="demo",
        manifest_digest="sha256:" + "f" * 64,
        bundle_digest="a" * 64,
        file_count=1,
        size_bytes=10,
    )
    source = Skill2EnvSource(
        owner_id=OWNER,
        manifest_digest=source_model.manifest_digest,
        snapshot=source_model.model_dump(mode="json"),
    )
    job = JobSubmission(
        submitted_by=OWNER,
        kind="skill2env_generate",
        harbor_job_config={},
        status=RunStatus.SUCCEEDED,
    )
    session.add_all([source, job])
    await session.flush()
    job.harbor_job_config = {
        "skill2env": GenerationInput(
            job_id=job.job_id, owner_id=OWNER, source=source_model
        ).model_dump(mode="json")
    }
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        owner_id=OWNER,
        source_id=source.source_id,
        idempotency_key="zero-grants",
        options=GenerationOptions().model_dump(mode="json"),
    )
    session.add(generation)
    await session.flush()
    await _task_public(session, w)
    session.add(
        Skill2EnvTaskOrigin(
            task_id=w.tasks[0].task_id,
            digest=w.tasks[0].digest,
            generation_id=generation.generation_id,
        )
    )


async def _approve(session, w) -> None:  # noqa: ANN001
    """The generated task's security review passes."""
    await session.execute(
        sa.update(Skill2EnvTaskOrigin)
        .where(Skill2EnvTaskOrigin.task_id == w.tasks[0].task_id)
        .values(security_approved_at=NOW)
    )


async def _share_saved(session, w) -> None:  # noqa: ANN001
    """The saved group's benchmark is shared, which its stored page reads."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=w.saved.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )


async def _saved_run_hidden(session, w) -> None:  # noqa: ANN001
    """A run the stored board and page cover is hidden from everyone but its owner."""
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == w.saved_runs[1].group_id)
        .values(owner_only=True)
    )


async def _page_dropped(session, w) -> None:  # noqa: ANN001
    """A stored page is cleared, so its read goes live."""
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.benchmark_id == w.saved.benchmark_id)
        .values(page=sa.null())
    )


async def _draft_run(session, w) -> None:  # noqa: ANN001
    """A stranger runs a draft revision of a member task, as a slot launch does."""
    await _slot_revision(session, w.stranger_group, w.tasks[1])
    revision = await session.scalar(
        sa.select(RunGroupTaskRevision).where(
            RunGroupTaskRevision.group_id == w.stranger_group.group_id
        )
    )
    job, _ = await _trial(
        session, w.stranger_group, w.tasks[1], submitted_by=STRANGER, member=False
    )
    session.add(
        DraftRevisionRun(
            job_id=job.job_id,
            revision_id=revision.revision_id,
            digest=revision.revision_digest,
        )
    )


async def _fork_returned(session, w) -> None:  # noqa: ANN001
    """An admin returns a stranger's private fork's runs to its public parent."""
    parent = w.tasks[0]
    await _task_public(session, w)
    fork = Task(
        org=STRANGER,
        name=f"fork-{uuid4().hex[:6]}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=STRANGER,
        title="Fork",
    )
    session.add(fork)
    await session.flush()
    await _trial(session, w.stranger_group, fork, submitted_by=STRANGER, member=False)
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            parent_task_id=parent.task_id,
            fork_digest=fork.digest,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
            returned_by=LAB,
        )
    )


async def _regrade(session, w) -> None:  # noqa: ANN001
    """Another account adds a judge's grading of the owner's run, which the owner
    reads whoever added it (`grades_own_run`)."""
    job, _ = await _trial(
        session, w.group, w.tasks[0], submitted_by=STRANGER, member=False
    )
    job.grading_purpose = ADDITIONAL_GRADING
    job.retry_of_trial_id = w.trial.trial_id
    await session.flush()


async def _tasks_private(session, w) -> None:  # noqa: ANN001
    """The benchmark's tasks are private, so only its people read their runs."""
    await session.execute(
        sa.update(Task)
        .where(Task.task_id.in_([t.task_id for t in w.tasks]))
        .values(visibility=TaskVisibility.PRIVATE)
    )


async def _owner_regrade(session, w) -> None:  # noqa: ANN001
    """The owner drops a run's task from the benchmark, then adds a judge's grading of
    the run; a sharer reads the grading only through the graded run's group."""
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == w.bench.benchmark_id,
            CustomBenchmarkTask.task_id == w.tasks[0].task_id,
        )
    )
    job, _ = await _trial(session, w.group, w.tasks[0], member=False)
    job.grading_purpose = ADDITIONAL_GRADING
    job.retry_of_trial_id = w.trial.trial_id
    await session.flush()


#: Every branch the rules take on data (Python-side or by an owner's account), set up
#: together so the input-coverage test reads the statements each branch runs.
BRANCHES: tuple[Step, ...] = (
    _share,
    _share_saved,
    _generated,
    _revision,
    _draft_run,
    _fork_returned,
    _regrade,
)


MUTATIONS: dict[str, tuple[Step, ...]] = {
    "draft run": (_draft_run,),
    "fork returned": (_fork_returned,),
    "judge re-grade": (_regrade,),
    "approval": (_generated, _approve),
    "saved benchmark shared": (_share_saved,),
    "covered run hidden": (_share_saved, _saved_run_hidden),
    "stored page dropped": (_share_saved, _page_dropped),
    "share": (_share,),
    "revoke": (_share, _unshare),
    "revoke after a re-grade": (_tasks_private, _share, _owner_regrade, _unshare),
    "share after a re-grade": (_tasks_private, _owner_regrade, _share),
    "revoke in the commit of a write": (_share, _unshare_with_a_run),
    "task goes public": (_task_public,),
    "benchmark goes public": (_bench_public,),
    "owner changes": (_owner_moves,),
    "role changes": (_promote,),
    "capability granted": (_capability,),
    "deactivated": (_deactivate,),
    "deactivated and back": (_deactivate, _reactivate),
    "revision row": (_revision,),
    "owner only": (_owner_only,),
    "submitter changes": (_submitter_moves,),
    "new run": (_new_run,),
    "run deleted": (_new_run, _run_deleted),
}


@pytest.mark.parametrize("name", MUTATIONS)
async def test_grants_equal_the_rule_after_every_commit(client, session, name) -> None:  # noqa: ANN001
    """Each write commits its grants with it: no reconcile runs between the write and
    the comparison, so a missing trigger or fan-out shows as a gap."""
    w = await _world(client, session)
    assert await _gaps(session) == []
    for step in MUTATIONS[name]:
        await step(session, w)
        await session.commit()
        assert await _gaps(session) == [], step.__name__


async def test_two_commits_writing_the_same_missing_grant_both_commit(
    client, session
) -> None:  # noqa: ANN001
    """A writer that read no row before another commit wrote it still commits: the
    later insert takes the row the first one wrote."""
    w = await _world(client, session)
    [kind] = [k for k in GRANT_KINDS if k.kind == "job"]
    ids = {w.job.job_id}
    await session.execute(
        sa.delete(ZeroReadGrant).where(
            ZeroReadGrant.kind == "job", ZeroReadGrant.resource_id == str(w.job.job_id)
        )
    )
    await session.commit()
    reached, go = asyncio.Event(), asyncio.Event()
    async with AsyncSession(session.bind) as first, AsyncSession(session.bind) as late:
        execute = late.execute

        async def held(statement, *args, **kwargs):  # noqa: ANN001, ANN202
            """Hold the late writer's insert until the first writer has committed."""
            if isinstance(statement, sa.Insert):
                reached.set()
                await go.wait()
            return await execute(statement, *args, **kwargs)

        late.execute = held  # type: ignore[method-assign]
        pending = asyncio.create_task(zero_grants.regrant(late, kind, ids))
        await reached.wait()
        await zero_grants.regrant(first, kind, ids)
        await first.commit()
        go.set()
        await pending
        await late.commit()
    assert await _gaps(session) == []


async def test_a_write_left_unflushed_commits_its_grants(client, session) -> None:  # noqa: ANN001
    """The grant listener flushes the commit's pending writes itself, so it does not
    rely on another `before_commit` listener having flushed them first."""
    w = await _world(client, session)
    await session.commit()
    sa.event.remove(Session, "before_commit", db_session._project_scores)
    try:
        await _share(session, w)
        await session.commit()
        assert await _gaps(session) == []
    finally:
        sa.event.listen(
            Session, "before_commit", db_session._project_scores, insert=True
        )


@pytest.mark.parametrize("prefix", ["user", "role"])
async def test_an_account_change_runs_rules_over_its_holdings_alone(
    client, session, monkeypatch, prefix
) -> None:  # noqa: ANN001
    """An account or role change regrants the account's holdings alone, so no rule
    run reads more ids than it holds, where it once read every id of each kind."""
    await _world(client, session)
    await session.commit()
    held, every = {}, {}
    for kind in zero_grants.GRANT_KINDS:
        every[kind.kind] = set(await session.scalars(kind.every))
        holders = await zero_grants.holdings(session, kind, every[kind.kind])
        held[kind.kind] = next((h for p, h in holders if p.user_id == STRANGER), set())
    assert any(len(every[k]) > len(held[k]) for k in held)
    calls: list[tuple[str, int]] = []

    def counted(kind):  # noqa: ANN001, ANN202
        """*kind* noting each rule run."""

        async def rule(s, principal, ids):  # noqa: ANN001, ANN202
            """Note the run, then answer."""
            calls.append((kind.kind, len(ids)))
            return await kind.rule(s, principal, ids)

        return dataclasses.replace(kind, rule=rule)

    monkeypatch.setattr(
        zero_grants, "GRANT_KINDS", tuple(counted(k) for k in zero_grants.GRANT_KINDS)
    )
    await zero_grants.settle(session, [f"{prefix}:{STRANGER}"])
    assert [(k, n) for k, n in calls if n > len(held[k])] == []


async def test_a_deactivated_account_reads_as_no_grantee(client, session) -> None:  # noqa: ANN001
    """Switching an account off removes its grantee rows in the same commit."""
    await _world(client, session)
    await _deactivate(session, None)
    await session.commit()
    left = await session.scalars(
        sa.select(ZeroGrantee.grantee).where(ZeroGrantee.user_id == OWNER)
    )
    assert list(left) == []


def _tables(clause: object) -> set[str]:
    """Every table a statement names, subqueries and joins included."""
    return {
        el.name
        for el in visitors.iterate(clause, {})  # type: ignore[arg-type]
        if isinstance(el, sa.Table)
    }


async def test_every_table_a_rule_reads_queues_its_grants(client, session) -> None:  # noqa: ANN001
    """Run each kind's rule for both class probes and every account over every id,
    with every branch's data present, and require a queueing trigger on each table any
    of its statements read."""
    w = await _world(client, session)
    for step in BRANCHES:
        await step(session, w)
    await session.commit()
    read: dict[str, set[str]] = {}

    def record(_conn, clause, *_args) -> None:  # noqa: ANN001
        """Note the tables of one statement."""
        for table in _tables(clause):
            read.setdefault(table, set()).add(current)

    current = "accounts"
    engine = session.bind.engine.sync_engine
    sa.event.listen(engine, "before_execute", record)
    try:
        principals = [*PROBES.values(), *await active_principals(session)]
        for kind in GRANT_KINDS:
            current = kind.kind
            ids = set(await session.scalars(kind.every))
            for principal in principals:
                await kind.rule(session, principal, ids)
    finally:
        sa.event.remove(engine, "before_execute", record)
    watched = {row.table for row in GRANT_INPUTS}
    unwatched = sorted(
        f"{table} <- {', '.join(sorted(kinds))}"
        for table, kinds in read.items()
        if table not in watched
    )
    assert not unwatched, "\n".join(unwatched)


async def test_the_database_holds_a_trigger_for_every_input(session) -> None:  # noqa: ANN001
    """The registry and the migrated schema agree trigger for trigger."""
    installed = set(
        await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal "
                "AND tgname LIKE 'zero_grant_%'"
            )
        )
    )
    expected = {f"zero_grant_{row.name}_update" for row in GRANT_INPUTS} | {
        f"zero_grant_{row.name}_write" for row in GRANT_INPUTS if row.writes
    }
    assert installed == expected


def test_the_mark_part_a_trigger_names_is_the_marks_own() -> None:
    """The migration keeps the mark's part name literal; it must stay the live one."""
    assert MARK_PART == analyze_parts.MARK


async def test_a_holder_its_class_admits_but_the_rule_refuses_gets_a_deny(
    session,  # noqa: ANN001
    users,  # noqa: ANN001
) -> None:
    """The non-monotone case: a holder its class reads but the rule refuses keeps the
    class row and gets its own deny, so no other account is touched."""
    _bench, [task] = await _benchmark(session, 1)
    task.visibility = TaskVisibility.BENCHMARK
    await session.commit()
    [kind] = [k for k in GRANT_KINDS if k.kind == "task"]

    async def refusing(s, principal, ids):  # noqa: ANN001, ANN202
        """The task rule, except that the owner, a holder, is refused this task."""
        found = await kind.rule(s, principal, ids)
        return found - {task.task_id} if principal.user_id == OWNER else found

    forced = dataclasses.replace(kind, rule=refusing)
    rows = await expected_grants(session, forced, {task.task_id})
    assert rows == {(EVERYONE, task.task_id, True), (OWNER, task.task_id, False)}


async def test_a_missed_deny_serves_the_common_view_never_more(client, session) -> None:  # noqa: ANN001
    """A published benchmark's stored pages are its readers' common view; a sharer's own
    hidden run makes it read them live, so it gets a deny. With the deny gone it is
    served the pages, which leave its run out and cover only what it can read."""
    w = await _world(client, session)
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == w.saved.benchmark_id)
        .values(visibility="public", published_at=NOW)
    )
    task_ids = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == w.saved.benchmark_id
            )
        )
    )
    tasks = list(
        await session.scalars(sa.select(Task).where(Task.task_id.in_(task_ids)))
    )
    await _share_saved(session, w)
    hidden = await _group(session, w.saved, tasks, submitted_by=STRANGER)
    hidden.owner_only = True
    await _trial(session, hidden, tasks[0], submitted_by=STRANGER)
    await session.commit()
    denied = list(
        await session.scalars(
            sa.select(ZeroReadGrant.resource_id).where(
                ZeroReadGrant.kind == "leaderboard_page",
                ZeroReadGrant.grantee == STRANGER,
                ~ZeroReadGrant.allow,
            )
        )
    )
    assert denied
    await session.execute(
        sa.delete(ZeroReadGrant).where(
            ZeroReadGrant.grantee == STRANGER, ~ZeroReadGrant.allow
        )
    )
    served = set(await session.scalars(granted_to(STRANGER, "leaderboard_page")))
    assert set(denied) <= served
    [sharer] = await active_principals(session, [STRANGER])
    readable = {
        kind.kind: await kind.rule(
            session, sharer, set(await session.scalars(kind.every))
        )
        for kind in GRANT_KINDS
        if kind.kind in {"trial", "run_group", "task"}
    }
    for table, _owner, _owns in PAGE_TABLES:
        for row in await session.scalars(
            sa.select(table).where(table.page_id.in_([UUID(str(p)) for p in denied]))
        ):
            assert set(row.trial_ids) | set(row.page_trial_ids) <= readable["trial"]
            assert (
                set(row.run_group_ids) | set(row.named_run_group_ids)
                <= (readable["run_group"])
            )
            assert set(row.task_ids) <= readable["task"]
            assert hidden.group_id not in row.run_group_ids


async def test_the_recurring_check_finds_a_lost_and_a_stray_grant(
    client, session
) -> None:  # noqa: ANN001
    """The reconcile's check re-derives what the projector writes: a row a lost write
    removed is missing, a row nothing would write is extra, and a clean world is 0."""
    w = await _world(client, session)
    assert set((await projection_drift(session)).values()) == {(0, 0)}
    await session.execute(
        sa.delete(ZeroReadGrant).where(
            ZeroReadGrant.kind == "task",
            ZeroReadGrant.resource_id == str(w.tasks[0].task_id),
        )
    )
    session.add(
        ZeroReadGrant(grantee=STRANGER, kind="trial", resource_id=str(w.trial.trial_id))
    )
    await session.flush()
    found = await projection_drift(session)
    assert found["task"] == (0, 1)
    assert found["trial"] == (1, 0)


async def test_the_account_check_compares_every_account_and_resumes(
    client, session
) -> None:  # noqa: ANN001
    """Every active account reads what the rule allows; a run resumed after an account
    keeps that account's totals and checks only the accounts after it."""
    await _world(client, session)
    accounts = sorted(p.user_id for p in await active_principals(session))
    full = await account_drift(worker_sessions(session))
    assert full.accounts == len(accounts)
    assert full.last == accounts[-1]
    assert {tuple(v) for v in full.found.values()} == {(0, 0)}
    resumed = await account_drift(
        worker_sessions(session),
        AccountCheck(accounts=1, last=accounts[0], found={"task": [2, 0]}),
    )
    assert resumed.accounts == len(accounts)
    assert resumed.found["task"] == [2, 0]


async def test_only_the_account_check_finds_a_reader_the_holders_miss(
    client,  # noqa: ANN001
    session,  # noqa: ANN001
    monkeypatch,  # noqa: ANN001
) -> None:
    """The invariant the recurring check cannot see: if a private task's holders left
    out a sharer, projector and re-derivation agree; only the account check finds it."""
    [kind] = [k for k in GRANT_KINDS if k.kind == "task"]
    assert kind.holders is not None
    holders = kind.holders

    def blind(ids):  # noqa: ANN001, ANN202
        """The task holders without the stranger."""
        held = sa.union(*holders(ids)).subquery()
        return [sa.select(held.c[0], held.c[1]).where(held.c[1] != STRANGER)]

    monkeypatch.setattr(
        zero_grants,
        "GRANT_KINDS",
        tuple(
            dataclasses.replace(k, holders=blind) if k is kind else k
            for k in GRANT_KINDS
        ),
    )
    w = await _world(client, session)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id.in_([t.task_id for t in w.tasks]))
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await _share(session, w)
    await session.commit()
    assert (await projection_drift(session))["task"] == (0, 0)
    found = await account_drift(worker_sessions(session))
    assert found.found["task"][0] == 0
    assert found.found["task"][1] > 0
